# -*- coding: utf-8 -*-
"""SMS automáticos de entrega (en camino / entregado) leídos de `suplein.sms.auto.rule`.

Resiliencia: ningún fallo de envío (red, sin teléfono, tope diario, regla mal editada) puede
bloquear la validación de stock ni el botón «Marcar entregado»: se captura y se registra.
"""
import logging

from odoo import _, fields, models

_logger = logging.getLogger(__name__)

# código de regla -> campo anti-duplicados
FLAGS = {"delivery_shipped": "suplein_sms_shipped_sent", "delivery_delivered": "suplein_sms_delivered_sent"}
EMAIL_FLAGS = {"delivery_shipped": "suplein_email_shipped_sent", "delivery_delivered": "suplein_email_delivered_sent"}


class StockPicking(models.Model):
    _inherit = "stock.picking"

    suplein_sms_shipped_sent = fields.Boolean(string="SMS «en camino» enviado", copy=False, readonly=True)
    suplein_sms_delivered_sent = fields.Boolean(string="SMS «entregado» enviado", copy=False, readonly=True)
    suplein_email_shipped_sent = fields.Boolean(
        string="Correo «en camino» enviado", default=False, copy=False, readonly=True)
    suplein_email_delivered_sent = fields.Boolean(
        string="Correo «entregado» enviado", default=False, copy=False, readonly=True)

    def button_validate(self):
        pendientes = self.filtered(lambda p: p.state != "done")
        res = super().button_validate()
        for picking in pendientes.filtered(lambda p: p.state == "done"):
            picking._suplein_sms_auto("delivery_shipped")
            picking._suplein_email_auto("delivery_shipped")
        return res

    def action_suplein_marcar_entregado(self):
        pendientes = self.filtered(lambda p: not p.suplein_entregado)
        res = super().action_suplein_marcar_entregado()
        for picking in pendientes.filtered("suplein_entregado"):
            picking._suplein_sms_auto("delivery_delivered")
            picking._suplein_email_auto("delivery_delivered")
        return res

    def _suplein_sms_auto(self, code):
        """Envía el SMS `code` una sola vez. Nunca lanza."""
        self.ensure_one()
        flag = FLAGS[code]
        if self.picking_type_code != "outgoing" or self[flag]:
            return False
        try:
            with self.env.cr.savepoint():
                rule = self.env["suplein.sms.auto.rule"]._get_rule(code)
                partner = self.partner_id or self.sale_id.partner_id
                sale = self.sale_id
                es_web = bool(sale and sale._suplein_es_pedido_medusa())
                valores = {
                    "pedido": sale.name or self.name,
                    "guia": self.suplein_numero_guia,
                    "transportadora": self.suplein_transportadora,
                }
                res = rule._enviar_a_partner(partner, valores, es_web=es_web) if rule else None
                if res and res["ok"]:
                    self[flag] = True
                    self.message_post(body=_("SMS «%s» %s.", rule.name, _("simulado") if res["dry_run"]
                                             else _("enviado")))
                    return True
        except Exception as exc:  # noqa: BLE001 - jamás bloquear stock ni el botón
            _logger.warning("suplein_sms: aviso automático %s no enviado (%s).", code, type(exc).__name__)
        return False

    def _suplein_email_auto(self, code):
        """Envía el correo HTML automático `code` una sola vez. Nunca lanza."""
        self.ensure_one()
        flag = EMAIL_FLAGS[code]
        if self.picking_type_code != "outgoing" or self[flag]:
            return False
        try:
            with self.env.cr.savepoint():
                rule = self.env["suplein.sms.auto.rule"]._get_rule(code)
                partner = self.partner_id or self.sale_id.partner_id
                sale = self.sale_id
                es_web = bool(sale and sale._suplein_es_pedido_medusa())
                if rule and rule._enviar_correo_a_registro(self, partner, es_web=es_web):
                    # sudo acotado: marcar flag técnico sin exigir permisos extra al bodeguero
                    self.sudo()[flag] = True
                    return True
        except Exception as exc:  # noqa: BLE001 - jamás bloquear stock ni el botón
            _logger.warning("suplein_sms: correo automático %s no enviado (%s).", code, type(exc).__name__)
        return False
