# -*- coding: utf-8 -*-
from odoo import api, models


class SupleinPuntosMovimiento(models.Model):
    _inherit = "suplein.puntos.movimiento"

    @api.model_create_multi
    def create(self, vals_list):
        """Tras registrar un movimiento (compra, canje, reverso, anulación o ajuste), encola el
        nuevo saldo de los clientes enlazados con Medusa. Solo lee el libro: nunca lo reescribe."""
        movimientos = super().create(vals_list)
        self.env["suplein.medusa.customer.snapshot"]._sincronizar_desde_evento(movimientos.partner_id.ids)
        return movimientos
