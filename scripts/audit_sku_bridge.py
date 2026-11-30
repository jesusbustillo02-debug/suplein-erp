#!/usr/bin/env python3
"""Auditoría y estandarización del puente de SKUs (Odoo 18 <-> Medusa v2).

Entradas (por defecto en backups/import/, NUNCA versionadas):
  - catalog-ready.json            catálogo oficial Medusa (69 productos / 83 variantes)
  - Producto (product.template)*.xlsx   export de Odoo Online (opcional pero recomendado)

Salidas (en --out-dir, por defecto el mismo directorio de entrada):
  - master-catalog-sku.json   catálogo maestro para el Paso 2.2
  - medusa-sku-patch.json     variantes cuyo SKU debe actualizarse en Medusa
  - sku-audit-report.md       reporte legible

Convención SKU: ^[A-Z0-9]+(-[A-Z0-9]+)*$, máx. 32 caracteres, único.
No escribe en la base de datos. Requiere solo la librería estándar (+ openpyxl
para leer el Excel, ya incluido en la imagen odoo:18.0).

Uso (dentro del contenedor, con los insumos copiados a /tmp/suplein_audit):
  python3 audit_sku_bridge.py --dir /tmp/suplein_audit \
      --catalog catalog-ready.json --excel products.xlsx
"""
import argparse
import glob
import json
import os
import re
import sys
import unicodedata
from collections import Counter

SKU_RE = re.compile(r"^[A-Z0-9]+(-[A-Z0-9]+)*$")
SKU_MAX = 32
MEMBERSHIP_SKU = "SUPLEIN-PREMIUM-ANUAL"

CATEGORY_MAP = {
    "proteinas": "Proteínas",
    "creatinas": "Creatinas",
    "aminoacidos": "Aminoácidos",
    "pre-entrenos": "Pre-entrenos",
    "vitaminas": "Vitaminas",
    "termogenicos": "Termogénicos",
}

# SKUs nuevos para variantes sin SKU en Medusa, clave = (handle, título de variante).
# Patrón: <LINEA>-<MARCA>-<PRODUCTO>-<PRESENTACION>, igual al ya usado en el catálogo.
NEW_SKUS = {
    ("creatina-monohidratada-imn-nutrition-150-a-500-g", "150 g"): "CRE-IMN-50S",
    ("bipro-classic-nutramerican-proteina-2-lb-y-3-lb", "3 lb"): "PRO-NUT-BIP-WHE-3LB",
    ("whey-pure-smart-nutrition-proteina-vainilla-1-2-y-5-lb", "5 lb"): "PRO-SMA-WHEY-VAI-5LB",
    ("iso-100-dymatize-proteina-aislada-3-lb-y-5-lb", "3 lb"): "PRO-DYM-ISO100-3LB",
    ("iso-100-dymatize-proteina-aislada-3-lb-y-5-lb", "5 lb · 76 servicios"): "PRO-DYM-ISO100-76S-5LB",
    ("tnt-mega-mass-gainer-10-lb-hipercalorico", "10 lb"): "PRO-TNT-MGA-10LB",
    ("nitro-tech-whey-gold-muscletech-5-lb-proteina", "5 lb"): "PRO-MUS-NIT-GOLD-5LB",
    ("ashwagandha-natural-systems-60-softgels", "60 softgels"): "VIT-NAT-ASH-60SG",
    ("biotina-900-mcg-natural-systems-100-capsulas", "100 cápsulas"): "VIT-NAT-BIO-100C",
    ("ginkgo-biloba-60-mg-natural-systems-capsulas", "Cápsulas blandas"): "VIT-NAT-GIN-60MG",
    ("magnesio-400-mg-natural-systems-100-capsulas", "100 cápsulas"): "VIT-NAT-MAG-100C",
    ("omega-3-1300-mg-natural-systems-100-capsulas", "100 cápsulas"): "VIT-NAT-OME-100C",
    ("vitamina-e-400-ui-zinc-natural-systems-60-caps", "60 cápsulas"): "VIT-NAT-E-ZN-60C",
    ("colageno-plus-vitamina-c-natural-systems-60-caps", "60 cápsulas"): "VIT-NAT-COL-C-60C",
}

# Alias de encabezados del Excel de Odoo Online (normalizados en minúsculas).
COL_ALIASES = {
    "sku": ("referencia interna", "internal reference", "default_code"),
    "name": ("nombre", "name"),
    "cost": ("costo", "coste", "cost", "standard_price"),
    "barcode": ("código de barras", "codigo de barras", "barcode"),
    "qty": ("cantidad a la mano", "qty_available", "on hand quantity"),
    "price": ("precio de venta", "sales price", "list_price"),
}


def normalize_sku(raw):
    s = unicodedata.normalize("NFKD", raw.strip())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.upper().replace("Ñ", "N")
    s = re.sub(r"[\s_/.]+", "-", s)
    s = re.sub(r"[^A-Z0-9-]", "", s)
    return re.sub(r"-{2,}", "-", s).strip("-")


def load_excel(path):
    """Devuelve (headers, {sku: {...}}, filas_sin_sku). Sin datos personales."""
    if not path or not os.path.exists(path):
        return [], {}, []
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    rows = list(wb.active.iter_rows(values_only=True))
    headers = [str(h or "").strip() for h in rows[0]]
    low = [h.lower() for h in headers]

    def col(key):
        for a in COL_ALIASES[key]:
            if a in low:
                return low.index(a)
        return None

    idx = {k: col(k) for k in COL_ALIASES}
    by_sku, no_sku = {}, []
    for r in rows[1:]:
        get = lambda k: (r[idx[k]] if idx[k] is not None else None)
        item = {
            "name": get("name"),
            "cost": get("cost"),
            "barcode": get("barcode"),
            "qty": get("qty"),
            "price": get("price"),
        }
        sku = get("sku")
        if sku:
            by_sku[str(sku).strip().upper()] = item
        else:
            no_sku.append(item)
    return headers, by_sku, no_sku


def as_int(v):
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return 0


def build(catalog, xl_by_sku):
    products, patch, stats = [], [], Counter()
    seen = {}
    for p in catalog["products"]:
        cat = CATEGORY_MAP.get(p["category"])
        if not cat:
            raise ValueError(f"Categoría sin mapeo: {p['category']!r} ({p['handle']})")
        out_vars = []
        for v in p["variants"]:
            prev = v.get("sku")
            if prev:
                new = normalize_sku(prev)
                if new == prev:
                    stats["intact"] += 1
                    update = False
                else:
                    stats["normalized"] += 1
                    update = True
            else:
                new = NEW_SKUS.get((p["handle"], v["title"]))
                if not new:
                    raise ValueError(f"Sin SKU asignado: {p['handle']} / {v['title']}")
                stats["new"] += 1
                update = True
            xl = xl_by_sku.get(new) or xl_by_sku.get((prev or "").strip().upper()) or {}
            cost = as_int(xl.get("cost"))
            barcode = str(xl["barcode"]).strip() if xl.get("barcode") else None
            stats["with_cost" if cost > 0 else "without_cost"] += 1
            if barcode:
                stats["with_barcode"] += 1
            stock = xl.get("qty") if xl.get("qty") is not None else v.get("odoo_stock")
            out_vars.append(
                {
                    "sku": new,
                    "previous_medusa_sku": prev,
                    "requires_medusa_update": update,
                    "variant_title": v["title"],
                    "attributes": v.get("options") or {},
                    "list_price_cop": v["price_cop"],
                    "standard_price_cop": cost,
                    "barcode": barcode,
                    "stock_qty": as_int(stock),
                    "odoo_type": "consu",
                    "is_storable": True,
                    "tracking": "lot",
                    "use_expiration_date": True,
                }
            )
            if update:
                patch.append(
                    {
                        "handle": p["handle"],
                        "variant_title": v["title"],
                        "previous_medusa_sku": prev,
                        "new_sku": new,
                    }
                )
        products.append(
            {
                "handle": p["handle"],
                "title": p["title"],
                "category_medusa": p["category"],
                "category_odoo": cat,
                "variants": out_vars,
            }
        )
    products.append(
        {
            "handle": "suplein-premium",
            "title": "SUPLEIN Premium Anual",
            "category_medusa": None,
            "category_odoo": "Membresías",
            "variants": [
                {
                    "sku": MEMBERSHIP_SKU,
                    "previous_medusa_sku": MEMBERSHIP_SKU,
                    "requires_medusa_update": False,
                    "variant_title": "Membresía anual",
                    "attributes": {},
                    "list_price_cop": 30000,
                    "standard_price_cop": 0,
                    "barcode": None,
                    "stock_qty": 0,
                    "odoo_type": "service",
                    "is_storable": False,
                    "tracking": "none",
                    "use_expiration_date": False,
                }
            ],
        }
    )
    return products, patch, stats


def validate(products):
    errs = []
    skus = [v["sku"] for p in products for v in p["variants"]]
    phys = [v for p in products for v in p["variants"] if v["odoo_type"] == "consu"]
    if any(not s for s in skus):
        errs.append("Hay SKUs vacíos")
    dups = [k for k, n in Counter(skus).items() if n > 1]
    if dups:
        errs.append(f"SKUs duplicados: {dups}")
    bad = [s for s in skus if not SKU_RE.match(s or "") or len(s) > SKU_MAX]
    if bad:
        errs.append(f"SKUs que incumplen regex/longitud: {bad}")
    if len(phys) != 83:
        errs.append(f"Variantes físicas = {len(phys)} (esperado 83)")
    if len(set(skus)) != 84:
        errs.append(f"SKUs únicos = {len(set(skus))} (esperado 84)")
    badp = [v["sku"] for p in products for v in p["variants"]
            if not isinstance(v["list_price_cop"], int) or v["list_price_cop"] <= 0]
    if badp:
        errs.append(f"Precios COP no enteros positivos: {badp}")
    return errs


def md_table(rows, headers):
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def report(products, patch, stats, xl_headers, xl_by_sku, no_sku_rows):
    titles = {p["handle"]: p["title"] for p in products}
    all_skus = {v["sku"] for p in products for v in p["variants"]}
    only_xl = sorted(s for s in xl_by_sku if s not in all_skus)
    no_xl = sorted(s for s in all_skus if s not in xl_by_sku and s != MEMBERSHIP_SKU)
    nocost = [(v["sku"], p["title"], v["variant_title"])
              for p in products for v in p["variants"]
              if v["odoo_type"] == "consu" and v["standard_price_cop"] == 0]
    L = ["# Auditoría del puente de SKUs", "",
         "## Resumen", "",
         f"- Productos físicos: {len(products) - 1}",
         f"- Variantes físicas: {sum(stats[k] for k in ('intact', 'normalized', 'new'))}",
         "- Servicios: 1 (`SUPLEIN-PREMIUM-ANUAL`)",
         f"- SKUs conservados intactos: {stats['intact']}",
         f"- SKUs normalizados: {stats['normalized']}",
         f"- SKUs nuevos asignados: {stats['new']}",
         f"- Variantes con costo en el Excel: {stats['with_cost']}",
         f"- Variantes sin costo (quedan en 0): {stats['without_cost']}",
         f"- Variantes con código de barras: {stats['with_barcode']}",
         f"- Columnas del Excel de productos: {', '.join(xl_headers) or 'sin Excel'}",
         "", "## SKUs que requieren actualización en Medusa", "",
         md_table([(titles[x['handle']], x['variant_title'], x['previous_medusa_sku'] or '—', x['new_sku'])
                   for x in patch], ["Producto", "Variante", "SKU anterior", "SKU nuevo"]),
         "", "## Referencias solo en el Excel de Odoo (no están en el catálogo Medusa)", ""]
    L += [f"- `{s}` — {xl_by_sku[s]['name']}" for s in only_xl] or ["- (ninguna)"]
    L += ["", f"Filas del Excel sin referencia interna: {len(no_sku_rows)} "
              f"({', '.join(str(r['name']) for r in no_sku_rows) or '—'})",
          "", "## SKUs del catálogo que no aparecen en el Excel de Odoo", ""]
    L += [f"- `{s}`" for s in no_xl] or ["- (ninguno)"]
    L += ["", "## Variantes sin costo de compra detectado", "",
          md_table(nocost, ["SKU", "Producto", "Variante"]), ""]
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default="backups/import", help="directorio de insumos")
    ap.add_argument("--catalog", default="catalog-ready.json")
    ap.add_argument("--excel", default=None, help="Excel de Odoo Online (por defecto Producto*.xlsx)")
    ap.add_argument("--out-dir", default=None)
    a = ap.parse_args()
    out_dir = a.out_dir or a.dir

    with open(os.path.join(a.dir, a.catalog), encoding="utf-8") as f:
        catalog = json.load(f)
    xl_path = os.path.join(a.dir, a.excel) if a.excel else next(
        iter(sorted(glob.glob(os.path.join(a.dir, "Producto*.xlsx")))), None)
    xl_headers, xl_by_sku, no_sku_rows = load_excel(xl_path)

    products, patch, stats = build(catalog, xl_by_sku)
    errs = validate(products)
    if errs:
        print("VALIDACIÓN FALLIDA:\n- " + "\n- ".join(errs), file=sys.stderr)
        return 1

    dump = lambda name, obj: json.dump(
        obj, open(os.path.join(out_dir, name), "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    dump("master-catalog-sku.json", {"currency": "COP", "products": products})
    dump("medusa-sku-patch.json", patch)
    with open(os.path.join(out_dir, "sku-audit-report.md"), "w", encoding="utf-8") as f:
        f.write(report(products, patch, stats, xl_headers, xl_by_sku, no_sku_rows))

    print(f"OK: {len(products) - 1} productos, 83 variantes + 1 servicio = 84 SKUs únicos")
    print(f"intactos={stats['intact']} normalizados={stats['normalized']} nuevos={stats['new']}")
    print(f"con_costo={stats['with_cost']} sin_costo={stats['without_cost']} con_barcode={stats['with_barcode']}")
    print(f"patch Medusa: {len(patch)} variantes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
