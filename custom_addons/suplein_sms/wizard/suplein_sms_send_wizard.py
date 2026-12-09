# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..models import sms_text


class SupleinSmsSendWizard(models.TransientModel):
    _name = "suplein.sms.send.wizard"
    _description = "Enviar SMS a un contacto"

    partner_id = fields.Many2one("res.partner", string="Contacto", required=True, readonly=True)
    phone = fields.Char(string="Teléfono", compute="_compute_destino")
    opt_out = fields.Boolean(compute="_compute_destino")
    template_id = fields.Many2one("suplein.sms.template", string="Plantilla",
                                  domain="[('reventa_stage', '=', False)]")
    body = fields.Text(string="Mensaje", required=True)
    preview = fields.Text(string="Texto final", compute="_compute_preview")
    char_count = fields.Integer(string="Caracteres", compute="_compute_preview")
    segment_count = fields.Integer(string="Segmentos", compute="_compute_preview")
    truncated = fields.Boolean(compute="_compute_preview")

    @api.onchange("template_id")
    def _onchange_template_id(self):
        if self.template_id:
            self.body = self.template_id.body

    @api.depends("partner_id")
    def _compute_destino(self):
        for rec in self:
            rec.phone = rec.partner_id and rec.partner_id._suplein_sms_msisdn() or False
            rec.opt_out = bool(rec.partner_id) and rec.partner_id._suplein_sms_bloqueado()

    @api.depends("partner_id", "body")
    def _compute_preview(self):
        svc = self.env["suplein.labsmobile.service"]
        for rec in self:
            completo = sms_text.render(rec.body, rec.partner_id)
            rec.preview = svc.sanitize_gsm(completo)
            rec.char_count, rec.segment_count = sms_text.segmentos(rec.preview)
            rec.truncated = len(svc.sanitize_gsm(completo, 10000)) > len(rec.preview)

    def action_send(self):
        self.ensure_one()
        svc = self.env["suplein.labsmobile.service"]
        svc._check_puede_enviar()
        partner = self.partner_id
        partner.check_access("read")
        if partner._suplein_sms_bloqueado():
            raise UserError(_("Este contacto pidió no recibir SMS."))
        numero = partner._suplein_sms_msisdn()
        if not numero:
            raise UserError(_("El contacto no tiene un celular colombiano válido."))
        if numero in self.env["suplein.sms.campaign"]._numeros_excluidos():
            raise UserError(_("Ese número pertenece a un contacto que pidió no recibir SMS."))
        malos = sms_text.placeholders_desconocidos(self.body)
        if malos:
            raise UserError(_("Variables no reconocidas: %s", ", ".join(malos)))
        texto = svc.sanitize_gsm(sms_text.render(self.body, partner))
        if not texto:
            raise UserError(_("El mensaje está vacío."))
        res = svc._send_sms(numero, texto)
        Log = self.env["suplein.sms.log"]
        # sudo acotado: el historial no tiene permiso de creación para ningún usuario.
        log = Log.sudo().create(dict(
            Log._vals_resultado(res), partner_id=partner.id, phone=numero, origin="manual",
            template_id=self.template_id.id, body=texto, user_id=self.env.uid))
        if res["ok"]:
            modo = _("simulado, no entregado") if res["dry_run"] else _("enviado")
            partner._message_log(body=_("SMS %(modo)s: %(texto)s", modo=modo, texto=texto))
            titulo, mensaje = _("SMS %s", modo), texto
        else:
            partner._message_log(body=_("SMS no enviado (%(error)s): %(texto)s",
                                        error=log.error, texto=texto))
            titulo, mensaje = _("SMS no enviado"), log.error
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": titulo, "message": mensaje,
                       "type": ("warning" if res["dry_run"] else "success") if res["ok"] else "danger",
                       "next": {"type": "ir.actions.act_window_close"}},
        }
