# -*- coding: utf-8 -*-
"""SKU puente Odoo ↔ Medusa (`product.product.default_code`) y disparadores por variante.

- Formato: MAYÚSCULAS, dígitos y guiones, sin espacios ni tildes (`^[A-Z0-9][A-Z0-9-]*$`).
- Unicidad: índice único parcial en PostgreSQL (incluye variantes archivadas: un SKU nunca se reutiliza).
- Cambios en `suplein_variant_price` o en la oferta de la variante (`suplein_promo_price`,
  `suplein_promo_start_date`, `suplein_promo_end_date`) encolan `catalog.sku.updated` de inmediato
  **solo para esa variante**.
"""
import re

from odoo import _, api, models
from odoo.exceptions import ValidationError
from odoo.tools.sql import index_exists

from .product_template import CTX_SKIP_OUTBOX

SKU_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{0,63}$")
SKU_UNIQUE_INDEX = "suplein_product_product_default_code_uniq"
VARIANT_SYNC_FIELDS = frozenset({
    "suplein_variant_price",
    "suplein_promo_price",
    "suplein_promo_start_date",
    "suplein_promo_end_date",
})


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

    @api.model_create_multi
    def create(self, vals_list):
        products = super().create(vals_list)
        if not self.env.context.get(CTX_SKIP_OUTBOX) and any(VARIANT_SYNC_FIELDS & set(v) for v in vals_list):
            self.env["suplein.medusa.catalog.snapshot"]._sincronizar_desde_inventario(
                products.with_context(active_test=False).ids)
        return products

    def write(self, vals):
        res = super().write(vals)
        if (VARIANT_SYNC_FIELDS & set(vals)) and not self.env.context.get(CTX_SKIP_OUTBOX):
            # Precio propio u oferta de la variante: encola de inmediato `catalog.sku.updated`
            # solo para las variantes modificadas (el cron de 10 min cubre transiciones y respaldos).
            self.env["suplein.medusa.catalog.snapshot"]._sincronizar_desde_inventario(
                self.with_context(active_test=False).ids)
        return res

    def _suplein_aplicar_promo_medusa(self, promo_price_cop, promo_ends_at, promo_starts_at=None):
        """Aplica una promoción decidida en Medusa Admin directamente sobre esta variante
        (`promo_price_cop`: entero COP del SKU o None; `promo_ends_at` / `promo_starts_at`:
        datetime UTC naive o None) sin afectar a las variantes hermanas y sin eco hacia Medusa.

        El usuario técnico no tiene permiso de escritura sobre productos (mínimo privilegio):
        la escritura usa un `sudo()` acotado únicamente a estos tres campos de promoción, solo
        tras validar y solo sobre la variante del SKU autenticado por HMAC.
        """
        self.ensure_one()
        if self.type == "service":
            raise ValidationError(_("Los servicios no admiten precio en promoción."))
        promo = int(promo_price_cop or 0)
        if promo < 0:
            raise ValidationError(_("El precio en promoción no puede ser negativo."))
        if promo == 0 and (promo_starts_at or promo_ends_at):
            raise ValidationError(_("No se admiten fechas de promoción sin precio en promoción."))
        if promo > 0:
            precio_regular = int(round(self.lst_price))
            if promo >= precio_regular:
                raise ValidationError(_(
                    "El precio en promoción (%(promo)s) debe ser mayor que 0 y estrictamente menor "
                    "que el precio de venta (%(price)s).", promo=promo, price=precio_regular))
            if promo_starts_at and promo_ends_at and promo_starts_at >= promo_ends_at:
                raise ValidationError(_(
                    "La fecha de inicio de promoción debe ser estrictamente anterior a la fecha de fin."))
            vals = {
                "suplein_promo_price": promo,
                "suplein_promo_start_date": promo_starts_at or False,
                "suplein_promo_end_date": promo_ends_at or False,
            }
        else:
            vals = {
                "suplein_promo_price": 0.0,
                "suplein_promo_start_date": False,
                "suplein_promo_end_date": False,
            }

        Snapshot = self.env["suplein.medusa.catalog.snapshot"]
        # Con eventos de catálogo de este SKU aún sin enviar, estos llevarían la promoción vieja y
        # pisarían el cambio de Medusa: se encola una revisión nueva solo para esta variante.
        pendientes = self.env["suplein.medusa.outbox"].search_count([
            ("event_type", "=", "catalog.sku.updated"), ("state", "in", ("pendiente", "error")),
            ("dedupe_key", "=like", "catalog:%s:r%%" % self.default_code)])
        self.sudo().with_context(**{CTX_SKIP_OUTBOX: True}).write(vals)
        self.invalidate_recordset()
        if not pendientes:
            foto = Snapshot.search([("sku", "=", self.default_code)], limit=1)
            if foto and foto.publicado:
                vigente, fin = Snapshot._promo_vigente(self)
                foto.write({"promo_publicada": vigente, "promo_fin_publicada": fin})
        else:
            Snapshot._sincronizar_desde_inventario([self.id])
        return {
            "promo_price_cop": promo or None,
            "promo_starts_at": (promo_starts_at.strftime("%Y-%m-%dT%H:%M:%SZ")
                                if promo and promo_starts_at else None),
            "promo_ends_at": (promo_ends_at.strftime("%Y-%m-%dT%H:%M:%SZ")
                              if promo and promo_ends_at else None),
            "price_cop": Snapshot._precio_base(self),
        }
