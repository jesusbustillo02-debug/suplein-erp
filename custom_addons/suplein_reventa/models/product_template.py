# -*- coding: utf-8 -*-
import re

from odoo import api, fields, models

# Sufijo de servicios en los SKU SUPLEIN, p. ej. CRE-IMN-133S, PRO-VIT-BEF-ISO-30S-2LB.
_SERVINGS_SKU_RE = re.compile(r"(?:^|-)(\d{1,4})S(?:-|$)")
_SERVINGS_NAME_RE = re.compile(r"(\d{1,4})\s*servicios?", re.IGNORECASE)


class ProductTemplate(models.Model):
    _inherit = "product.template"

    # product.product los hereda automáticamente (_inherits de product.template).
    suplein_servings_per_unit = fields.Integer(
        string="Servicios por unidad", default=30,
        help="Servicios/tomas que trae una unidad del producto (para estimar cuándo se acaba).")
    suplein_daily_servings = fields.Float(
        string="Tomas diarias estimadas", default=1.0, digits=(16, 2),
        help="Servicios que el cliente consume al día en promedio.")
    suplein_reorder_lead_days = fields.Integer(
        string="Días de anticipación", default=7,
        help="Días antes de que se agote el producto para contactar al cliente.")

    @api.model
    def _suplein_guess_servings(self, product):
        """Sugiere servicios por unidad desde el SKU (`-30S`) o el nombre (`30 servicios`)."""
        for text, regex in ((product.default_code or "", _SERVINGS_SKU_RE),
                            (product.display_name or "", _SERVINGS_NAME_RE)):
            match = regex.search(text.upper() if regex is _SERVINGS_SKU_RE else text)
            if match and int(match.group(1)) > 0:
                return int(match.group(1))
        return 0

    def action_suplein_suggest_servings(self):
        """Acción manual (opt-in): rellena servicios por unidad desde SKU/nombre.

        - Productos de 1 variante: solo si la plantilla sigue en el predeterminado (30).
        - Productos multivariante: en cada variante sin valor propio (0), sin tocar la plantilla.
        Devuelve el número de plantillas/variantes actualizadas.
        """
        updated = 0
        for tmpl in self:
            variants = tmpl.product_variant_ids
            if len(variants) == 1:
                if tmpl.suplein_servings_per_unit != 30:
                    continue
                guess = self._suplein_guess_servings(variants)
                if guess and guess != tmpl.suplein_servings_per_unit:
                    tmpl.suplein_servings_per_unit = guess
                    updated += 1
                continue
            for variant in variants.filtered(lambda v: not v.suplein_servings_per_unit_variant):
                guess = self._suplein_guess_servings(variant)
                if guess:
                    variant.suplein_servings_per_unit_variant = guess
                    updated += 1
        return updated


class ProductProduct(models.Model):
    _inherit = "product.product"

    suplein_servings_per_unit_variant = fields.Integer(
        string="Servicios por unidad (variante)", default=0,
        help="Servicios de esta variante. 0 = usar el valor del producto (plantilla).")
    suplein_servings_effective = fields.Integer(
        string="Servicios por unidad (efectivo)", compute="_compute_suplein_servings_effective",
        help="Valor de la variante si está definido; si no, el del producto.")

    @api.depends("suplein_servings_per_unit_variant", "product_tmpl_id.suplein_servings_per_unit")
    def _compute_suplein_servings_effective(self):
        for product in self:
            product.suplein_servings_effective = (product.suplein_servings_per_unit_variant
                                                  or product.product_tmpl_id.suplein_servings_per_unit)
