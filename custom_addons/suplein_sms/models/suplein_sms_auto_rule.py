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
from .suplein_sms_stock_alert import PARAM_PHONE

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
# Alertas al equipo de SUPLEIN por un pedido nuevo: van a números internos, no al cliente.
_PEDIDO_VARS = ("pedido", "nombre", "telefono", "total", "ciudad", "canal", "items_count", "estado_pago")
ALERTAS_PEDIDO = ("internal_order_whatsapp", "internal_order_medusa")
EMAIL_ORDER_RULES = ("sale_confirmed", "delivery_shipped", "delivery_delivered")
_EMAIL_DEFAULTS = {
    "sale_confirmed": ("suplein_sms.mail_template_order_received", True, "manual_only"),
    "delivery_shipped": ("suplein_sms.mail_template_order_shipped", True, "all"),
    "delivery_delivered": ("suplein_sms.mail_template_order_delivered", True, "all"),
}
EVENTOS.update(dict.fromkeys(ALERTAS_PEDIDO, _PEDIDO_VARS))
CANALES = {"internal_order_whatsapp": "WhatsApp", "internal_order_medusa": "Web"}
MAX_NOMBRE_ALERTA = 40
MUESTRA = {
    "nombre": "Maria Perez", "primer_nombre": "Maria", "pedido": "S00042", "guia": "GU123456",
    "transportadora": "Servientrega", "producto": "Whey Protein 2 lb", "dias": "7 dias",
    "servicios": "30", "sku": "WHEY-2LB", "stock": "1", "telefono": "3001234567",
    "total": "130.000", "ciudad": "Barranquilla", "canal": "WhatsApp", "items_count": "2",
    "estado_pago": "Cotizacion",
}
MUESTRA_POR_CODIGO = {"internal_order_medusa": {"canal": "Web", "estado_pago": "Pagado"}}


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
    internal_phones = fields.Char(
        string="Números internos",
        help="Celulares colombianos que reciben la alerta, separados por coma. Vacío: se usa el "
             "celular interno de SMS Marketing > Alertas de stock.")
    is_internal_order = fields.Boolean(compute="_compute_is_internal_order")
    supports_email = fields.Boolean(compute="_compute_supports_email")
    email_active_sending = fields.Boolean(
        string="Correo activo", default=False,
        help="Enciende o apaga el envío automático de correo HTML para este estado de pedido, "
             "de forma independiente al SMS.")
    email_channel_scope = fields.Selection(
        [("all", "Todos los pedidos"), ("manual_only", "Solo locales / WhatsApp"),
         ("web_only", "Solo tienda web (Medusa)")],
        string="Pedidos (correo)", default="all", required=True,
        help="Evita correos duplicados cuando la tienda web ya envía su propia confirmación.")
    email_template_id = fields.Many2one(
        "mail.template", string="Plantilla de correo",
        help="Plantilla HTML editable asociada a este estado de pedido.")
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

    @api.depends("code")
    def _compute_is_internal_order(self):
        for rec in self:
            rec.is_internal_order = rec.code in ALERTAS_PEDIDO

    @api.depends("code")
    def _compute_supports_email(self):
        for rec in self:
            rec.supports_email = rec.code in EMAIL_ORDER_RULES

    def action_open_email_template(self):
        """Abre la plantilla HTML asociada en vista formulario para editarla."""
        self.ensure_one()
        if not self.email_template_id:
            return False
        return {
            "type": "ir.actions.act_window",
            "name": _("Plantilla de correo"),
            "res_model": "mail.template",
            "res_id": self.email_template_id.id,
            "view_mode": "form",
            "target": "current",
        }

    @api.depends("body", "code")
    def _compute_texto(self):
        svc = self.env["suplein.labsmobile.service"]
        for rec in self:
            limpio = svc.sanitize_gsm(rec.body, 1000)
            muestra = dict(MUESTRA, **MUESTRA_POR_CODIGO.get(rec.code, {}))
            preview = rec._render_text(rec.body, muestra, rec._variables())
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

    @api.constrains("internal_phones")
    def _check_internal_phones(self):
        svc = self.env["suplein.labsmobile.service"]
        for rec in self:
            if any(not svc.normalize_phone_co(n) for n in (rec.internal_phones or "").split(",") if n.strip()):
                raise ValidationError(_("Números internos: use celulares colombianos (3XXXXXXXXX) "
                                        "separados por coma."))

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

    def _aplica_correo_a(self, es_web):
        self.ensure_one()
        return (self.email_channel_scope == "all"
                or (self.email_channel_scope == "web_only") == bool(es_web))

    @api.model
    def _suplein_init_email_defaults(self):
        """Enlaza las plantillas HTML oficiales a las reglas de pedido solo si aún no tienen
        plantilla asignada, sin sobrescribir ediciones previas del usuario."""
        for code, (xmlid, active_default, scope_default) in _EMAIL_DEFAULTS.items():
            rule = self.sudo().search([("code", "=", code)], limit=1)
            template = self.env.ref(xmlid, raise_if_not_found=False)
            if rule and template and not rule.email_template_id:
                rule.sudo().write({
                    "email_template_id": template.id,
                    "email_active_sending": active_default,
                    "email_channel_scope": scope_default,
                })

    def _enviar_correo_a_registro(self, record, partner, es_web=False):
        """Envía el correo HTML de esta regla sobre `record` al `partner`.
        Devuelve True si se envió sin error; False si se omitió o falló.
        Privado (sin RPC) y nunca lanza para no bloquear ventas ni inventario."""
        self.ensure_one()
        if (not self.supports_email or not self.email_active_sending
                or not self._aplica_correo_a(es_web) or not self.email_template_id):
            return False
        email = (partner.email or "").strip() if partner else ""
        if not email:
            return False
        # sudo acotado: quien confirma/valida puede no tener acceso a mail.template/mail.mail;
        # la plantilla y el registro salen de la regla y del evento, nunca de parámetros RPC.
        template = self.email_template_id.sudo()
        if template.model != record._name:
            _logger.warning(
                "suplein_sms: plantilla de correo %s incompatible con %s.",
                template.id, record._name,
            )
            return False
        mail_id = template.send_mail(record.id, force_send=True, raise_exception=False)
        if not mail_id:
            return False
        mail = self.env["mail.mail"].sudo().browse(mail_id)
        if mail.exists() and mail.state == "exception":
            _logger.warning(
                "suplein_sms: correo automático %s en estado exception para %s(%s).",
                self.code, record._name, record.id,
            )
            return False
        return True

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

    # ------------------------------------------------------------------
    # Alerta interna de pedido nuevo (WhatsApp / tienda web)
    # ------------------------------------------------------------------
    def _telefonos_internos(self):
        """MSISDN válidos y sin repetir: los de la regla o, si está vacía, el interno de stock."""
        self.ensure_one()
        crudo = (self.internal_phones or "").strip()
        if not crudo:
            # sudo acotado a leer un parámetro propio.
            crudo = self.env["ir.config_parameter"].sudo().get_param(PARAM_PHONE) or ""
        svc = self.env["suplein.labsmobile.service"]
        numeros = (svc.normalize_phone_co(n) for n in crudo.split(","))
        return list(dict.fromkeys(n for n in numeros if n))

    @api.model
    def _valores_pedido(self, order, rule_code, payment_state_label=None, extra=None):
        partner = order.partner_id
        extra = {k: v for k, v in (extra or {}).items() if v}
        telefono = re.sub(r"\D", "", extra.get("telefono") or partner.mobile or partner.phone or "")
        if len(telefono) == 12 and telefono.startswith("57"):
            telefono = telefono[2:]
        estado = payment_state_label or {"captured": "Pagado", "pending": "Pendiente"}.get(
            order.medusa_payment_status, "Cotizacion")
        # Sin notas ni la línea negativa del descuento por puntos.
        lineas = order.order_line.filtered(lambda l: not l.display_type and l.price_unit >= 0)
        return {
            "pedido": order.name,
            "nombre": " ".join((partner.name or "").split())[:MAX_NOMBRE_ALERTA].strip(),
            "telefono": telefono,
            "total": "{:,.0f}".format(order.amount_total).replace(",", "."),
            "ciudad": extra.get("ciudad") or order.partner_shipping_id.city or partner.city,
            "canal": CANALES.get(rule_code, ""),
            "items_count": "%g" % sum(lineas.mapped("product_uom_qty")),
            "estado_pago": estado,
        }

    @api.model
    def _suplein_notify_internal_new_order(self, order, rule_code, payment_state_label=None, extra=None):
        """Avisa al equipo, una sola vez por pedido, que entró `order`. `extra` puede traer
        `telefono` y `ciudad` tal como llegaron en el pedido. Devuelve True si algún SMS salió (o se
        simuló). Privado (no RPC) y nunca lanza: la recepción del pedido no depende del SMS."""
        if rule_code not in ALERTAS_PEDIDO:
            return False
        try:
            with self.env.cr.savepoint():
                # sudo acotado: quien recibe el pedido es un usuario técnico sin acceso a reglas,
                # parámetros ni historial; destino y texto salen solo de la regla y del pedido.
                order = order.sudo()
                order.ensure_one()
                if order.suplein_sms_internal_alert_sent:
                    return False
                rule = self._get_rule(rule_code)
                if not rule or not rule.active_sending:
                    return False
                telefonos = rule._telefonos_internos()
                if not telefonos:
                    _logger.warning("suplein_sms: %s sin un celular interno válido; no se envía.", rule_code)
                    return False
                texto = rule._render(self._valores_pedido(order, rule_code, payment_state_label, extra))
                if not texto:
                    return False
                svc = self.env["suplein.labsmobile.service"].sudo()
                Log = self.env["suplein.sms.log"].sudo()
                enviado = False
                for msisdn in telefonos:
                    res = svc._send_sms(msisdn, texto)
                    Log.create(dict(Log._vals_resultado(res), phone=msisdn, body=texto,
                                    origin="internal_order_alert", user_id=self.env.uid))
                    enviado = enviado or res["ok"]
                if enviado:
                    order.suplein_sms_internal_alert_sent = True
                return enviado
        except Exception as exc:  # noqa: BLE001 - jamás bloquear ni revertir un pedido
            _logger.warning("suplein_sms: alerta interna %s no enviada (%s).", rule_code, type(exc).__name__)
        return False
