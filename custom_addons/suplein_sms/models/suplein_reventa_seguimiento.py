# -*- coding: utf-8 -*-
"""Los avisos automáticos de reventa usan el texto de la plantilla activa de `suplein_sms`.
Si no existe, está archivada o no se puede usar, se conserva el texto por defecto de reventa."""
import logging

from odoo import fields, models

from odoo.addons.suplein_reventa.models.labsmobile_service import MAX_LEN

from . import sms_text
from .reventa_defaults import REVENTA_DEFAULTS

_logger = logging.getLogger(__name__)


class SupleinReventaSeguimiento(models.Model):
    _inherit = "suplein.reventa.seguimiento"

    def _enviar_aviso_sms(self, hito, force_test=False, manual=False):
        """Respeta el interruptor y el opt-out de la regla `reventa_<hito>`; las pruebas
        (force_test) no se bloquean. Sin regla se conserva el comportamiento de reventa."""
        rule = self.env["suplein.sms.auto.rule"]._get_rule("reventa_" + hito)
        motivo = None
        if rule and not force_test:
            if not rule.active_sending:
                motivo = "desactivado"
            elif rule.respect_opt_out and self.partner_id._suplein_sms_bloqueado():
                motivo = "opt_out"
        if motivo:
            if manual:
                self.message_post(body="SMS de aviso %s no enviado (%s)." % (hito, motivo))
            return {"ok": False, "dry_run": False, "code": None, "error": motivo}
        return super()._enviar_aviso_sms(hito, force_test=force_test, manual=manual)

    def _sms_mensaje(self, hito):
        self.ensure_one()
        return self._sms_mensaje_plantilla(hito) or super()._sms_mensaje(hito)

    def _sms_mensaje_plantilla(self, hito):
        """Texto renderizado con la plantilla del hito, o False para usar el de reventa."""
        if hito not in REVENTA_DEFAULTS:
            return False
        # Fuente principal: «Mensajes automáticos». La plantilla antigua es solo respaldo.
        rule = self.env["suplein.sms.auto.rule"]._get_rule("reventa_" + hito)
        if rule:
            plantilla = rule
        else:
            Template = self.env["suplein.sms.template"]
            if not Template.has_access("read"):
                return False
            plantilla = Template.search([("reventa_stage", "=", hito)], limit=1)   # solo activas
        if not plantilla:
            return False
        if sms_text.placeholders_desconocidos(plantilla.body, sms_text.PLACEHOLDERS_REVENTA):
            _logger.warning("suplein_sms: la plantilla de reventa %s tiene variables inválidas; "
                            "se usa el texto por defecto.", hito)
            return False
        svc = self.env["suplein.labsmobile.service"]
        dias = max(0, (self.fecha_fin_estimada - fields.Date.context_today(self)).days
                   if self.fecha_fin_estimada else 0)
        valores = {
            "primer_nombre": svc.sanitize_gsm((self.partner_id.name or "").split(" ")[0], 20).title(),
            "servicios": self.product_id.suplein_servings_effective,
            "dias": "1 dia" if dias == 1 else "%s dias" % dias,
        }
        producto = svc.sanitize_gsm(
            self.product_id.with_context(display_default_code=False).display_name, 155)

        def armar(prod):
            return sms_text.limpiar_puntuacion(
                sms_text.render(plantilla.body, self.partner_id, dict(valores, producto=prod)))

        # Si no cabe en un SMS se acorta el nombre del producto, nunca el resto del mensaje.
        espacio = max(10, MAX_LEN - len(svc.sanitize_gsm(armar(""), 1000)))
        if len(producto) > espacio:
            producto = svc.sanitize_gsm(producto, espacio)
        return svc.sanitize_gsm(armar(producto)) or False
