# -*- coding: utf-8 -*-
import logging

from odoo import models

from .suplein_premium_activacion import SKU_PREMIUM

_logger = logging.getLogger(__name__)


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def _action_confirm(self):
        # Antes de registrar los puntos de la compra: quien compra Premium ya gana con el
        # multiplicador Premium en esa misma orden. No escribe en la orden ni en sus líneas.
        self._suplein_premium_activar()
        return super()._action_confirm()

    def _suplein_premium_activar(self):
        producto = self.env["product.product"].with_context(active_test=False).search(
            [("default_code", "=", SKU_PREMIUM)], limit=1)
        if not producto:
            return
        pendientes = []
        for order in self:
            cantidad = sum(order.order_line.filtered(lambda l: l.product_id == producto).mapped("product_uom_qty"))
            anios = int(cantidad)
            if anios > 0:
                pendientes.append((order.id, order.partner_id.commercial_partner_id.id, anios))
        if not pendientes:
            return
        # La vigencia la escribe el usuario técnico (permiso de escritura sobre contactos y la
        # bitácora); el vendedor no necesita derechos de edición de contactos ni sudo.
        Activacion = self.env["suplein.medusa.customer.snapshot"]._entorno_puente(
            "suplein.premium.activacion")
        if Activacion is None:
            _logger.error("Puente Medusa: falta el usuario técnico; no se activó Suplein Premium.")
            return
        for order_id, partner_id, anios in pendientes:
            Activacion._registrar(order_id, partner_id, anios)

    def _action_cancel(self):
        # Después de que suplein_puntos anule los puntos: la compra Premium cancelada deja de contar
        # y la vigencia se recalcula con las compras restantes. No escribe en la orden.
        res = super()._action_cancel()
        canceladas = self.filtered(lambda o: o.state == "cancel")
        if canceladas:
            Activacion = self.env["suplein.medusa.customer.snapshot"]._entorno_puente(
                "suplein.premium.activacion")
            if Activacion is None:
                _logger.error("Puente Medusa: falta el usuario técnico; no se revirtió Suplein Premium.")
            else:
                Activacion._revertir_por_ordenes(canceladas.ids)
        return res
