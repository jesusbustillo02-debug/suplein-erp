# -*- coding: utf-8 -*-
"""Sincronización idempotente de costo e inventario actual en BQ/Existencias (Odoo 18)
desde el export "Variante del producto (product.product)" de Odoo Online.

Se ejecuta con el ORM dentro del contenedor vía `odoo shell` (`env` lo inyecta el shell).
No contiene datos sensibles.

Variables de entorno:
  DRY_RUN=1|0      1 (por defecto): valida y hace rollback. 0: commit si todo pasa.
  VARIANTS_XLSX    ruta del Excel (por defecto /tmp/suplein_variants/variants.xlsx)
  STOCK_LOCATION   ubicación destino (por defecto BQ/Existencias)

Columnas reconocidas (alias, sin distinguir mayúsculas/tildes):
  - SKU: "Referencia interna" o "[SKU] ..." dentro de "Nombre en pantalla"
  - Cantidad: "Cantidad a la mano"
  - Costo: "Costo promedio" / "Costo"
  - Lote (opcional): "Lote" / "Número de lote";  Vencimiento (opcional): "Fecha de vencimiento"

Reglas:
  - Emparejamiento solo por SKU normalizado (+ alias de SKUs heredados). Nunca crea productos.
  - Costo > 0 -> standard_price de la variante.
  - Lote: el del archivo, o MIG-BQ-<SKU> si no trae y la cantidad es > 0.
  - Vencimiento: SOLO si el archivo trae una fecha válida. Si no, expiration_date queda vacío
    (Odoo pondría "hoy + expiration_time" por defecto; se anula explícitamente).
  - Stock: el total de la variante en la ubicación debe igualar la cantidad del archivo; se
    ajusta el quant del lote con stock.quant + action_apply_inventory() solo si hay diferencia.
  - Verifica que sale.order / sale.order.line no cambien (huella antes/después).
"""
import os
import re
import unicodedata
from collections import Counter
from datetime import datetime

import openpyxl

DRY_RUN = os.environ.get("DRY_RUN", "1") != "0"
XLSX = os.environ.get("VARIANTS_XLSX", "/tmp/suplein_variants/variants.xlsx")
LOCATION = os.environ.get("STOCK_LOCATION", "BQ/Existencias")
SKIP_SKUS = {"SUPLEIN-PREMIUM-ANUAL", "HIST-VENTA-ODOO"}
LEGACY_ALIASES = {"QUE-MUS-HYD-100C": "PRE-HYD-100C"}

Product = env["product.product"].with_context(active_test=False)  # noqa: F821
Lot = env["stock.lot"]
Quant = env["stock.quant"]
stats = Counter()
warnings = []
changed = []


def say(msg):
    print("REPORT:", msg)


def fold(s):
    s = unicodedata.normalize("NFKD", str(s or ""))
    return " ".join("".join(c for c in s if not unicodedata.combining(c)).lower().split())


def norm_sku(s):
    s = unicodedata.normalize("NFKD", str(s or "").strip().upper())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", "-", s)


def parse_date(v):
    if isinstance(v, datetime):
        return v
    s = str(v or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    return None


def sales_fingerprint():
    so = env["sale.order"].search([], order="id")
    sol = env["sale.order.line"].search([], order="id")
    return (tuple((o.id, o.name, o.state, o.amount_total, o.locked, o.invoice_status, str(o.date_order)) for o in so),
            tuple((l.id, l.product_id.id, l.product_uom_qty, l.price_unit) for l in sol))


def read_rows():
    ws = openpyxl.load_workbook(XLSX, read_only=True, data_only=True).active
    rows = list(ws.iter_rows(values_only=True))
    head = [fold(h) for h in rows[0]]

    def col(*names):
        for n in names:
            if fold(n) in head:
                return head.index(fold(n))
        return None

    ix = {"ref": col("Referencia interna", "default_code"),
          "label": col("Nombre en pantalla", "Nombre", "Variante del producto"),
          "qty": col("Cantidad a la mano", "qty_available"),
          "cost": col("Costo promedio", "Costo", "standard_price"),
          "lot": col("Lote", "Número de lote", "Lote/Número de serie"),
          "exp": col("Fecha de vencimiento", "Fecha de caducidad", "expiration_date")}
    if ix["qty"] is None or (ix["ref"] is None and ix["label"] is None):
        raise ValueError("Faltan columnas de SKU/nombre o cantidad")
    say("columnas: %s" % [str(h) for h in rows[0]])
    get = lambda r, k: (r[ix[k]] if ix[k] is not None and ix[k] < len(r) else None)
    for n, r in enumerate(rows[1:], start=2):
        yield n, {k: get(r, k) for k in ix}


def main():
    say("modo: %s | destino: %s" % ("SIMULACIÓN (rollback)" if DRY_RUN else "REAL (commit)", LOCATION))
    loc = env["stock.location"].search([("complete_name", "=", LOCATION), ("usage", "=", "internal")], limit=1)
    if not loc:
        raise ValueError("Ubicación %r no existe" % LOCATION)
    sales_before = sales_fingerprint()
    seen = set()

    for n, r in read_rows():
        stats["rows"] += 1
        sku = norm_sku(r["ref"]) if r["ref"] else None
        if not sku:
            m = re.match(r"^\[([^\]]+)\]", str(r["label"] or "").strip())
            sku = norm_sku(m.group(1)) if m else None
        try:
            qty = float(r["qty"] or 0)
        except (TypeError, ValueError):
            warnings.append("fila %d: cantidad inválida, omitida" % n)
            stats["skipped_invalid"] += 1
            continue
        if not sku:
            warnings.append("fila %d: sin SKU (cantidad %g), omitida" % (n, qty))
            stats["no_sku"] += 1
            continue
        sku = LEGACY_ALIASES.get(sku, sku)
        if sku in SKIP_SKUS:
            stats["skipped_service"] += 1
            continue
        prod = Product.search([("default_code", "=", sku)], limit=1)
        if not prod:
            warnings.append("fila %d: SKU %s no existe en suplein_erp (cantidad %g), omitida" % (n, sku, qty))
            stats["not_found"] += 1
            continue
        if sku in seen:
            warnings.append("fila %d: SKU %s repetido, omitida" % (n, sku))
            stats["duplicated"] += 1
            continue
        seen.add(sku)
        if not (prod.type == "consu" and prod.is_storable and prod.tracking == "lot" and prod.use_expiration_date):
            warnings.append("fila %d: %s no es almacenable con lote/vencimiento, omitida" % (n, sku))
            stats["skipped_not_storable"] += 1
            continue
        if qty < 0:
            warnings.append("fila %d: %s cantidad negativa, omitida" % (n, sku))
            stats["skipped_invalid"] += 1
            continue
        stats["matched"] += 1

        cost = float(r["cost"] or 0)
        if cost > 0:
            cost = float(int(round(cost)))
            if prod.standard_price != cost:
                prod.standard_price = cost
                stats["cost_updated"] += 1
            else:
                stats["cost_same"] += 1

        current = Quant.search([("product_id", "=", prod.id), ("location_id", "=", loc.id)])
        current_total = sum(current.mapped("quantity"))
        lot_name = str(r["lot"] or "").strip() or ("MIG-BQ-%s" % sku)
        exp = parse_date(r["exp"]) if r["exp"] else None
        if r["exp"] and not exp:
            warnings.append("fila %d: fecha de vencimiento inválida, se ignora" % n)
        if qty == current_total:
            stats["stock_unchanged"] += 1
            if qty > 0:
                stats["variants_with_stock"] += 1
                stats["units"] += qty
            continue
        if qty == 0 and not current:
            stats["stock_unchanged"] += 1
            continue

        lot = Lot.search([("name", "=", lot_name), ("product_id", "=", prod.id),
                          ("company_id", "in", [env.company.id, False])], limit=1)
        if not lot:
            lot = Lot.create({"name": lot_name, "product_id": prod.id, "company_id": env.company.id})
            stats["lots_created"] += 1
        else:
            stats["lots_reused"] += 1
        # Nunca inventar vencimientos: solo la fecha del archivo; si no hay, vacío.
        if lot.expiration_date != exp:
            lot.write({"expiration_date": exp or False})
        if not exp:
            stats["lots_without_expiry"] += 1

        lot_quant = current.filtered(lambda q: q.lot_id == lot)
        others = current_total - sum(lot_quant.mapped("quantity"))
        target = qty - others
        if target < 0:
            warnings.append("fila %d: %s tiene más stock en otros lotes que el archivo; revisar" % (n, sku))
            stats["skipped_conflict"] += 1
            continue
        q = (lot_quant[:1] or Quant.create({"product_id": prod.id, "location_id": loc.id, "lot_id": lot.id})
             ).with_context(inventory_mode=True)
        q.inventory_quantity = target
        q.action_apply_inventory()
        stats["stock_adjusted"] += 1
        changed.append((prod, qty))
        if qty > 0:
            stats["variants_with_stock"] += 1
            stats["units"] += qty

    env.flush_all()
    for prod, qty in changed:
        got = sum(Quant.search([("product_id", "=", prod.id), ("location_id", "=", loc.id)]).mapped("quantity"))
        assert got == qty, "stock final de %s = %s, esperado %s" % (prod.default_code, got, qty)
    bad_exp = Lot.search([("name", "=like", "MIG-BQ-%"), ("expiration_date", "!=", False)])
    sales_after = sales_fingerprint()
    phys = Product.search([("type", "=", "consu"), ("is_storable", "=", True), ("default_code", "!=", False)])
    say("filas=%d emparejadas_por_SKU=%d sin_SKU=%d no_encontradas=%d repetidas=%d servicios=%d inválidas=%d conflictos=%d" % (
        stats["rows"], stats["matched"], stats["no_sku"], stats["not_found"], stats["duplicated"],
        stats["skipped_service"], stats["skipped_invalid"], stats["skipped_conflict"]))
    say("costo: actualizados=%d ya_iguales=%d" % (stats["cost_updated"], stats["cost_same"]))
    say("stock: ajustes aplicados=%d sin_cambio=%d | variantes con stock>0 en archivo=%d | unidades=%g" % (
        stats["stock_adjusted"], stats["stock_unchanged"], stats["variants_with_stock"], stats["units"]))
    say("lotes: creados=%d reutilizados=%d | sin vencimiento (no inventado)=%d | MIG-BQ con fecha=%d" % (
        stats["lots_created"], stats["lots_reused"], stats["lots_without_expiry"], len(bad_exp)))
    say("variantes físicas en BD no presentes en el archivo: %d (su stock no se toca)" % len(
        phys.filtered(lambda p: p.default_code not in seen)))
    say("BQ total: quants=%d unidades=%g lotes=%d" % (
        Quant.search_count([("location_id", "=", loc.id)]),
        sum(Quant.search([("location_id", "=", loc.id)]).mapped("quantity")), Lot.search_count([])))
    say("ventas históricas intactas: %s (órdenes=%d líneas=%d)" % (
        sales_before == sales_after, len(sales_after[0]), len(sales_after[1])))
    for w in warnings:
        say("  " + w)
    assert sales_before == sales_after, "¡Las ventas históricas cambiaron! abortando"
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
