# -*- coding: utf-8 -*-
"""SMS opcional «pedido confirmado» (regla `sale_confirmed`, apagada por defecto) y marca de la
alerta interna de pedido nuevo. Crear o confirmar un pedido a mano no dispara esa alerta."""
import logging

from odoo import fields, models

from . import email_helpers

_logger = logging.getLogger(__name__)


class SaleOrder(models.Model):
    _inherit = "sale.order"

    suplein_sms_confirmed_sent = fields.Boolean(string="SMS de confirmación enviado", copy=False, readonly=True)
    suplein_email_received_sent = fields.Boolean(
        string="Correo «pedido recibido» enviado", default=False, copy=False, readonly=True)

    suplein_sms_internal_alert_sent = fields.Boolean(
        string="Alerta interna de pedido enviada", default=False, copy=False, readonly=True)

    suplein_email_logo_url = fields.Char(compute="_compute_suplein_email_info", store=False)
    suplein_email_puntos_ganados = fields.Integer(compute="_compute_suplein_email_info", store=False)
    suplein_email_puntos_ganados_fmt = fields.Char(compute="_compute_suplein_email_info", store=False)
    suplein_email_puntos_saldo = fields.Integer(compute="_compute_suplein_email_info", store=False)
    suplein_email_puntos_saldo_fmt = fields.Char(compute="_compute_suplein_email_info", store=False)

    def _compute_suplein_email_info(self):
        logo_url = email_helpers.get_email_logo_url(self.env)
        for order in self:
            ganados, saldo = email_helpers.get_order_points_info(self.env, order, order.partner_id)
            order.suplein_email_logo_url = logo_url
            order.suplein_email_puntos_ganados = ganados
            order.suplein_email_puntos_ganados_fmt = email_helpers.format_puntos(ganados)
            order.suplein_email_puntos_saldo = saldo
            order.suplein_email_puntos_saldo_fmt = email_helpers.format_puntos(saldo)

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
        for order in self.filtered(lambda o: o.state == "sale" and not o.suplein_email_received_sent):
            try:
                with self.env.cr.savepoint():
                    rule = self.env["suplein.sms.auto.rule"]._get_rule("sale_confirmed")
                    if rule and rule._enviar_correo_a_registro(
                        order, order.partner_id, es_web=order._suplein_es_pedido_medusa()
                    ):
                        # sudo acotado: marcar flag técnico tras envío exitoso
                        order.sudo().suplein_email_received_sent = True
            except Exception as exc:  # noqa: BLE001 - jamás bloquear la confirmación
                _logger.warning("suplein_sms: correo de pedido recibido no enviado (%s).", type(exc).__name__)
        return res
