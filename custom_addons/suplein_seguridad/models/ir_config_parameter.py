# -*- coding: utf-8 -*-
"""SEC-04: el registro de usuarios queda siempre «por invitación» (`b2b`).

SUPLEIN no tiene tienda en Odoo (la tienda es Medusa) y el portal solo se usa por invitación. Con
`b2c`, cualquiera en Internet podía crear una cuenta portal en `/web/signup` y obtener una sesión
RPC. Este guard fuerza el valor `b2b` aunque alguien lo cambie desde Ajustes, una importación o
código, y deja un aviso en el log (sin datos del usuario).
"""
import logging

from odoo import api, models

_logger = logging.getLogger(__name__)

SIGNUP_SCOPE_KEY = "auth_signup.invitation_scope"
SIGNUP_SCOPE_SEGURO = "b2b"


def _avisar():
    _logger.warning("suplein_seguridad: se intentó abrir el registro libre (%s); se mantiene «%s».",
                    SIGNUP_SCOPE_KEY, SIGNUP_SCOPE_SEGURO)


class IrConfigParameter(models.Model):
    _inherit = "ir.config_parameter"

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("key") == SIGNUP_SCOPE_KEY and vals.get("value") != SIGNUP_SCOPE_SEGURO:
                _avisar()
                vals["value"] = SIGNUP_SCOPE_SEGURO
        return super().create(vals_list)

    def write(self, vals):
        if "value" in vals and vals["value"] != SIGNUP_SCOPE_SEGURO:
            alcance = self.filtered(lambda p: (vals.get("key") or p.key) == SIGNUP_SCOPE_KEY)
            if alcance:
                _avisar()
                super(IrConfigParameter, alcance).write(dict(vals, value=SIGNUP_SCOPE_SEGURO))
                resto = self - alcance
                return super(IrConfigParameter, resto).write(vals) if resto else True
        return super().write(vals)
