# -*- coding: utf-8 -*-
"""SKU puente Odoo ↔ Medusa: `product.product.default_code` = `sku` de Medusa.

- Formato: MAYÚSCULAS, dígitos y guiones, sin espacios ni tildes (`^[A-Z0-9][A-Z0-9-]*$`).
- Unicidad: índice único parcial en PostgreSQL (incluye variantes archivadas: un SKU nunca se reutiliza).
"""
import re

from odoo import _, api, models
from odoo.exceptions import ValidationError
from odoo.tools.sql import index_exists

from .product_template import CTX_SKIP_OUTBOX

SKU_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{0,63}$")
SKU_UNIQUE_INDEX = "suplein_product_product_default_code_uniq"


class ProductProduct(models.Model):
    _inherit = "product.product"

    def init(self):
        super().init()
        if not index_exists(self.env.cr, SKU_UNIQUE_INDEX):
            # SQL estático (sin interpolación): índice único parcial sobre el SKU puente.
            self.env.cr.execute("""
                CREATE UNIQUE INDEX suplein_product_product_default_code_uniq
                    ON product_product (default_code)
                 WHERE default_code IS NOT NULL AND default_code != ''
            """)

    @api.constrains("default_code")
    def _check_suplein_sku_formato(self):
        for product in self:
            code = product.default_code
            if code and not SKU_RE.match(code):
                raise ValidationError(_(
                    "Referencia interna (SKU) inválida: «%(sku)s». Use solo MAYÚSCULAS, dígitos y guiones, "
                    "sin espacios ni tildes (p. ej. PRO-WHE-5LB).", sku=code))

    def write(self, vals):
        res = super().write(vals)
        if "suplein_variant_price" in vals and not self.env.context.get(CTX_SKIP_OUTBOX):
            # Precio propio de la variante: encola de inmediato `catalog.sku.updated` con su
            # `price_cop` exacto (el cron de 10 min queda como respaldo). Nunca bloquea la edición.
            self.env["suplein.medusa.catalog.snapshot"]._sincronizar_desde_inventario(
                self.with_context(active_test=False).ids)
        return res
