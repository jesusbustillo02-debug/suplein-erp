# -*- coding: utf-8 -*-
"""Enriquecimiento idempotente de las ventas históricas con productos, cantidades, costos
y márgenes reales (export "Reporte del análisis de ventas (sale.report)" de Odoo Online),
SIN tocar inventario.

Se ejecuta con el ORM dentro del contenedor vía `odoo shell` (`env` lo inyecta el shell).
No contiene datos personales y NUNCA los imprime.

Variables de entorno:
  DRY_RUN=1|0     1 (por defecto): valida y hace rollback. 0: commit si todo pasa.
  REPORT_XLSX     ruta del Excel (por defecto /tmp/suplein_sale_report/report.xlsx)

Formato esperado (export agrupado por producto): filas de grupo (sin fecha) + filas de
detalle con: Fecha de la orden, Orden, Variante del producto ("[SKU] Nombre"), Cliente,
Cant. ordenada, Costo esperado (total de la línea), Precio unitario, Margen, Total.

Protección de inventario:
  - Las líneas se reemplazan con la orden momentáneamente en 'draft' y con
    skip_procurement=True; el estado original se restaura escribiendo `state`
    (NUNCA action_confirm), así no se lanzan reglas de stock ni pickings.
  - Snapshot de stock.quant / stock.picking / stock.move / stock.lot (conteos y sumas)
    antes y después: si algo cambia, rollback y error.

Productos: SKU exacto -> alias de SKUs heredados -> nombre normalizado -> si no existe,
se crea como histórico no almacenable (type='consu', is_storable=False, código HIST-...).
Etiquetas vacías o "." usan el servicio genérico HIST-VENTA-ODOO.

Costo/margen: se registran en una nota interna estructurada por orden (y en
purchase_price si el módulo sale_margin estuviera instalado).
"""
import os
import re
import unicodedata
from collections import Counter, OrderedDict, defaultdict
from datetime import datetime

import openpyxl

DRY_RUN = os.environ.get("DRY_RUN", "1") != "0"
XLSX = os.environ.get("REPORT_XLSX", "/tmp/suplein_sale_report/report.xlsx")
GENERIC_SKU = "HIST-VENTA-ODOO"
NOTE_MARK = "[SUPLEIN-HIST-DETALLE]"

# SKUs/etiquetas heredados de Odoo Online -> SKU del catálogo actual (datos de catálogo, no sensibles).
LEGACY_ALIASES = {
    "QUE-MUS-HYD-100C": "PRE-HYD-100C",                 # Hydroxycut Hardcore MuscleTech 100 caps
    "[CREATINA] IMN 150 GR - 50SERVICIOS": "CRE-IMN-50S",  # Creatina IMN 150 g
}

ctx = {"tracking_disable": True, "mail_create_nosubscribe": True, "mail_notrack": True,
       "skip_procurement": True}
SO = env["sale.order"].with_context(**ctx)  # noqa: F821 (env lo provee odoo shell)
SOL = env["sale.order.line"].with_context(**ctx)
Product = env["product.product"].with_context(active_test=False)
Partner = env["res.partner"].with_context(active_test=False, **ctx)
stats = Counter()
warnings = []
HAS_MARGIN = "purchase_price" in env["sale.order.line"]._fields


def say(msg):
    print("REPORT:", msg)


def fold(s):
    s = unicodedata.normalize("NFKD", str(s or ""))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s.lower()).split())


def norm_name(s):
    return " ".join(str(s or "").split()).casefold()


def money(v):
    return int(round(float(v or 0)))


def stock_snapshot():
    Q, Pk, M, L = (env[m].with_context(active_test=False) for m in
                   ("stock.quant", "stock.picking", "stock.move", "stock.lot"))
    quants = Q.search([])
    moves = M.search([])
    return {"quant_n": len(quants), "quant_qty": round(sum(quants.mapped("quantity")), 4),
            "quant_reserved": round(sum(quants.mapped("reserved_quantity")), 4),
            "picking_n": Pk.search_count([]), "move_n": len(moves),
            "move_qty": round(sum(moves.mapped("product_uom_qty")), 4), "lot_n": L.search_count([])}


def read_report():
    ws = openpyxl.load_workbook(XLSX, read_only=True, data_only=True).active
    rows = list(ws.iter_rows(values_only=True))
    head = [str(h or "").strip() for h in rows[0]]
    need = ["Fecha de la orden", "Orden", "Variante del producto", "Cliente", "Cant. ordenada",
            "Costo esperado", "Precio unitario", "Total"]
    missing = [c for c in need if c not in head]
    if missing:
        raise ValueError("Faltan columnas: %s" % missing)
    ix = {c: head.index(c) for c in head}
    orders = OrderedDict()
    for n, r in enumerate(rows[1:], start=2):
        if not isinstance(r[ix["Fecha de la orden"]], datetime):
            stats["rows_group"] += 1          # fila de agrupación del export
            continue
        ref = " ".join(str(r[ix["Orden"]] or "").split())
        qty = float(r[ix["Cant. ordenada"]] or 0)
        if not ref or qty <= 0:
            warnings.append("fila %d: sin orden o cantidad <= 0, omitida" % n)
            stats["rows_skipped"] += 1
            continue
        o = orders.setdefault(ref, {"date": r[ix["Fecha de la orden"]], "client": r[ix["Cliente"]],
                                    "lines": [], "row": n})
        o["lines"].append({"row": n, "label": str(r[ix["Variante del producto"]] or "").strip(),
                           "qty": qty, "price": money(r[ix["Precio unitario"]]),
                           "total": money(r[ix["Total"]]), "cost": money(r[ix["Costo esperado"]])})
        stats["rows_detail"] += 1
    return orders


_product_cache = {}


def resolve_product(label):
    if label in _product_cache:
        return _product_cache[label]
    m = re.match(r"^\[([^\]]+)\]\s*(.*)$", label)
    sku, name = (m.group(1).strip(), m.group(2).strip()) if m else (None, label)
    prod, how = None, None
    if not name.strip(" .") and not sku:
        prod, how = Product.search([("default_code", "=", GENERIC_SKU)], limit=1), "generic"
    target = LEGACY_ALIASES.get(label) or (sku and LEGACY_ALIASES.get(sku))
    if not prod and target:
        prod, how = Product.search([("default_code", "=", target)], limit=1), "alias"
    if not prod and sku:
        prod, how = Product.search([("default_code", "=", sku)], limit=1), "sku"
    if not prod and name:
        key = fold(name)
        cand = Product.search([]).filtered(lambda p: fold(p.name) == key or fold(p.display_name) == key)
        if len(cand) == 1:
            prod, how = cand, "name"
    if not prod:
        code = "HIST-" + (re.sub(r"[^A-Z0-9]+", "-", fold(sku or name).upper()).strip("-")[:26] or "SIN-NOMBRE")
        prod = Product.search([("default_code", "=", code)], limit=1)
        if not prod:
            prod = Product.create({"name": "%s (histórico)" % (name or sku), "default_code": code,
                                   "type": "consu", "is_storable": False, "sale_ok": True,
                                   "purchase_ok": False, "list_price": 0.0, "taxes_id": [(6, 0, [])],
                                   "invoice_policy": "delivery"})
            stats["hist_products_created"] += 1
        how = "historic"
    assert prod and not (how == "historic" and prod.is_storable)
    _product_cache[label] = (prod, how)
    return prod, how


def margin_note(ref, lines):
    rows, tot = [], Counter()
    for ln in lines:
        p, sub, cost = ln["product"], ln["qty"] * ln["price"], ln["cost_total"]
        gain = sub - cost
        pct = (gain / sub * 100) if sub else 0.0
        rows.append("<li>%s × %g u · precio %s · subtotal %s · costo unit. %s / total %s · ganancia %s · margen %.1f%%</li>" % (
            p.default_code or p.name, ln["qty"], f"{ln['price']:,}", f"{int(sub):,}",
            f"{int(cost / ln['qty']) if ln['qty'] else 0:,}", f"{int(cost):,}", f"{int(gain):,}", pct))
        tot["sub"] += sub
        tot["cost"] += cost
    gain = tot["sub"] - tot["cost"]
    pct = (gain / tot["sub"] * 100) if tot["sub"] else 0.0
    return ("<p>%s Detalle histórico %s (Odoo Online, COP sin impuestos)</p><ul>%s</ul>"
            "<p>Total: subtotal %s · costo %s · ganancia bruta %s · margen %.1f%%</p>") % (
        NOTE_MARK, ref, "".join(rows), f"{int(tot['sub']):,}", f"{int(tot['cost']):,}", f"{int(gain):,}", pct)


def main():
    say("modo: %s | purchase_price disponible: %s" % ("SIMULACIÓN (rollback)" if DRY_RUN else "REAL (commit)", HAS_MARGIN))
    before = stock_snapshot()
    orders = read_report()
    own = Partner.search(["|", ("user_ids", "!=", False), ("id", "=", env.company.partner_id.id)])
    by_name = {}
    for p in Partner.search([("id", "not in", own.ids)], order="customer_rank desc, id"):
        by_name.setdefault(norm_name(p.name), p)
    match = Counter()
    totals = Counter()

    for ref, o in orders.items():
        # Cliente
        cname = " ".join(str(o["client"] or "").split())
        partner = by_name.get(norm_name(cname)) if cname else None
        if cname and not partner:
            partner = Partner.create({"name": cname, "customer_rank": 1, "is_company": False,
                                      "country_id": env.ref("base.co").id})
            by_name[norm_name(cname)] = partner
            stats["customers_created"] += 1

        # Productos y líneas deseadas
        desired = []
        for ln in o["lines"]:
            prod, how = resolve_product(ln["label"])
            match[how] += 1
            cost_total = ln["cost"] or int(round(prod.standard_price * ln["qty"]))
            if not cost_total:
                stats["lines_without_cost"] += 1
            if ln["qty"] * ln["price"] != ln["total"]:
                warnings.append("fila %d: cantidad × precio != total del reporte" % ln["row"])
            desired.append(dict(ln, product=prod, cost_total=cost_total))
            totals["units"] += ln["qty"]
            totals["revenue"] += ln["qty"] * ln["price"]
            totals["cost"] += cost_total

        order = SO.search(["|", ("name", "=", ref), ("client_order_ref", "=", ref)], limit=1)
        created = False
        if not order:
            if not partner:
                warnings.append("fila %d: orden inexistente sin cliente, omitida" % o["row"])
                continue
            order = SO.create({"name": ref, "client_order_ref": ref, "partner_id": partner.id,
                               "date_order": o["date"], "company_id": env.company.id})
            order.message_post(body="Venta histórica migrada desde Odoo Online (sale.report). Referencia original: %s." % ref,
                               subtype_xmlid="mail.mt_note")
            created, orig_state = True, "sale"
            stats["orders_created"] += 1
        else:
            orig_state = order.state
        if partner and order.partner_id != partner:
            stats["partner_fixed"] += 1

        want = sorted((d["product"].id, float(d["qty"]), float(d["price"])) for d in desired)
        have = sorted((l.product_id.id, l.product_uom_qty, l.price_unit) for l in order.order_line if not l.display_type)
        has_note = bool(order.message_ids.filtered(lambda m: NOTE_MARK in (m.body or "")))
        if want == have and (not partner or order.partner_id == partner) and has_note:
            stats["orders_unchanged"] += 1
            continue

        date_order = order.date_order
        if want != have or (partner and order.partner_id != partner):
            if order.state != "draft":
                order.write({"state": "draft"})
            vals = {}
            if partner and order.partner_id != partner:
                vals["partner_id"] = partner.id
            lines_cmd = [(2, l.id) for l in order.order_line]
            for d in desired:
                lv = {"product_id": d["product"].id, "product_uom_qty": d["qty"], "price_unit": d["price"],
                      "tax_id": [(6, 0, [])], "name": d["product"].display_name}
                if HAS_MARGIN:
                    lv["purchase_price"] = d["cost_total"] / d["qty"] if d["qty"] else 0.0
                lines_cmd.append((0, 0, lv))
            vals["order_line"] = lines_cmd
            order.write(vals)
            stats["lines_created"] += len(desired)
            # Restaurar estado SIN action_confirm (no lanza reglas de stock) y la fecha original.
            order.write({"state": orig_state, "date_order": o["date"] if created else date_order})
            if not created:
                stats["orders_updated"] += 1
        if not has_note:
            order.message_post(body=margin_note(ref, desired), subtype_xmlid="mail.mt_note")
            stats["notes_posted"] += 1

    # Congelar el historial: ya se facturó en Odoo Online (sin DIAN en Odoo), así que las
    # órdenes no deben quedar "Por facturar". qty_to_invoice = 0 deja la línea en
    # "Nada que facturar" sin crear facturas ni asientos; además se bloquea la orden para
    # que una edición manual no dispare entregas.
    refs = list(orders)
    enriched = SO.search([("name", "in", refs)])
    for order in enriched.filtered(lambda o: o.state == "sale"):
        pending = order.order_line.filtered(lambda l: l.qty_to_invoice)
        if pending:
            pending.write({"qty_to_invoice": 0.0})
            stats["orders_invoice_frozen"] += 1
        if not order.locked:
            order.write({"locked": True})
            stats["orders_locked"] += 1

    env.flush_all()
    after = stock_snapshot()
    names = SO.search([]).mapped("name")
    gain = totals["revenue"] - totals["cost"]
    say("filas: detalle=%d grupo=%d omitidas=%d | órdenes en reporte=%d" % (
        stats["rows_detail"], stats["rows_group"], stats["rows_skipped"], len(orders)))
    say("órdenes: actualizadas=%d creadas=%d sin_cambios=%d | líneas creadas=%d | notas=%d | clientes creados=%d | cliente corregido=%d" % (
        stats["orders_updated"], stats["orders_created"], stats["orders_unchanged"], stats["lines_created"],
        stats["notes_posted"], stats["customers_created"], stats["partner_fixed"]))
    say("productos (por línea): sku=%d alias=%d nombre=%d genérico=%d históricos_no_almacenables=%d | históricos creados=%d" % (
        match["sku"], match["alias"], match["name"], match["generic"], match["historic"], stats["hist_products_created"]))
    say("unidades=%g ingresos=%s COP costo=%s COP ganancia=%s COP margen_global=%.1f%% | líneas sin costo=%d" % (
        totals["units"], f"{int(totals['revenue']):,}", f"{int(totals['cost']):,}", f"{int(gain):,}",
        (gain / totals["revenue"] * 100) if totals["revenue"] else 0, stats["lines_without_cost"]))
    say("estados de las órdenes del reporte: %s | pickings asociados: %d" % (
        dict(Counter(enriched.mapped("state"))), len(enriched.mapped("picking_ids"))))
    say("facturación congelada en %d órdenes | bloqueadas ahora=%d | estado de factura: %s | bloqueadas total=%d" % (
        stats["orders_invoice_frozen"], stats["orders_locked"],
        dict(Counter(enriched.mapped("invoice_status"))), len(enriched.filtered("locked"))))
    say("referencias duplicadas en sale.order: %d" % (len(names) - len(set(names))))
    say("inventario antes=%s" % before)
    say("inventario después=%s" % after)
    for w in warnings:
        say("  " + w)
    assert before == after, "¡El inventario cambió! abortando"
    assert not enriched.mapped("picking_ids"), "se generaron pickings"
    assert "to invoice" not in enriched.mapped("invoice_status"), "quedaron órdenes por facturar"
    assert len(names) == len(set(names)), "referencias duplicadas"
    if DRY_RUN:
        env.cr.rollback()
        say("DRY_RUN: rollback ejecutado, nada persistió")
    else:
        env.cr.commit()
        say("COMMIT ejecutado")


try:
    main()
except Exception as exc:  # noqa: BLE001
    env.cr.rollback()
    print("REPORT: ERROR -> %s: %s" % (type(exc).__name__, exc))
    raise
