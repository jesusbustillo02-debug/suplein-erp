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

        Solo cambia productos de una variante cuyo valor sigue en el predeterminado (30).
        """
        updated = 0
        for tmpl in self:
            if len(tmpl.product_variant_ids) != 1 or tmpl.suplein_servings_per_unit != 30:
                continue
            guess = self._suplein_guess_servings(tmpl.product_variant_ids)
            if guess and guess != tmpl.suplein_servings_per_unit:
                tmpl.suplein_servings_per_unit = guess
                updated += 1
        return updated
