# -*- coding: utf-8 -*-
"""Importación idempotente del historial de ventas (Odoo Online) a sale.order (Odoo 18)
SIN tocar inventario.

Se ejecuta con el ORM dentro del contenedor vía `odoo shell` (`env` lo inyecta el shell).
No contiene datos personales y NUNCA los imprime.

Variables de entorno:
  DRY_RUN=1|0   1 (por defecto): valida y hace rollback. 0: commit si todo pasa.
  SALES_XLSX    ruta del Excel (por defecto /tmp/suplein_mig/ventas.xlsx)

Protección de inventario:
  - Cada orden lleva UNA línea del producto servicio HIST-VENTA-ODOO (type='service',
    is_storable=False, sin impuestos, invoice_policy='delivery'): no genera pickings,
    movimientos, reservas ni quants. El script compara stock.quant / stock.picking /
    stock.move / stock.lot antes y después y aborta si cambian.

Reglas:
  - Clave idempotente: Referencia de la orden -> sale.order.name y client_order_ref.
  - price_unit = Subtotal (o Total si vacío), entero COP; product_uom_qty = 1.
  - Estado original respetado: "Orden de venta" -> confirmada; "Cancelado" -> cancelada;
    "Cotización" -> borrador. date_order = Fecha de creación (se reescribe tras confirmar).
  - Cliente emparejado por nombre normalizado; si no existe se crea (customer_rank=1).
  - Referencia, fechas de entrega y vendedor quedan en una nota interna (chatter).
  - Al final, la secuencia sale.order se adelanta por encima de la mayor referencia
    importada para que las órdenes nuevas no colisionen.
"""
import os
import re
from collections import Counter
from datetime import datetime

import openpyxl

DRY_RUN = os.environ.get("DRY_RUN", "1") != "0"
XLSX = os.environ.get("SALES_XLSX", "/tmp/suplein_mig/ventas.xlsx")
HIST_SKU = "HIST-VENTA-ODOO"
STATE_MAP = {"orden de venta": "sale", "cancelado": "cancel", "cotización": "draft",
             "cotizacion": "draft", "cotización enviada": "draft"}

ctx = {"tracking_disable": True, "mail_create_nosubscribe": True, "mail_notrack": True,
       "mail_auto_subscribe_no_notify": True}
SO = env["sale.order"].with_context(**ctx)  # noqa: F821 (env lo provee odoo shell)
Partner = env["res.partner"].with_context(active_test=False, **ctx)
stats = Counter()
warnings = []


def say(msg):
    print("REPORT:", msg)


def norm_name(s):
    return " ".join(str(s or "").split()).casefold()


def stock_snapshot():
    return {m: env[m].with_context(active_test=False).search_count([])
            for m in ("stock.quant", "stock.picking", "stock.move", "stock.lot")}


def hist_product():
    P = env["product.product"].with_context(active_test=False)
    prod = P.search([("default_code", "=", HIST_SKU)], limit=1)
    vals = {"name": "Venta Histórica Migrada (Odoo Online)", "type": "service", "sale_ok": True,
            "purchase_ok": False, "list_price": 0.0, "taxes_id": [(6, 0, [])],
            "invoice_policy": "delivery", "active": True}
    if not prod:
        prod = P.create(dict(vals, default_code=HIST_SKU))
        stats["hist_product_created"] += 1
    else:
        prod.product_tmpl_id.write(vals)
    assert prod.type == "service" and not prod.is_storable
    return prod


def read_rows():
    ws = openpyxl.load_workbook(XLSX, read_only=True, data_only=True).active
    rows = list(ws.iter_rows(values_only=True))
    head = [str(h or "").strip() for h in rows[0]]
    need = ["Referencia de la orden", "Fecha de creación", "Cliente", "Subtotal", "Total"]
    missing = [c for c in need if c not in head]
    if missing:
        raise ValueError("Faltan columnas: %s" % missing)
    for n, r in enumerate(rows[1:], start=2):
        yield n, {h: (r[i] if i < len(r) else None) for i, h in enumerate(head)}


def fmt(d):
    return d.strftime("%Y-%m-%d %H:%M") if isinstance(d, datetime) else (str(d) if d else "—")


def main():
    say("modo: %s" % ("SIMULACIÓN (rollback)" if DRY_RUN else "REAL (commit)"))
    before = stock_snapshot()
    prod = hist_product()
    users = {norm_name(u.name): u for u in env["res.users"].search([])}
    own = Partner.search(["|", ("user_ids", "!=", False), ("id", "=", env.company.partner_id.id)])
    by_name = {}
    for p in Partner.search([("id", "not in", own.ids)], order="customer_rank desc, id"):
        by_name.setdefault(norm_name(p.name), p)

    max_num, amount = 0, Counter()
    for row, r in read_rows():
        ref = " ".join(str(r["Referencia de la orden"] or "").split())
        if not ref:
            warnings.append("fila %d: sin referencia, omitida" % row)
            stats["skipped_invalid"] += 1
            continue
        m = re.fullmatch(r"S(\d+)", ref)
        if m:
            max_num = max(max_num, int(m.group(1)))
        if SO.search_count(["|", ("name", "=", ref), ("client_order_ref", "=", ref)]):
            stats["skipped_existing"] += 1
            continue
        cname = " ".join(str(r["Cliente"] or "").split())
        if not cname:
            warnings.append("fila %d: sin cliente, omitida" % row)
            stats["skipped_invalid"] += 1
            continue
        partner = by_name.get(norm_name(cname))
        if not partner:
            partner = Partner.create({"name": cname, "customer_rank": 1, "is_company": False,
                                      "country_id": env.ref("base.co").id})
            by_name[norm_name(cname)] = partner
            stats["customers_created"] += 1
        elif partner.customer_rank < 1:
            partner.customer_rank = 1
        sub = r.get("Subtotal")
        price = int(round(float(sub if sub not in (None, "") else (r.get("Total") or 0))))
        date_order = r["Fecha de creación"]
        if not isinstance(date_order, datetime):
            raise ValueError("fila %d: Fecha de creación inválida" % row)
        state = STATE_MAP.get(str(r.get("Estado") or "orden de venta").strip().lower())
        if not state:
            warnings.append("fila %d: estado desconocido, se deja en borrador" % row)
            state = "draft"
        seller = users.get(norm_name(r.get("Vendedor")))

        order = SO.create({
            "name": ref, "client_order_ref": ref, "partner_id": partner.id,
            "date_order": date_order, "company_id": env.company.id,
            "user_id": seller.id if seller else env.user.id,
            "order_line": [(0, 0, {"product_id": prod.id, "name": "Venta histórica %s" % ref,
                                   "product_uom_qty": 1, "price_unit": price, "tax_id": [(6, 0, [])]})],
        })
        if state == "sale":
            order.action_confirm()
        elif state == "cancel":
            order._action_cancel()
        order.write({"date_order": date_order})
        body = ("Venta histórica migrada desde Odoo Online. Referencia original: %s. "
                "Fecha de entrega: %s. Entrega prometida: %s. Vendedor: %s. Estado original: %s.") % (
            ref, fmt(r.get("Fecha de entrega")), fmt(r.get("Entrega prometida")),
            r.get("Vendedor") or "—", r.get("Estado") or "—")
        order.message_post(body=body, subtype_xmlid="mail.mt_note")
        stats["created_" + state] += 1
        amount[state] += price

    # Secuencia: que la próxima orden nueva no colisione con referencias importadas.
    seq = env["ir.sequence"].search([("code", "=", "sale.order"), ("company_id", "in", [env.company.id, False])], limit=1)
    if seq and max_num and seq.number_next_actual <= max_num:
        seq.number_next_actual = max_num + 1
        stats["sequence_bumped"] = max_num + 1

    env.flush_all()
    after = stock_snapshot()
    hist = SO.search([("order_line.product_id", "=", prod.id)])
    say("órdenes creadas: confirmadas=%d canceladas=%d borrador=%d | clientes creados=%d" % (
        stats["created_sale"], stats["created_cancel"], stats["created_draft"], stats["customers_created"]))
    say("omitidas: ya existían=%d inválidas=%d" % (stats["skipped_existing"], stats["skipped_invalid"]))
    say("monto creado en esta corrida (COP): confirmadas=%s canceladas=%s borrador=%s" % (
        f"{amount['sale']:,}", f"{amount['cancel']:,}", f"{amount['draft']:,}"))
    say("historial total en Odoo: %d órdenes (confirmadas=%d, canceladas=%d, borrador=%d) | monto confirmado=%s COP" % (
        len(hist), len(hist.filtered(lambda o: o.state == "sale")), len(hist.filtered(lambda o: o.state == "cancel")),
        len(hist.filtered(lambda o: o.state == "draft")),
        f"{int(sum(hist.filtered(lambda o: o.state == 'sale').mapped('amount_total'))):,}"))
    names = hist.mapped("name")
    say("referencias duplicadas: %d" % (len(names) - len(set(names))))
    say("pickings de órdenes históricas: %d" % len(hist.mapped("picking_ids")))
    say("inventario antes=%s después=%s" % (before, after))
    if stats.get("sequence_bumped"):
        say("secuencia sale.order adelantada a %d" % stats["sequence_bumped"])
    for w in warnings:
        say("  " + w)
    assert before == after, "¡El inventario cambió! abortando"
    assert not hist.mapped("picking_ids"), "se generaron pickings"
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
