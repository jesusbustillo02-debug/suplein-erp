# -*- coding: utf-8 -*-
"""SEC-01: nadie puede mandar SMS arbitrarios por RPC; solo vendedores o el cron, con tope diario.
La llamada a LabsMobile siempre está mockeada (sin red)."""
import json
import os
from unittest.mock import MagicMock, patch

from odoo.exceptions import AccessError
from odoo.service.model import get_public_method
from odoo.tests import HttpCase, new_test_user, tagged

POST = "odoo.addons.suplein_reventa.models.labsmobile_service.requests.post"


def _resp():
    resp = MagicMock(status_code=200, content=b"x")
    resp.json.return_value = {"code": "0", "message": "ok"}
    return resp


@tagged("post_install", "-at_install")
class TestSec01Sms(HttpCase):

    def setUp(self):
        super().setUp()
        env_limpio = {k: v for k, v in os.environ.items() if not k.startswith("LABSMOBILE_")}
        patcher = patch.dict(os.environ, env_limpio, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        icp = self.env["ir.config_parameter"]
        icp.set_param("suplein_reventa.labsmobile_username", "usuario@test")
        icp.set_param("suplein_reventa.labsmobile_api_token", "token-test")
        icp.set_param("suplein_reventa.labsmobile_dry_run", "0")
        self.Svc = self.env["suplein.labsmobile.service"]

    def test_sec01_metodos_no_invocables_por_rpc(self):
        self.assertFalse(hasattr(self.Svc, "send_sms"))
        for metodo in ("_send_sms", "normalize_phone_co", "sanitize_gsm", "_get_config"):
            with self.subTest(metodo=metodo), self.assertRaises(AccessError):
                get_public_method(self.Svc, metodo)

    def test_sec01_portal_no_envia_por_call_kw(self):
        new_test_user(self.env, login="portal_sec01", password="portal_sec01_pw", groups="base.group_portal")
        self.authenticate("portal_sec01", "portal_sec01_pw")
        with patch(POST, return_value=_resp()) as post:
            for metodo in ("send_sms", "_send_sms"):
                res = self.url_open("/web/dataset/call_kw", data=json.dumps({
                    "jsonrpc": "2.0", "method": "call", "id": 1, "params": {
                        "model": "suplein.labsmobile.service", "method": metodo,
                        "args": ["573001234567", "phishing"], "kwargs": {}}}),
                    headers={"Content-Type": "application/json"})
                self.assertIn("error", res.json(), metodo)
        post.assert_not_called()

    def test_sec01_solo_vendedores_o_cron(self):
        interno = new_test_user(self.env, login="interno_sec01", groups="base.group_user")
        portal = new_test_user(self.env, login="portal2_sec01", groups="base.group_portal")
        vendedor = new_test_user(self.env, login="vendedor_sec01", groups="sales_team.group_sale_salesman")
        with patch(POST, return_value=_resp()) as post:
            for usuario in (interno, portal):
                with self.subTest(usuario=usuario.login), self.assertRaises(AccessError):
                    self.Svc.with_user(usuario)._send_sms("573001234567", "x")
            post.assert_not_called()
            self.assertTrue(self.Svc.with_user(vendedor)._send_sms("573001234567", "Hola")["ok"])
            self.assertTrue(self.Svc._send_sms("573001234567", "Hola cron")["ok"])   # superusuario
        self.assertEqual(post.call_count, 2)

    def test_sec01_tope_diario(self):
        self.env["ir.config_parameter"].set_param("suplein_reventa.labsmobile_daily_limit", "2")
        Cupo = self.env["suplein.labsmobile.cupo"]
        # Parte de un cupo vacío aunque hoy ya se hayan enviado SMS reales (se revierte al final).
        Cupo.sudo().search([]).unlink()
        with patch(POST, return_value=_resp()) as post:
            resultados = [self.Svc._send_sms("573001234567", "n%s" % i) for i in range(3)]
            self.assertEqual([r["ok"] for r in resultados], [True, True, False])
            self.assertEqual(resultados[2]["error"], "tope_diario")
            self.assertEqual(post.call_count, 2)
            # La simulación (test=1) no consume cupo ni se bloquea por él.
            self.assertTrue(self.Svc._send_sms("573001234567", "prueba", force_test=True)["ok"])
            self.assertEqual(post.call_count, 3)
        self.assertEqual(Cupo.search([], limit=1).enviados, 3)
        # Valores inválidos o desmesurados caen a límites seguros.
        icp = self.env["ir.config_parameter"]
        icp.set_param("suplein_reventa.labsmobile_daily_limit", "abc")
        self.assertEqual(self.Svc._get_config()["daily_limit"], 300)
        icp.set_param("suplein_reventa.labsmobile_daily_limit", "999999")
        self.assertEqual(self.Svc._get_config()["daily_limit"], 5000)
