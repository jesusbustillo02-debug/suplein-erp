# -*- coding: utf-8 -*-
"""SEC-04: el registro libre (b2c) no puede volver a abrirse."""
from odoo.addons.auth_signup.models.res_partner import SignupError
from odoo.tests import HttpCase, tagged
from odoo.tools import mute_logger

KEY = "auth_signup.invitation_scope"


@tagged("post_install", "-at_install")
class TestRegistroSoloPorInvitacion(HttpCase):

    def test_sec04_parametro_forzado_a_b2b(self):
        icp = self.env["ir.config_parameter"].sudo()
        self.assertEqual(icp.get_param(KEY), "b2b")
        with mute_logger("odoo.addons.suplein_seguridad.models.ir_config_parameter"):
            icp.set_param(KEY, "b2c")                                     # Ajustes / código
            self.assertEqual(icp.get_param(KEY), "b2b")
            icp.search([("key", "=", KEY)]).unlink()
            icp.create({"key": KEY, "value": "b2c"})                       # importación
            self.assertEqual(icp.get_param(KEY), "b2b")
            otro = icp.create({"key": "suplein_seguridad.test", "value": "x"})
            (otro | icp.search([("key", "=", KEY)])).write({"value": "b2c"})
        self.assertEqual((otro.value, icp.get_param(KEY)), ("b2c", "b2b"), "Solo se fuerza esa clave")
        settings = self.env["res.config.settings"].create({})
        self.assertFalse(settings.auth_signup_uninvited == "b2c")

    def test_sec04_alcance_efectivo_aunque_se_altere_por_sql(self):
        self.env.cr.execute("UPDATE ir_config_parameter SET value = %s WHERE key = %s", ("b2c", KEY))
        self.env["ir.config_parameter"].invalidate_model()
        self.assertEqual(self.env["res.users"]._get_signup_invitation_scope(), "b2b")
        with self.assertRaises(SignupError):
            self.env["res.users"].sudo()._signup_create_user({"login": "sec04.test@example.com",
                                                              "name": "Intruso", "password": "x" * 16})

    def test_sec04_formulario_publico_cerrado(self):
        res = self.url_open("/web/signup", allow_redirects=False)
        self.assertEqual(res.status_code, 404)
        self.assertNotIn('name="confirm_password"', res.text)
