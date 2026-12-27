# -*- coding: utf-8 -*-
"""Hooks de Mensajería (C): SMS/correos automáticos enviados, fallos y tope diario LabsMobile."""
from odoo import api, models

from .suplein_notificacion_service import hoy_colombia

SMS_RULE_LABELS = {
    "sale_confirmed": "Pedido confirmado",
    "delivery_shipped": "Pedido en camino",
    "delivery_delivered": "Pedido entregado",
}
EMAIL_RULE_LABELS = {
    "sale_confirmed": "Pedido recibido",
    "delivery_shipped": "Pedido en camino",
    "delivery_delivered": "Pedido entregado",
}
TOPE_DIARIO_TEXT = "Tope diario de SMS alcanzado"


class StockPickingMessagingHook(models.Model):
    _inherit = "stock.picking"

    def _suplein_sms_auto(self, code):
        sent = super()._suplein_sms_auto(code)
        if sent:
            label = SMS_RULE_LABELS.get(code, code)
            target = self.sale_id or self
            partner = self.partner_id or self.sale_id.partner_id
            self.env["suplein.notificacion.service"]._notify(
                "msg_sent",
                "SMS automático enviado: %s (%s)" % (label, target.display_name),
                [
                    ("Canal", "SMS (LabsMobile)"),
                    ("Aviso", label),
                    ("Cliente", partner.name if partner else "Sin cliente"),
                    ("Documento", target.display_name),
                ],
                record=target,
                dedupe_key="msg_sent:sms:%s:%s" % (code, self.id),
            )
        return sent


class SaleOrderMessagingHook(models.Model):
    _inherit = "sale.order"

    def action_confirm(self):
        unsent_ids = set(self.filtered(lambda o: not o.suplein_sms_confirmed_sent).ids)
        res = super().action_confirm()
        if not unsent_ids:
            return res
        service = self.env["suplein.notificacion.service"]
        for order in self.filtered(lambda o: o.id in unsent_ids and o.suplein_sms_confirmed_sent):
            service._notify(
                "msg_sent",
                "SMS automático enviado: Pedido confirmado (%s)" % order.name,
                [
                    ("Canal", "SMS (LabsMobile)"),
                    ("Aviso", SMS_RULE_LABELS["sale_confirmed"]),
                    ("Cliente", order.partner_id.name or "Sin cliente"),
                    ("Pedido", order.name),
                ],
                record=order,
                dedupe_key="msg_sent:sms:sale_confirmed:%s" % order.id,
            )
        return res


class SupleinSmsAutoRule(models.Model):
    _inherit = "suplein.sms.auto.rule"

    def _enviar_correo_a_registro(self, record, partner, es_web=False):
        eligible = False
        if len(self) == 1:
            template = self.email_template_id.sudo() if self.email_template_id else False
            eligible = bool(
                self.supports_email
                and self.email_active_sending
                and self._aplica_correo_a(es_web)
                and template
                and partner
                and (partner.email or "").strip()
                and template.model == record._name
            )
        sent = super()._enviar_correo_a_registro(record, partner, es_web=es_web)
        if len(self) != 1:
            return sent
        label = EMAIL_RULE_LABELS.get(self.code, self.name or self.code)
        target = record.sale_id if (record._name == "stock.picking" and record.sale_id) else record
        service = self.env["suplein.notificacion.service"]
        if sent:
            service._notify(
                "msg_sent",
                "Correo automático enviado: %s (%s)" % (label, target.display_name),
                [
                    ("Canal", "Correo electrónico"),
                    ("Aviso", label),
                    ("Cliente", partner.name if partner else "Sin cliente"),
                    ("Destino", (partner.email or "").strip() if partner else "-"),
                    ("Documento", target.display_name),
                ],
                record=target,
                dedupe_key="msg_sent:email:%s:%s:%s" % (self.code, record._name, record.id),
            )
        elif eligible:
            service._notify(
                "msg_failed_or_limit",
                "Fallo al enviar correo automático: %s (%s)" % (label, target.display_name),
                [
                    ("Tipo", "Correo automático"),
                    ("Regla", self.code),
                    ("Cliente", partner.name if partner else "Sin cliente"),
                    ("Destino", (partner.email or "").strip() if partner else "-"),
                    ("Documento", target.display_name),
                ],
                record=target,
                dedupe_key="email_failed:%s:%s:%s:%s"
                % (self.code, record._name, record.id, hoy_colombia().isoformat()),
            )
        return sent


class SupleinSmsLog(models.Model):
    _inherit = "suplein.sms.log"

    def _suplein_notify_failed_logs(self):
        service = self.env["suplein.notificacion.service"]
        origins = dict(self._fields["origin"].selection)
        for log in self.filtered(lambda l: l.state == "failed"):
            if (log.error or "") == TOPE_DIARIO_TEXT:
                hoy = hoy_colombia()
                service._notify(
                    "msg_failed_or_limit",
                    "Tope diario de SMS LabsMobile alcanzado",
                    [
                        ("Fecha", hoy.strftime("%d/%m/%Y")),
                        ("Detalle", TOPE_DIARIO_TEXT),
                        ("Origen", origins.get(log.origin, log.origin or "-")),
                    ],
                    record=log,
                    dedupe_key="sms_daily_limit:%s" % hoy.isoformat(),
                )
            else:
                lines = [
                    ("Origen", origins.get(log.origin, log.origin or "-")),
                    ("Error", log.error or "Error de envío"),
                ]
                if log.partner_id:
                    lines.append(("Cliente", log.partner_id.name))
                service._notify(
                    "msg_failed_or_limit",
                    "Fallo en envío de SMS (%s)" % origins.get(log.origin, log.origin or "SMS"),
                    lines,
                    record=log,
                    dedupe_key="sms_log_failed:%s" % log.id,
                )

    @api.model_create_multi
    def create(self, vals_list):
        logs = super().create(vals_list)
        logs._suplein_notify_failed_logs()
        return logs

    def write(self, vals):
        entering = (
            self.filtered(lambda l: l.state != "failed")
            if vals.get("state") == "failed"
            else self.browse()
        )
        res = super().write(vals)
        if entering:
            entering._suplein_notify_failed_logs()
        return res


class SupleinLabsmobileService(models.AbstractModel):
    _inherit = "suplein.labsmobile.service"

    @api.model
    def _send_sms(self, msisdn, message, force_test=False):
        res = super()._send_sms(msisdn, message, force_test=force_test)
        if res and res.get("error") == "tope_diario":
            hoy = hoy_colombia()
            cfg = self._get_config()
            self.env["suplein.notificacion.service"]._notify(
                "msg_failed_or_limit",
                "Tope diario de SMS LabsMobile alcanzado",
                [
                    ("Fecha", hoy.strftime("%d/%m/%Y")),
                    ("Límite diario configurado", "%s SMS" % cfg.get("daily_limit", "-")),
                    ("Detalle", TOPE_DIARIO_TEXT),
                ],
                dedupe_key="sms_daily_limit:%s" % hoy.isoformat(),
            )
        return res
