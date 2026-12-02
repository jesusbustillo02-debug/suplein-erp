# -*- coding: utf-8 -*-
from odoo import models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def _action_confirm(self):
        """Hook controlado: tras confirmar, registra el movimiento de compra (idempotente).
        No escribe en la orden; las órdenes ya confirmadas (históricas) no pasan por aquí."""
        res = super()._action_confirm()
        orders = self.filtered(lambda o: o.company_id.suplein_puntos_auto)
        if orders:
            self.env["suplein.puntos.movimiento"]._registrar_compras(orders)
        return res
