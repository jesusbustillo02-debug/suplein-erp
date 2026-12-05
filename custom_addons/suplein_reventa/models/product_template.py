# -*- coding: utf-8 -*-
import re

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

# Sufijo de servicios en los SKU SUPLEIN, p. ej. CRE-IMN-133S, PRO-VIT-BEF-ISO-30S-2LB.
_SERVINGS_SKU_RE = re.compile(r"(?:^|-)(\d{1,4})S(?:-|$)")
_SERVINGS_NAME_RE = re.compile(r"(\d{1,4})\s*servicios?", re.IGNORECASE)

DEFAULT_SERVINGS = 30


class ProductTemplate(models.Model):
    _inherit = "product.template"

    # product.product lo hereda automáticamente (_inherits de product.template).
    # 1 servicio = 1 día de consumo. 0 = el producto no genera seguimiento de reventa.
    suplein_servings_per_unit = fields.Integer(
        string="Número de servicios", compute="_compute_suplein_servings_per_unit",
        store=True, readonly=False, precompute=True,
        help="Servicios (porciones) que trae una unidad; 1 servicio = 1 día de consumo. Es la fuente "
             "única que usa el módulo de Reventa para calcular cuándo se le acaba el producto al "
             "cliente. 0 excluye el producto del seguimiento de reventa. Por defecto 30 en "
             "productos físicos almacenables y 0 en servicios. No admite negativos.")

    _sql_constraints = [
        ("suplein_servings_per_unit_non_negative", "CHECK (suplein_servings_per_unit >= 0)",
         "El número de servicios no puede ser negativo."),
    ]

    @api.constrains("suplein_servings_per_unit")
    def _check_suplein_servings_per_unit(self):
        for tmpl in self:
            if tmpl.suplein_servings_per_unit < 0:
                raise ValidationError(_("El número de servicios de «%s» no puede ser negativo.",
                                        tmpl.display_name))

    @api.depends("type", "is_storable")
    def _compute_suplein_servings_per_unit(self):
        for tmpl in self:
            if tmpl.type == "consu" and tmpl.is_storable:
                tmpl.suplein_servings_per_unit = tmpl.suplein_servings_per_unit or DEFAULT_SERVINGS
            else:
                tmpl.suplein_servings_per_unit = 0

    @api.model
    def _suplein_guess_servings(self, product):
        """Sugiere el número de servicios desde el SKU (`-30S`) o el nombre (`30 servicios`)."""
        for text, regex in ((product.default_code or "", _SERVINGS_SKU_RE),
                            (product.display_name or "", _SERVINGS_NAME_RE)):
            match = regex.search(text.upper() if regex is _SERVINGS_SKU_RE else text)
            if match and int(match.group(1)) > 0:
                return int(match.group(1))
        return 0

    def action_suplein_suggest_servings(self):
        """Acción manual (opt-in): rellena el número de servicios desde SKU/nombre.

        - Productos de 1 variante: solo si la plantilla sigue en el predeterminado (30).
        - Productos multivariante: en cada variante sin valor propio (0), sin tocar la plantilla.
        Devuelve el número de plantillas/variantes actualizadas.
        """
        updated = 0
        for tmpl in self:
            if not (tmpl.type == "consu" and tmpl.is_storable):
                continue          # servicios/membresías (SUPLEIN-PREMIUM-ANUAL...) quedan en 0
            variants = tmpl.product_variant_ids
            if len(variants) == 1:
                if tmpl.suplein_servings_per_unit != DEFAULT_SERVINGS:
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
        string="Número de servicios (variante)", default=0,
        help="Servicios de esta variante. 0 = usar el número de servicios del producto. "
             "No admite negativos.")
    suplein_servings_effective = fields.Integer(
        string="Número de servicios (efectivo)", compute="_compute_suplein_servings_effective",
        help="Valor de la variante si está definido; si no, el del producto. Los servicios "
             "(type='service') siempre valen 0.")

    _sql_constraints = [
        ("suplein_servings_per_unit_variant_non_negative",
         "CHECK (suplein_servings_per_unit_variant >= 0)",
         "El número de servicios de la variante no puede ser negativo."),
    ]

    @api.constrains("suplein_servings_per_unit_variant")
    def _check_suplein_servings_per_unit_variant(self):
        for product in self:
            if product.suplein_servings_per_unit_variant < 0:
                raise ValidationError(_("El número de servicios de «%s» no puede ser negativo.",
                                        product.display_name))

    @api.depends("suplein_servings_per_unit_variant", "product_tmpl_id.suplein_servings_per_unit",
                 "type")
    def _compute_suplein_servings_effective(self):
        for product in self:
            if product.type == "service":
                product.suplein_servings_effective = 0
                continue
            product.suplein_servings_effective = (product.suplein_servings_per_unit_variant
                                                  or product.product_tmpl_id.suplein_servings_per_unit)
