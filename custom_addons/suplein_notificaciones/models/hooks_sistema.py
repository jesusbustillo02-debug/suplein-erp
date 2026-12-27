# -*- coding: utf-8 -*-
"""Hooks de Salud del Sistema y Sincronización (F): errores reiterados/definitivos en outbox."""
from odoo import models

from odoo.addons.suplein_woo_bridge.models.suplein_woo_outbox import (
    MAX_ATTEMPTS as WOO_MAX_ATTEMPTS,
)

REPEATED_FAILURE_THRESHOLD = 3


class SupleinMedusaOutbox(models.Model):
    _inherit = "suplein.medusa.outbox"

    def _registrar_fallo(self, intentos, mensaje, status):
        res = super()._registrar_fallo(intentos, mensaje, status)
        if self.state == "descartado" or (
            self.state == "error" and self.attempts >= REPEATED_FAILURE_THRESHOLD
        ):
            is_final = self.state == "descartado"
            severity = "final" if is_final else "repeated"
            estado_txt = (
                "Error definitivo (descartado)"
                if is_final
                else "Falla reiterada (%s intentos)" % self.attempts
            )
            self.env["suplein.notificacion.service"]._notify(
                "outbox_error",
                "Outbox Medusa — %s" % estado_txt,
                [
                    ("Puente", "Medusa v2"),
                    ("Tipo de evento", self.event_type or "-"),
                    ("Clave", self.dedupe_key or "-"),
                    ("Intentos", str(self.attempts)),
                    ("Último error", self.last_error or "Error de envío"),
                ],
                record=self,
                dedupe_key="outbox_error:medusa:%s:%s" % (self.id, severity),
            )
        return res


class SupleinWooOutbox(models.Model):
    _inherit = "suplein.woo.outbox"

    def _registrar_fallo(self, mensaje, log, config):
        res = super()._registrar_fallo(mensaje, log, config)
        if self.attempts >= REPEATED_FAILURE_THRESHOLD:
            is_final = self.attempts >= WOO_MAX_ATTEMPTS
            severity = "final" if is_final else "repeated"
            estado_txt = (
                "Error definitivo (%s/%s intentos)" % (self.attempts, WOO_MAX_ATTEMPTS)
                if is_final
                else "Falla reiterada (%s intentos)" % self.attempts
            )
            self.env["suplein.notificacion.service"]._notify(
                "outbox_error",
                "Outbox WooCommerce — %s" % estado_txt,
                [
                    ("Puente", "WooCommerce"),
                    ("Producto", self.product_tmpl_id.display_name or "-"),
                    ("Motivo", self.motivo or "-"),
                    ("Intentos", str(self.attempts)),
                    ("Último error", self.last_error or "Error de sincronización"),
                ],
                record=self,
                dedupe_key="outbox_error:woo:%s:%s" % (self.id, severity),
            )
        return res
