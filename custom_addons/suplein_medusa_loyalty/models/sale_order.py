# -*- coding: utf-8 -*-
"""Pedidos web fuera de los programas de lealtad / cupones de Odoo (`sale_loyalty`).

CLAUDE.md §3.1: Medusa es dueño de cupones, combos y promociones; el pedido web llega con el precio
realmente cobrado y Odoo lo registra tal cual (validación estricta del total). Si `sale_loyalty`
aplicara al confirmar un programa automático de Odoo, cambiaría lo cobrado y, además, el usuario
técnico del puente no tiene (ni debe tener) acceso a `loyalty.card`. Los pedidos manuales de Odoo
siguen usando los programas con normalidad.
"""
from odoo import models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def _update_programs_and_rewards(self):
        if self.medusa_order_id:
            return None
        return super()._update_programs_and_rewards()

    def _add_loyalty_history_lines(self):
        manuales = self.filtered(lambda o: not o.medusa_order_id)
        if manuales:
            return super(SaleOrder, manuales)._add_loyalty_history_lines()
        return None
