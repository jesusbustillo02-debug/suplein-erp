# -*- coding: utf-8 -*-
from odoo import api, models

from .ir_config_parameter import SIGNUP_SCOPE_SEGURO


class ResUsers(models.Model):
    _inherit = "res.users"

    @api.model
    def _get_signup_invitation_scope(self):
        """Defensa en profundidad (SEC-04): aunque el parámetro se alterara por SQL, `/web/signup`
        sin invitación responde 404 y `_signup_create_user` rechaza altas no invitadas."""
        return SIGNUP_SCOPE_SEGURO
