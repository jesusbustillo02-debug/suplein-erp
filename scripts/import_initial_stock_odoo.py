# -*- coding: utf-8 -*-
"""Costos, proveedores e inventario inicial por lote/vencimiento (Odoo 18).

Se ejecuta con el ORM dentro del contenedor, vía `odoo shell` (`env` lo inyecta el shell).
No contiene datos sensibles; el CSV vive en backups/import/ (ignorado por Git).

Variables de entorno:
  MODE            export | import (por defecto import). También acepta EXPORT_TEMPLATE=1
                  o el flag --export-template en sys.argv.
  DRY_RUN=1|0     solo import. 1 (por defecto): valida y hace rollback. 0: commit si todo pasa.
  CSV_PATH        ruta del CSV (por defecto /tmp/suplein_step23/inventario_inicial_plantilla.csv)
  STOCK_LOCATION  ubicación destino por complete_name (por defecto BQ/Existencias,
                  Bodega Barranquilla)

CSV (UTF-8 con BOM, separador , o ;):
  sku, producto, variante, precio_venta_cop, costo_unitario_cop, cantidad_real,
  numero_lote, fecha_vencimiento (YYYY-MM-DD), proveedor

Idempotencia: costo = valor absoluto; proveedor/tarifa se reutilizan; lote por
(producto, nombre); el stock se fija al conteo absoluto `cantidad_real` (si el quant ya
tiene esa cantidad no se hace ningún movimiento).
"""
import csv
import io
import os
import re
import sys
from collections import Counter
from datetime import datetime

MODE = os.environ.get("MODE", "import").lower()
if os.environ.get("EXPORT_TEMPLATE") == "1" or "--export-template" in sys.argv:
    MODE = "export"
DRY_RUN = os.environ.get("DRY_RUN", "1") != "0"
CSV_PATH = os.environ.get("CSV_PATH", "/tmp/suplein_step23/inventario_inicial_plantilla.csv")
LOCATION = os.environ.get("STOCK_LOCATION", "BQ/Existencias")
MEMBERSHIP_SKU = "SUPLEIN-PREMIUM-ANUAL"
COLUMNS = ["sku", "producto", "variante", "precio_venta_cop", "costo_unitario_cop",
           "cantidad_real", "numero_lote", "fecha_vencimiento", "proveedor"]

Product = env["product.product"]  # noqa: F821 (env lo provee odoo shell)


def say(msg):
    print("REPORT:", msg)


def physical_variants():
    return Product.search([("type", "=", "consu"), ("is_storable", "=", True),
                           ("default_code", "!=", MEMBERSHIP_SKU)], order="default_code")


def export_template():
    prods = physical_variants()
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(COLUMNS)
    for p in prods:
        variant = ", ".join(p.product_template_variant_value_ids.mapped("name"))
        w.writerow([p.default_code, p.product_tmpl_id.name, variant, int(p.lst_price), "", "", "", "", ""])
    with open(CSV_PATH, "w", encoding="utf-8-sig", newline="") as fh:
        fh.write(buf.getvalue())
    say("plantilla generada: %d filas (variantes físicas activas)" % len(prods))


def parse_money(raw):
    s = re.sub(r"[^\d.,]", "", str(raw or ""))
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")
    return float(s)


def read_csv():
    with open(CSV_PATH, encoding="utf-8-sig", newline="") as fh:
        text = fh.read()
    delim = ";" if text.split("\n", 1)[0].count(";") > text.split("\n", 1)[0].count(",") else ","
    return list(csv.DictReader(io.StringIO(text), delimiter=delim))


def import_stock():
    say("modo: %s | destino: %s" % ("SIMULACIÓN (rollback)" if DRY_RUN else "REAL (commit)", LOCATION))
    loc = env["stock.location"].search([("complete_name", "=", LOCATION), ("usage", "=", "internal")], limit=1)
    if not loc:
        raise ValueError("Ubicación %r no existe (usar STOCK_LOCATION)" % LOCATION)
    currency = env.company.currency_id
    Lot, Quant, Info, Partner = (env["stock.lot"], env["stock.quant"],
                                 env["product.supplierinfo"], env["res.partner"])
    stats, errors, plan = Counter(), [], []

    # 1) Validación completa antes de escribir nada.
    for n, r in enumerate(read_csv(), start=2):
        g = lambda k: (r.get(k) or "").strip()
        if not any(g(k) for k in ("costo_unitario_cop", "cantidad_real", "numero_lote",
                                  "fecha_vencimiento", "proveedor")):
            stats["rows_empty"] += 1
            continue
        prod = Product.search([("default_code", "=", g("sku"))], limit=1)
        if not prod:
            errors.append("fila %d: SKU no existe" % n)
            continue
        try:
            cost = parse_money(g("costo_unitario_cop"))
            qty = parse_money(g("cantidad_real")) or 0.0
        except ValueError:
            errors.append("fila %d: número inválido" % n)
            continue
        if cost is not None and cost < 0:
            errors.append("fila %d: costo negativo" % n)
        exp = None
        if qty > 0:
            if not g("numero_lote"):
                errors.append("fila %d: cantidad > 0 exige numero_lote" % n)
            try:
                exp = datetime.strptime(g("fecha_vencimiento"), "%Y-%m-%d")
            except ValueError:
                errors.append("fila %d: fecha_vencimiento inválida (YYYY-MM-DD)" % n)
        elif qty < 0:
            errors.append("fila %d: cantidad negativa" % n)
        plan.append((n, prod, cost, qty, g("numero_lote"), exp, g("proveedor")))
    if errors:
        for e in errors:
            say("ERROR " + e)
        raise ValueError("%d errores de validación; no se escribió nada" % len(errors))

    # 2) Aplicación.
    applied_quants = []
    for n, prod, cost, qty, lot_name, exp, supplier in plan:
        if cost is not None:
            if prod.standard_price != cost:
                prod.standard_price = cost
            stats["cost_set"] += 1
        if supplier:
            partner = Partner.search([("name", "=ilike", supplier), ("supplier_rank", ">", 0)], limit=1)
            if not partner:
                partner = Partner.search([("name", "=ilike", supplier)], limit=1)
                if partner:
                    partner.supplier_rank = 1
            if not partner:
                partner = Partner.create({"name": supplier, "supplier_rank": 1, "is_company": True,
                                          "country_id": env.ref("base.co").id})
                stats["suppliers_created"] += 1
            dom = [("partner_id", "=", partner.id), ("product_tmpl_id", "=", prod.product_tmpl_id.id),
                   ("product_id", "in", [prod.id, False])]
            if not Info.search(dom, limit=1):
                Info.create({"partner_id": partner.id, "product_tmpl_id": prod.product_tmpl_id.id,
                             "product_id": prod.id if len(prod.product_tmpl_id.product_variant_ids) > 1 else False,
                             "price": cost or 0.0, "currency_id": currency.id, "min_qty": 0.0})
                stats["supplierinfo_created"] += 1
        if qty > 0:
            lot = Lot.search([("name", "=", lot_name), ("product_id", "=", prod.id),
                              ("company_id", "=", env.company.id)], limit=1)
            if not lot:
                lot = Lot.create({"name": lot_name, "product_id": prod.id, "company_id": env.company.id})
                stats["lots_created"] += 1
            if lot.expiration_date != exp:
                lot.expiration_date = exp
            quant = Quant.search([("product_id", "=", prod.id), ("location_id", "=", loc.id),
                                  ("lot_id", "=", lot.id)], limit=1)
            if quant and quant.quantity == qty:
                stats["stock_unchanged"] += 1
                continue
            q = quant.with_context(inventory_mode=True) if quant else Quant.with_context(inventory_mode=True).create(
                {"product_id": prod.id, "location_id": loc.id, "lot_id": lot.id})
            q.inventory_quantity = qty
            q.action_apply_inventory()
            applied_quants.append((prod.id, lot.id, qty))
            stats["stock_applied"] += 1

    env.flush_all()
    for pid, lid, qty in applied_quants:
        got = Quant._get_available_quantity(Product.browse(pid), loc, lot_id=env["stock.lot"].browse(lid))
        assert got == qty, "stock disponible %s != %s" % (got, qty)
    say("filas con datos: %d | vacías: %d" % (len(plan), stats["rows_empty"]))
    say("costos=%d proveedores_nuevos=%d tarifas_nuevas=%d lotes_nuevos=%d stock_aplicado=%d sin_cambio=%d" % (
        stats["cost_set"], stats["suppliers_created"], stats["supplierinfo_created"],
        stats["lots_created"], stats["stock_applied"], stats["stock_unchanged"]))
    if DRY_RUN:
        env.cr.rollback()
        say("DRY_RUN: rollback ejecutado, nada persistió")
    else:
        env.cr.commit()
        say("COMMIT ejecutado")


try:
    export_template() if MODE == "export" else import_stock()
except Exception as exc:  # noqa: BLE001
    env.cr.rollback()
    print("REPORT: ERROR -> %s: %s" % (type(exc).__name__, exc))
    raise
