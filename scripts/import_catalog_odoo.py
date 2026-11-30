# -*- coding: utf-8 -*-
"""Importación idempotente del catálogo maestro a Odoo 18 Community.

Se ejecuta con el ORM nativo dentro del contenedor, vía `odoo shell`
(la variable global `env` la inyecta el shell). No contiene datos sensibles;
el catálogo se lee de un JSON externo (backups/import/master-catalog-sku.json,
ignorado por Git).

Variables de entorno:
  DRY_RUN=1|0       1 (por defecto): valida y hace rollback. 0: commit si todo pasa.
  CATALOG_JSON      ruta del JSON (por defecto /tmp/suplein_import/master-catalog-sku.json)

Ejemplo (ver README):
  docker compose exec -T -e DRY_RUN=1 odoo bash -c \
    'odoo shell -d suplein_erp --no-http --db_host=$HOST --db_port=$PORT \
     --db_user=$USER --db_password=$PASSWORD < /tmp/suplein_import/import_catalog_odoo.py'

Reglas:
  - 1 variante  -> template sin líneas de atributo.
  - >=2 variantes -> UN atributo real (create_variant='always') con el valor exacto;
    list_price = mínimo, price_extra exacto por valor => lst_price == list_price_cop.
  - Idempotente: busca por default_code; actualiza sin duplicar.
"""
import json
import os
from collections import Counter

DRY_RUN = os.environ.get("DRY_RUN", "1") != "0"
CATALOG_JSON = os.environ.get("CATALOG_JSON", "/tmp/suplein_import/master-catalog-sku.json")

Category = env["product.category"]  # noqa: F821 (env lo provee odoo shell)
Template = env["product.template"].with_context(active_test=False)
Product = env["product.product"].with_context(active_test=False)
Attribute = env["product.attribute"]
AttrValue = env["product.attribute.value"]

stats = Counter()
log = []


def say(msg):
    log.append(msg)
    print("REPORT:", msg)


def get_category(name):
    root = env.ref("product.product_category_all")
    cat = Category.search([("name", "=", name), ("parent_id", "=", root.id)], limit=1)
    if not cat:
        cat = Category.create({"name": name, "parent_id": root.id})
        stats["categories_created"] += 1
    return cat


def get_attribute(name):
    attr = Attribute.search([("name", "=", name)], limit=1)
    if not attr:
        attr = Attribute.create({"name": name, "create_variant": "always", "display_type": "select"})
        stats["attributes_created"] += 1
    elif attr.create_variant != "always":
        attr.create_variant = "always"
    return attr


def get_value(attr, name):
    val = AttrValue.search([("attribute_id", "=", attr.id), ("name", "=", name)], limit=1)
    return val or AttrValue.create({"attribute_id": attr.id, "name": name})


def flags(variant):
    """Flags Odoo 18 del template según tipo del ítem."""
    if variant["odoo_type"] == "service":
        return {"type": "service", "is_storable": False, "tracking": "none",
                "use_expiration_date": False, "sale_ok": True, "purchase_ok": False}
    return {"type": "consu", "is_storable": True, "tracking": "lot",
            "use_expiration_date": True, "sale_ok": True, "purchase_ok": True}


def apply_flags(tmpl, vals):
    # Orden importa: type -> is_storable -> tracking
    for key in ("type", "is_storable", "tracking", "use_expiration_date", "sale_ok", "purchase_ok"):
        if tmpl[key] != vals[key]:
            tmpl.write({key: vals[key]})


def upsert_product(item):
    variants = item["variants"]
    f = flags(variants[0])
    categ = get_category(item["category_odoo"])
    base_price = min(v["list_price_cop"] for v in variants)
    skus = [v["sku"] for v in variants]

    existing = Product.search([("default_code", "in", skus)])
    tmpl = existing.mapped("product_tmpl_id")
    if len(tmpl) > 1:
        raise ValueError("SKUs de %s repartidos en varios templates" % item["handle"])

    created = not tmpl
    if created:
        vals = {"name": item["title"], "categ_id": categ.id, "list_price": base_price,
                "standard_price": 0.0, **f}
        if len(variants) > 1:
            attr = get_attribute(next(iter(variants[0]["attributes"])))
            values = [get_value(attr, v["variant_title"]) for v in variants]
            vals["attribute_line_ids"] = [(0, 0, {"attribute_id": attr.id,
                                                  "value_ids": [(6, 0, [x.id for x in values])]})]
        # Se crea sin tracking/is_storable y luego se aplican en orden seguro
        tmpl = Template.create({k: v for k, v in vals.items()
                                if k not in ("is_storable", "tracking", "use_expiration_date")})
        stats["templates_created"] += 1
    else:
        stats["templates_updated"] += 1
        tmpl.write({"name": item["title"], "categ_id": categ.id, "list_price": base_price})
    apply_flags(tmpl, f)

    if len(variants) == 1:
        prod = tmpl.product_variant_id
        set_variant(prod, variants[0], created)
    else:
        ptavs = tmpl.attribute_line_ids.product_template_value_ids
        for v in variants:
            ptav = ptavs.filtered(lambda p: p.name == v["variant_title"])
            if len(ptav) != 1:
                raise ValueError("Valor de atributo no encontrado: %s / %s" % (item["handle"], v["variant_title"]))
            extra = float(v["list_price_cop"] - base_price)
            if ptav.price_extra != extra:
                ptav.price_extra = extra
            prod = tmpl.product_variant_ids.filtered(lambda p: ptav in p.product_template_variant_value_ids)
            if len(prod) != 1:
                raise ValueError("Variante no resuelta: %s / %s" % (item["handle"], v["variant_title"]))
            set_variant(prod, v, created)
    return tmpl


def set_variant(prod, v, created):
    vals = {}
    if prod.default_code != v["sku"]:
        vals["default_code"] = v["sku"]
    barcode = (v.get("barcode") or "").strip()
    if barcode and prod.barcode != barcode and not Product.search_count(
            [("barcode", "=", barcode), ("id", "!=", prod.id)]):
        vals["barcode"] = barcode
    if vals:
        prod.write(vals)
    if prod.standard_price != float(v.get("standard_price_cop") or 0) and created:
        prod.standard_price = float(v.get("standard_price_cop") or 0)


def verify(catalog):
    """Verificación de solo lectura. Lanza AssertionError si algo no cuadra."""
    items = catalog["products"]
    expected = {v["sku"]: v for it in items for v in it["variants"]}
    prods = Product.search([("default_code", "in", list(expected))])
    errs = []
    n_tmpl = len(prods.mapped("product_tmpl_id").filtered("active"))
    n_prod = len(prods.filtered("active"))
    say("product.template activos: %d (esperado 70)" % n_tmpl)
    say("product.product activos: %d (esperado 84)" % n_prod)
    if n_tmpl != 70: errs.append("templates != 70")
    if n_prod != 84: errs.append("variantes != 84")

    all_variants = prods.mapped("product_tmpl_id").with_context(active_test=False).mapped("product_variant_ids")
    ghosts = all_variants.filtered(lambda p: p.default_code not in expected)
    say("variantes fantasma (sin SKU del JSON): %d" % len(ghosts))
    if ghosts: errs.append("variantes fantasma: %s" % ghosts.ids)

    codes = prods.mapped("default_code")
    say("SKUs únicos: %d (vacíos=%d, duplicados=%d)" % (
        len(set(codes)), sum(1 for c in codes if not c), len(codes) - len(set(codes))))
    if set(codes) != set(expected) or len(codes) != len(set(codes)):
        errs.append("SKUs no coinciden 1:1 con el JSON")

    phys = prods.filtered(lambda p: p.default_code != "SUPLEIN-PREMIUM-ANUAL")
    bad = phys.filtered(lambda p: not (p.type == "consu" and p.is_storable and p.tracking == "lot"
                                       and p.use_expiration_date))
    say("variantes físicas OK (consu/is_storable/lot/expiry): %d de %d" % (len(phys) - len(bad), len(phys)))
    if len(phys) != 83 or bad: errs.append("flags físicos incorrectos")

    svc = prods.filtered(lambda p: p.default_code == "SUPLEIN-PREMIUM-ANUAL")
    svc_ok = (len(svc) == 1 and svc.type == "service" and not svc.is_storable
              and svc.lst_price == 30000 and svc.categ_id.name == "Membresías"
              and svc.tracking == "none" and svc.sale_ok and not svc.purchase_ok)
    say("servicio SUPLEIN-PREMIUM-ANUAL OK: %s" % bool(svc_ok))
    if not svc_ok: errs.append("servicio incorrecto")

    diffs = [(p.default_code, p.lst_price, expected[p.default_code]["list_price_cop"])
             for p in prods if p.lst_price != expected[p.default_code]["list_price_cop"]]
    say("diferencias de precio lst_price vs JSON: %d" % len(diffs))
    if diffs: errs.append("diferencias de precio: %s" % diffs[:5])

    for cat, n in sorted(Counter(p.categ_id.name for p in prods).items()):
        say("  categoría %-14s variantes=%d" % (cat, n))
    for cat in sorted(set(prods.mapped("categ_id.name"))):
        say("  categoría %-14s templates=%d" % (cat, len(prods.filtered(
            lambda p: p.categ_id.name == cat).mapped("product_tmpl_id"))))
    if errs:
        raise AssertionError("; ".join(errs))


def main():
    with open(CATALOG_JSON, encoding="utf-8") as fh:
        catalog = json.load(fh)
    say("modo: %s" % ("SIMULACIÓN (rollback)" if DRY_RUN else "REAL (commit)"))
    for cat in ("Proteínas", "Creatinas", "Aminoácidos", "Pre-entrenos",
                "Vitaminas", "Termogénicos", "Membresías"):
        get_category(cat)
    for item in catalog["products"]:
        upsert_product(item)
    env["product.template"].flush_model()
    env["product.product"].flush_model()
    say("creados: %s" % dict(stats))
    verify(catalog)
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
