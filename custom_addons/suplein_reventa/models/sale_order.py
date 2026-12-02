# -*- coding: utf-8 -*-
from odoo import models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def action_confirm(self):
        """Al confirmar, registra en el panel de reventa las líneas cuyo producto tenga
        Número de servicios > 0 (idempotente por línea; no escribe en la venta)."""
        res = super().action_confirm()
        self.env["suplein.reventa.seguimiento"]._registrar_desde_ordenes(
            self.filtered(lambda o: o.state == "sale"))
        return res
