# -*- coding: utf-8 -*-
"""Sincronización idempotente de COSTOS (standard_price, COP entero) por variante en Odoo 18,
sin tocar el stock.

Se ejecuta con el ORM dentro del contenedor vía `odoo shell` (`env` lo inyecta el shell).
No contiene datos sensibles. Los Excel de entrada viven en backups/import/ (no versionados).

Variables de entorno:
  DRY_RUN=1|0        1 (por defecto): valida, reporta y hace rollback. 0: commit si todo pasa.
  VARIANTS_XLSX      export "Variante del producto (product.product)"
                     (por defecto /tmp/suplein_costs/variants.xlsx)
  TEMPLATES_XLSX     export "Producto (product.template)" (opcional;
                     por defecto /tmp/suplein_costs/templates.xlsx)

Emparejamiento (de más a menos seguro); cada variante recibe un solo costo:
  1. Archivo de variantes por SKU: "[SKU] ..." en "Nombre en pantalla" o "Referencia interna"
     -> product.product.default_code (normalizado + alias de SKUs heredados).
  2. Archivo de variantes sin SKU: por nombre completo de la variante (incluye el atributo, p. ej.
     "(150 g)") solo si coincide con UNA variante aún sin costo asignado.
  3. Archivo de productos por SKU (si no lo cubrió el de variantes).
  4. Archivo de productos sin SKU: por nombre, solo si la plantilla tiene UNA variante. En
     productos con varias variantes (tamaños) nunca se reparte un costo de plantilla: se avisa.
  Servicios/membresías (SUPLEIN-PREMIUM-ANUAL, HIST-VENTA-ODOO) y costos <= 0 se omiten.

Garantías: huella de stock.quant (cantidades, reservas, ubicación, lote), stock.picking,
stock.move, sale.order y sale.order.line antes/después; si algo cambia -> rollback y error.
"""
import os
import re
import unicodedata
from collections import Counter, defaultdict

import openpyxl

DRY_RUN = os.environ.get("DRY_RUN", "1") != "0"
VARIANTS_XLSX = os.environ.get("VARIANTS_XLSX", "/tmp/suplein_costs/variants.xlsx")
TEMPLATES_XLSX = os.environ.get("TEMPLATES_XLSX", "/tmp/suplein_costs/templates.xlsx")
SKIP_SKUS = {"SUPLEIN-PREMIUM-ANUAL", "HIST-VENTA-ODOO"}
LEGACY_ALIASES = {"QUE-MUS-HYD-100C": "PRE-HYD-100C"}

Product = env["product.product"].with_context(active_test=False)  # noqa: F821
stats = Counter()
warnings = []


def say(msg):
    print("REPORT:", msg)


def fold(s):
    s = unicodedata.normalize("NFKD", str(s or ""))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def norm_sku(s):
    s = unicodedata.normalize("NFKD", str(s or "").strip().upper())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"\s+", "-", s)
    return LEGACY_ALIASES.get(s, s) or None


def split_label(label):
    """'[SKU] Nombre (Atributo)' -> (SKU|None, 'Nombre (Atributo)')."""
    label = str(label or "").strip()
    m = re.match(r"^\[([^\]]+)\]\s*(.*)$", label)
    return (norm_sku(m.group(1)), m.group(2)) if m else (None, label)


def to_cost(v):
    try:
        cost = int(round(float(v or 0)))
    except (TypeError, ValueError):
        return None
    return cost if cost > 0 else None


def read_sheet(path):
    if not path or not os.path.exists(path):
        return None, []
    ws = openpyxl.load_workbook(path, read_only=True, data_only=True).active
    rows = list(ws.iter_rows(values_only=True))
    head = [fold(h) for h in rows[0]]

    def col(*names):
        for n in names:
            if fold(n) in head:
                return head.index(fold(n))
        return None

    return col, rows[1:]


def fingerprint():
    q = env["stock.quant"].search([], order="id")
    so = env["sale.order"].search([], order="id")
    sol = env["sale.order.line"].search([], order="id")
    return {
        "stock.quant": tuple((x.id, x.product_id.id, x.location_id.id, x.lot_id.id, x.quantity,
                              x.reserved_quantity) for x in q),
        "stock.picking": env["stock.picking"].search_count([]),
        "stock.move": env["stock.move"].search_count([]),
        "sale.order": tuple((o.id, o.name, o.state, o.amount_total, str(o.date_order)) for o in so),
        "sale.order.line": tuple((l.id, l.product_id.id, l.product_uom_qty, l.price_unit,
                                  l.purchase_price if "purchase_price" in l._fields else 0)
                                 for l in sol),
    }


def main():
    say("modo: %s" % ("SIMULACIÓN (rollback)" if DRY_RUN else "REAL (commit)"))
    before = fingerprint()

    variants = Product.search([("type", "!=", "service")])
    by_sku = {p.default_code: p for p in variants if p.default_code}
    by_name = defaultdict(list)
    for p in variants:
        by_name[fold(p.with_context(display_default_code=False).display_name)].append(p)
    assigned = {}            # product.product id -> (costo, origen)

    def assign(prod, cost, origin, n):
        if prod.default_code in SKIP_SKUS:
            stats["skipped_service"] += 1
            return
        prev = assigned.get(prod.id)
        if prev:
            if prev[0] != cost:
                warnings.append("%s: %s trae %s pero ya se tomó %s de %s; se conserva el primero" % (
                    n, prod.default_code or prod.display_name, cost, prev[0], prev[1]))
                stats["conflicts"] += 1
            return
        assigned[prod.id] = (cost, origin)

    # --- 1 y 2: archivo de variantes ---------------------------------------------------
    col, rows = read_sheet(VARIANTS_XLSX)
    if not rows:
        raise ValueError("No se encontró el archivo de variantes: %s" % VARIANTS_XLSX)
    i_label = col("Nombre en pantalla", "Variante del producto", "Nombre")
    i_ref = col("Referencia interna", "default_code")
    i_cost = col("Costo promedio", "Costo", "standard_price")
    if i_cost is None or (i_label is None and i_ref is None):
        raise ValueError("El archivo de variantes no trae columnas de SKU/nombre y costo")
    pending_by_name = []
    for n, r in enumerate(rows, start=2):
        stats["variant_rows"] += 1
        sku_l, name = split_label(r[i_label] if i_label is not None else "")
        sku = norm_sku(r[i_ref]) if i_ref is not None and r[i_ref] else sku_l
        cost = to_cost(r[i_cost])
        if cost is None:
            stats["no_cost"] += 1
            continue
        if sku:
            prod = by_sku.get(sku)
            if prod:
                stats["match_variant_sku"] += 1
                assign(prod, cost, "variantes/SKU", "variantes fila %d" % n)
            elif sku in SKIP_SKUS:
                stats["skipped_service"] += 1
            else:
                warnings.append("variantes fila %d: SKU %s no existe en suplein_erp, omitida" % (n, sku))
                stats["not_found"] += 1
            continue
        pending_by_name.append((n, name, cost))
    for n, name, cost in pending_by_name:          # SKU primero; nombres después
        cands = [p for p in by_name.get(fold(name), []) if p.id not in assigned]
        if len(cands) == 1:
            stats["match_variant_name"] += 1
            assign(cands[0], cost, "variantes/nombre", "variantes fila %d" % n)
        else:
            warnings.append("variantes fila %d: %r sin SKU y %d variantes candidatas; omitida" % (
                n, name, len(cands)))
            stats["ambiguous"] += 1

    # --- 3 y 4: archivo de productos (plantillas) ---------------------------------------
    col, rows = read_sheet(TEMPLATES_XLSX)
    if rows:
        i_name, i_ref, i_cost = col("Nombre"), col("Referencia interna"), col("Costo", "standard_price")
        Tmpl = env["product.template"].with_context(active_test=False)
        tmpl_by_name = defaultdict(list)
        for t in Tmpl.search([("type", "!=", "service")]):
            tmpl_by_name[fold(t.name)].append(t)
        for n, r in enumerate(rows, start=2):
            stats["template_rows"] += 1
            cost = to_cost(r[i_cost]) if i_cost is not None else None
            if cost is None:
                continue
            sku = norm_sku(r[i_ref]) if i_ref is not None and r[i_ref] else None
            if sku in SKIP_SKUS:
                stats["skipped_service"] += 1
                continue
            prod = by_sku.get(sku) if sku else None
            if prod:
                if prod.id not in assigned:
                    stats["match_template_sku"] += 1
                assign(prod, cost, "productos/SKU", "productos fila %d" % n)
                continue
            tmpls = tmpl_by_name.get(fold(r[i_name] if i_name is not None else ""), [])
            if len(tmpls) != 1:
                if sku or tmpls:
                    warnings.append("productos fila %d: %r no se pudo emparejar (SKU %s, %d plantillas)" % (
                        n, r[i_name], sku, len(tmpls)))
                    stats["template_not_found"] += 1
                continue
            vs = tmpls[0].product_variant_ids
            if len(vs) == 1:
                if vs.id not in assigned:
                    stats["match_template_name"] += 1
                assign(vs, cost, "productos/nombre", "productos fila %d" % n)
            elif any(v.id not in assigned for v in vs):
                warnings.append("productos fila %d: %r tiene %d variantes; el costo de plantilla no se "
                                "reparte (faltan costos por variante)" % (n, r[i_name], len(vs)))
                stats["multivariant_template_skipped"] += 1

    # --- Escritura ----------------------------------------------------------------------
    for pid, (cost, origin) in assigned.items():
        prod = Product.browse(pid)
        if int(round(prod.standard_price)) == cost:
            stats["cost_same"] += 1
            continue
        prod.standard_price = cost
        stats["cost_updated"] += 1
    env.flush_all()

    after = fingerprint()
    changed = [k for k in before if before[k] != after[k]]

    # Productos con varias variantes (tamaños) cuyo costo difiere entre variantes.
    size_lines = []
    for tmpl in variants.product_tmpl_id.filtered(lambda t: len(t.product_variant_ids) > 1):
        costs = {v.with_context(display_default_code=False).display_name: int(round(v.standard_price))
                 for v in tmpl.product_variant_ids}
        if len(set(costs.values())) > 1:
            size_lines.append("%s -> %s" % (tmpl.name, ", ".join(
                "%s: %s" % (k.replace(tmpl.name, "").strip(" ()") or k, "{:,}".format(c).replace(",", "."))
                for k, c in sorted(costs.items(), key=lambda kv: kv[1]))))
    phys = variants.filtered(lambda p: p.is_storable)
    without_cost = phys.filtered(lambda p: p.standard_price <= 0)

    say("variantes: filas=%d por_SKU=%d por_nombre=%d sin_costo=%d ambiguas=%d no_encontradas=%d" % (
        stats["variant_rows"], stats["match_variant_sku"], stats["match_variant_name"], stats["no_cost"],
        stats["ambiguous"], stats["not_found"]))
    say("productos: filas=%d por_SKU(extra)=%d por_nombre(1 variante)=%d multivariante_omitidas=%d no_encontradas=%d" % (
        stats["template_rows"], stats["match_template_sku"], stats["match_template_name"],
        stats["multivariant_template_skipped"], stats["template_not_found"]))
    say("costo: variantes con costo de archivo=%d actualizadas=%d ya_iguales=%d conflictos=%d servicios_omitidos=%d" % (
        len(assigned), stats["cost_updated"], stats["cost_same"], stats["conflicts"], stats["skipped_service"]))
    say("variantes almacenables=%d | sin costo tras la sincronización=%d %s" % (
        len(phys), len(without_cost), sorted(without_cost.mapped("default_code"))))
    say("productos con costo distinto por tamaño/variante: %d" % len(size_lines))
    for line in size_lines:
        say("  " + line)
    say("huella: quants=%d pickings=%d moves=%d órdenes=%d líneas=%d | sin cambios: %s" % (
        len(after["stock.quant"]), after["stock.picking"], after["stock.move"], len(after["sale.order"]),
        len(after["sale.order.line"]), not changed))
    for w in warnings:
        say("  AVISO " + w)
    if changed:
        raise AssertionError("Cambió %s: abortando con rollback" % ", ".join(changed))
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
