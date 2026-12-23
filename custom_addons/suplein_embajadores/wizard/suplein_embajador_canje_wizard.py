# -*- coding: utf-8 -*-
from odoo import fields, models


class SupleinEmbajadorCanjeWizard(models.TransientModel):
    _name = "suplein.embajador.canje.wizard"
    _description = "Marcar canje mensual de embajador"

    month_id = fields.Many2one("suplein.embajador.mes", string="Constancia", required=True, readonly=True)
    score_percent = fields.Float(related="month_id.score_percent")
    product_note = fields.Char(string="Suplemento entregado", required=True)

    def action_confirmar(self):
        self.ensure_one()
        self.month_id._suplein_canjear(self.product_note)
        return {"type": "ir.actions.act_window_close"}
