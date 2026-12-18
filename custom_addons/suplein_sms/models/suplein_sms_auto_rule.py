# -*- coding: utf-8 -*-
"""Mensajes SMS automáticos editables (entrega, pedido, recompra, alerta de stock).

Cada regla es un evento del ERP: se puede encender/apagar y su texto se edita desde
SMS Marketing > Mensajes automáticos. El envío usa siempre el servicio privado de LabsMobile
(`_send_sms`: dry_run, GSM-7 <= 155 y tope diario). Nada de lo que hay aquí es invocable por RPC.
"""
import logging
import re

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from odoo.addons.suplein_reventa.models.labsmobile_service import MAX_LEN

from . import sms_text

_logger = logging.getLogger(__name__)

_VAR_RE = re.compile(r"\{(\w+)\}")
_PERSONA = ("nombre", "primer_nombre")
_REVENTA_VARS = _PERSONA + ("producto", "dias", "servicios")

# Variables permitidas y datos de ejemplo por evento.
EVENTOS = {
    "delivery_shipped": _PERSONA + ("pedido", "guia", "transportadora"),
    "delivery_delivered": _PERSONA + ("pedido", "guia", "transportadora"),
    "sale_confirmed": _PERSONA + ("pedido",),
    "reventa_15d": _REVENTA_VARS,
    "reventa_7d": _REVENTA_VARS,
    "reventa_0d": _REVENTA_VARS,
    "stock_alert": ("producto", "sku", "stock"),
}
MUESTRA = {
    "nombre": "Maria Perez", "primer_nombre": "Maria", "pedido": "S00042", "guia": "GU123456",
    "transportadora": "Servientrega", "producto": "Whey Protein 2 lb", "dias": "7 dias",
    "servicios": "30", "sku": "WHEY-2LB", "stock": "1",
}


class SupleinSmsAutoRule(models.Model):
    _name = "suplein.sms.auto.rule"
    _description = "Mensaje SMS automático"
    _order = "sequence, id"

    sequence = fields.Integer(default=10)
    code = fields.Char(string="Código", required=True, copy=False, index=True, readonly=True,
                       help="Identificador técnico del evento. No se puede cambiar.")
    name = fields.Char(string="Aviso", required=True)
    active_sending = fields.Boolean(string="Envío activo", default=True)
    body = fields.Text(string="Mensaje", required=True)
    respect_opt_out = fields.Boolean(
        string="Respetar «No recibir SMS»", default=False,
        help="Apagado en avisos transaccionales (pedido/entrega); encendido en comerciales (recompra).")
    channel_scope = fields.Selection(
        [("all", "Todos los pedidos"), ("manual_only", "Solo locales / WhatsApp"),
         ("web_only", "Solo tienda web (Medusa)")], string="Pedidos", default="all", required=True,
        help="Evita el doble SMS cuando la tienda web ya envía sus propios avisos.")
    char_count = fields.Integer(string="Caracteres", compute="_compute_texto")
    gsm_warning = fields.Char(string="Aviso de longitud", compute="_compute_texto")
    available_variables = fields.Char(string="Variables permitidas", compute="_compute_variables")
    preview_text = fields.Text(string="Vista previa", compute="_compute_texto")

    _sql_constraints = [("code_unique", "UNIQUE(code)", "El código del mensaje debe ser único.")]

    # ------------------------------------------------------------------
    # Helpers de texto (sin eval ni str.format)
    # ------------------------------------------------------------------
    def _variables(self):
        self.ensure_one()
        return EVENTOS.get(self.code, _PERSONA)

    @api.model
    def _render_text(self, body, valores, permitidas):
        """Sustituye {variable} en una sola pasada. Variables desconocidas o vacías quedan en
        blanco; llaves sueltas se descartan al sanear. Nunca lanza por el contenido del texto."""
        def sub(match):
            nombre = match.group(1)
            if nombre not in permitidas:
                return ""
            valor = valores.get(nombre)
            return "" if valor is None or valor is False else str(valor)

        texto = _VAR_RE.sub(sub, str(body or ""))
        texto = sms_text.limpiar_puntuacion(texto)
        return self.env["suplein.labsmobile.service"].sanitize_gsm(texto, 1000)

    def _render(self, valores):
        """Texto final listo para `_send_sms` (GSM-7, <= 155)."""
        self.ensure_one()
        svc = self.env["suplein.labsmobile.service"]
        return svc.sanitize_gsm(self._render_text(self.body, valores, self._variables()))

    @api.depends("body", "code")
    def _compute_texto(self):
        svc = self.env["suplein.labsmobile.service"]
        for rec in self:
            limpio = svc.sanitize_gsm(rec.body, 1000)
            preview = rec._render_text(rec.body, MUESTRA, rec._variables())
            rec.char_count = len(limpio)
            rec.preview_text = svc.sanitize_gsm(preview)
            largo = max(len(limpio), len(preview))
            rec.gsm_warning = (
                _("Supera %s caracteres: se recortará al enviarlo.", MAX_LEN) if largo > MAX_LEN else False)

    @api.depends("code")
    def _compute_variables(self):
        for rec in self:
            rec.available_variables = ", ".join("{%s}" % v for v in rec._variables())

    # ------------------------------------------------------------------
    # Validaciones y protección de datos de sistema
    # ------------------------------------------------------------------
    @api.constrains("body", "code")
    def _check_body(self):
        for rec in self:
            malas = sms_text.placeholders_desconocidos(rec.body, rec._variables())
            if malas:
                raise ValidationError(_("Variables no permitidas para este aviso: %(malas)s. Use: %(ok)s.",
                                        malas=", ".join(malas), ok=rec.available_variables))
            if not self.env["suplein.labsmobile.service"].sanitize_gsm(rec.body, 1000):
                raise ValidationError(_("El mensaje no puede quedar vacío."))

    def write(self, vals):
        if "code" in vals and any(rec.code != vals["code"] for rec in self):
            raise UserError(_("El código de un mensaje automático no se puede cambiar."))
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _unlink_never(self):
        if EVENTOS.keys() & set(self.mapped("code")):
            raise UserError(_("Los mensajes automáticos del sistema no se pueden borrar: apáguelos."))

    # ------------------------------------------------------------------
    # Envío (privado; sin RPC)
    # ------------------------------------------------------------------
    @api.model
    def _get_rule(self, code):
        """Regla (o vacío) por código. Lectura con sudo acotado: quien valida una entrega puede
        no ser vendedor, pero el aviso lo dispara el sistema, no el usuario."""
        return self.sudo().search([("code", "=", code)], limit=1)

    def _aplica_a(self, es_web):
        self.ensure_one()
        return (self.channel_scope == "all"
                or (self.channel_scope == "web_only") == bool(es_web))

    def _enviar_a_partner(self, partner, valores, es_web=False, force_test=False):
        """Envía la regla a `partner`. Devuelve el resultado de `_send_sms` o None si se omite
        (apagada, otro canal, sin teléfono o con opt-out). Registra en `suplein.sms.log`."""
        self.ensure_one()
        if (not self.active_sending and not force_test) or not self._aplica_a(es_web) or not partner:
            return None
        if self.respect_opt_out and partner._suplein_sms_bloqueado():
            return None
        msisdn = partner._suplein_sms_msisdn()
        texto = self._render(dict(valores, nombre=" ".join((partner.name or "").split()),
                                  primer_nombre=(partner.name or "").split(" ")[0].title()))
        if not msisdn or not texto:
            return None
        # sudo acotado: el aviso lo dispara el sistema por un evento, con destino y texto que
        # salen del pedido y de la regla, nunca de un parámetro del usuario.
        res = self.env["suplein.labsmobile.service"].sudo()._send_sms(msisdn, texto, force_test=force_test)
        Log = self.env["suplein.sms.log"]
        # sudo acotado: el historial no tiene permiso de creación para ningún usuario.
        Log.sudo().create(dict(Log._vals_resultado(res), phone=msisdn, body=texto, origin="auto",
                               partner_id=partner.id, user_id=self.env.uid))
        return res
