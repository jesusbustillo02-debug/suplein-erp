# -*- coding: utf-8 -*-
"""SMS opcional «pedido confirmado» (regla `sale_confirmed`, apagada por defecto)."""
import logging

from odoo import fields, models

_logger = logging.getLogger(__name__)


class SaleOrder(models.Model):
    _inherit = "sale.order"

    suplein_sms_confirmed_sent = fields.Boolean(string="SMS de confirmación enviado", copy=False, readonly=True)

    def action_confirm(self):
        res = super().action_confirm()
        for order in self.filtered(lambda o: o.state == "sale" and not o.suplein_sms_confirmed_sent):
            try:
                with self.env.cr.savepoint():
                    rule = self.env["suplein.sms.auto.rule"]._get_rule("sale_confirmed")
                    out = rule._enviar_a_partner(
                        order.partner_id, {"pedido": order.name},
                        es_web=order._suplein_es_pedido_medusa()) if rule else None
                    if out and out["ok"]:
                        order.suplein_sms_confirmed_sent = True
            except Exception as exc:  # noqa: BLE001 - jamás bloquear la confirmación
                _logger.warning("suplein_sms: SMS de pedido confirmado no enviado (%s).", type(exc).__name__)
        return res
