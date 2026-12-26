# -*- coding: utf-8 -*-
"""Campos de enlace con WooCommerce y disparadores de la cola (Odoo -> WooCommerce)."""
import logging

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

CTX_SKIP = "suplein_woo_skip"
# Cambios en la plantilla que obligan a sincronizar.
TEMPLATE_TRIGGERS = {
    "list_price", "default_code", "active", "name", "suplein_promo_price",
    "suplein_promo_start_date", "suplein_promo_end_date", "suplein_woo_sync_exclude", "type",
}


class ProductTemplate(models.Model):
    _inherit = "product.template"

    suplein_woo_product_id = fields.Integer(
        string="ID en WooCommerce", readonly=True, copy=False,
        help="ID real del producto en suplein.com. Lo escribe la sincronización; 0 = sin enlazar.")
    suplein_woo_sync_exclude = fields.Boolean(
        string="Excluir de WooCommerce", default=False, copy=False,
        help="Marque los productos internos que no deben subir a la tienda web actual.")
    suplein_woo_last_promo = fields.Boolean(
        string="Promo vigente en la última sincronización Woo", readonly=True, copy=False)

    # ------------------------------------------------------------------
    def _woo_eligibility(self):
        """(ok, motivo). Se ignoran servicios, excluidos y productos sin SKU."""
        self.ensure_one()
        if self.type == "service":
            return False, "Servicio: no se sincroniza."
        if self.suplein_woo_sync_exclude:
            return False, "Producto excluido de WooCommerce."
        variantes = self.with_context(active_test=False).product_variant_ids
        if not variantes.filtered("default_code"):
            return False, "Sin SKU (referencia interna)."
        return True, ""

    def _woo_enqueue(self, motivo):
        """Encola sin bloquear nunca la edición del producto."""
        if self.env.context.get(CTX_SKIP) or not self:
            return
        try:
            with self.env.cr.savepoint():
                self.env["suplein.woo.outbox"]._enqueue(self, motivo)
        except Exception:  # noqa: BLE001 - la cola jamás debe impedir guardar un producto
            _logger.warning("Puente Woo: no se pudo encolar %s productos.", len(self), exc_info=True)

    @api.model_create_multi
    def create(self, vals_list):
        templates = super().create(vals_list)
        templates._woo_enqueue("alta")
        return templates

    def write(self, vals):
        res = super().write(vals)
        if TEMPLATE_TRIGGERS & set(vals):
            self._woo_enqueue("cambio de producto")
        return res

    def _woo_linked(self):
        """True si algo de esta plantilla ya está enlazado en WooCommerce (producto, variación o simple)."""
        self.ensure_one()
        variantes = self.with_context(active_test=False).product_variant_ids
        return bool(self.suplein_woo_product_id or variantes.filtered("suplein_woo_simple_product_id"))
