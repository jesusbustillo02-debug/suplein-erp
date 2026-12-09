# -*- coding: utf-8 -*-
"""La llamada a LabsMobile siempre está mockeada: los tests no envían nada."""
import json
import os
from datetime import timedelta
from unittest.mock import MagicMock, patch

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.service.model import get_public_method
from odoo.tests import HttpCase, new_test_user, tagged

from ..models import sms_text

POST = "odoo.addons.suplein_reventa.models.labsmobile_service.requests.post"


@tagged("post_install", "-at_install")
class TestSupleinSms(HttpCase):

    def setUp(self):
        super().setUp()
        env_limpio = {k: v for k, v in os.environ.items() if not k.startswith("LABSMOBILE_")}
        patcher = patch.dict(os.environ, env_limpio, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.icp = self.env["ir.config_parameter"]
        self._param("username", "usuario@test")
        self._param("api_token", "token-test")
        self._param("dry_run", "1")
        self._param("daily_limit", "300")
        resp = MagicMock(status_code=200, content=b"x")
        resp.json.return_value = {"code": "0"}
        post = patch(POST, return_value=resp)
        self.post = post.start()
        self.addCleanup(post.stop)
        # Aísla de datos reales de la base local (todo se revierte al terminar).
        self.env["suplein.sms.campaign"].search([("state", "in", ("scheduled", "sending"))]).action_cancel()
        self.env["suplein.labsmobile.cupo"].sudo().search([]).unlink()
        Partner = self.env["res.partner"]
        self.ana = Partner.create({"name": "Ana María Prueba", "mobile": "300 111 2233"})
        self.beto = Partner.create({"name": "Beto Prueba", "phone": "+57 3004445566"})
        self.sin_tel = Partner.create({"name": "Sin Telefono"})
        self.baja = Partner.create({"name": "Baja", "mobile": "3007778899", "suplein_sms_opt_out": True})
        self.vendedor = new_test_user(self.env, login="sms_vendedor", groups="sales_team.group_sale_salesman")
        self.gerente = new_test_user(self.env, login="sms_gerente", groups="sales_team.group_sale_manager")

    def _param(self, key, value):
        self.icp.set_param("suplein_reventa.labsmobile_" + key, value)

    def _campaign(self, partners, **vals):
        return self.env["suplein.sms.campaign"].with_user(self.gerente).create(dict(
            {"name": "Promo", "body": "Hola {primer_nombre}", "partner_ids": [(6, 0, partners.ids)]}, **vals))

    def _wizard(self, partner, body="Hola {primer_nombre}", user=None):
        return self.env["suplein.sms.send.wizard"].with_user(user or self.vendedor).create(
            {"partner_id": partner.id, "body": body})

    # -- plantillas ----------------------------------------------------
    def test_render_seguro(self):
        texto = sms_text.render("{primer_nombre}|{nombre}|{puntos}|{premium}|${7*7}", self.ana)
        self.assertEqual(texto, "Ana|Ana María Prueba|0||${7*7}")
        self.assertEqual(sms_text.render("a{nombre}b{premium}"), "ab")
        self.ana.name = "{puntos} x"
        self.assertEqual(sms_text.render("{nombre}", self.ana), "{puntos} x")
        self.ana.suplein_es_premium = True
        self.assertEqual(sms_text.render("{premium}", self.ana), "Suplein Premium")

    def test_segmentos_y_validacion(self):
        self.assertEqual(sms_text.segmentos("a" * 160), (160, 1))
        self.assertEqual(sms_text.segmentos("a" * 161), (161, 2))
        self.assertEqual(sms_text.segmentos("á" * 70), (70, 1))
        self.assertEqual(sms_text.segmentos("á" * 71), (71, 2))
        Template = self.env["suplein.sms.template"].with_user(self.gerente)
        plantilla = Template.create({"name": "T", "code": "T-TEST", "body": "Hola {nombre}"})
        self.assertEqual((plantilla.char_count, plantilla.segment_count), (13, 1))
        with self.assertRaises(ValidationError):
            plantilla.body = "Hola {apellido}"

    # -- envío individual ----------------------------------------------
    def test_wizard_envia_y_registra(self):
        wizard = self._wizard(self.ana)
        self.assertEqual(wizard.preview, "Hola Ana")
        wizard.action_send()
        log = self.env["suplein.sms.log"].search([("partner_id", "=", self.ana.id)])
        self.assertRecordValues(log, [{"state": "dry_run", "origin": "manual", "phone": "573001112233",
                                       "body": "Hola Ana", "user_id": self.vendedor.id, "error": False}])
        self.assertEqual(self.post.call_args.kwargs["json"]["test"], 1)
        self.assertTrue(any("Hola Ana" in (m.body or "") for m in self.ana.message_ids))

    def test_wizard_fallo_saneado(self):
        self.post.return_value.json.return_value = {"code": "35", "message": "detalle token-test"}
        self._wizard(self.ana).action_send()
        log = self.env["suplein.sms.log"].search([("partner_id", "=", self.ana.id)])
        self.assertEqual((log.state, log.error), ("failed", "LabsMobile rechazó el mensaje"))

    def test_wizard_respeta_opt_out_y_telefono(self):
        gemelo = self.env["res.partner"].create({"name": "Gemelo", "mobile": "3007778899"})
        for partner in (self.baja, gemelo, self.sin_tel):
            with self.subTest(partner=partner.name), self.assertRaises(UserError):
                self._wizard(partner).action_send()
        self.post.assert_not_called()

    # -- campañas ------------------------------------------------------
    def test_audiencia(self):
        repetido = self.env["res.partner"].create({"name": "Repetido", "mobile": "3001112233"})
        campaign = self._campaign(self.ana | self.beto | self.sin_tel | self.baja | repetido)
        self.assertEqual((campaign.eligible_count, campaign.excluded_count), (2, 3))
        tag = self.env["res.partner.category"].create({"name": "sms-test"})
        self.beto.category_id = tag
        campaign.write({"audience_mode": "tag", "category_ids": [(6, 0, tag.ids)]})
        self.assertEqual(campaign.eligible_count, 1)
        self.ana.suplein_es_premium = True
        campaign.write({"audience_mode": "segment", "segment": "premium"})
        elegidos = [p for p, _numero in campaign._audiencia()[0]]
        self.assertNotIn(self.beto, elegidos)
        self.assertIn("573001112233", [numero for _p, numero in campaign._audiencia()[0]])

    def test_campana_por_lotes_dry_run(self):
        campaign = self._campaign(self.ana | self.beto | self.baja)
        campaign.action_launch()
        self.assertEqual((campaign.state, campaign.pending_count), ("sending", 2))
        self.post.assert_not_called()
        Campaign = self.env["suplein.sms.campaign"]
        self.assertEqual(Campaign._cron_process_campaigns(batch_size=1), 1)
        self.assertEqual((campaign.state, campaign.pending_count, campaign.dry_run_count), ("sending", 1, 1))
        Campaign._cron_process_campaigns(batch_size=1)
        self.assertEqual((campaign.state, campaign.dry_run_count), ("done", 2))
        self.assertEqual(self.post.call_count, 2)

    def test_campana_programada_baja_posterior_y_cancelacion(self):
        campaign = self._campaign(self.ana | self.beto,
                                  scheduled_date=fields.Datetime.now() + timedelta(days=1))
        campaign.action_launch()
        Campaign = self.env["suplein.sms.campaign"]
        Campaign._cron_process_campaigns()
        self.assertEqual(campaign.state, "scheduled")
        with self.assertRaises(UserError):
            campaign.body = "otro"
        campaign.scheduled_date = fields.Datetime.now() - timedelta(minutes=1)
        self.beto.suplein_sms_opt_out = True
        Campaign._cron_process_campaigns()
        self.assertEqual((campaign.state, campaign.log_ids.partner_id), ("done", self.ana))

        otra = self._campaign(self.ana)
        otra.action_launch()
        self.ana.suplein_sms_opt_out = True      # baja entre el lanzamiento y el envío
        Campaign._cron_process_campaigns()
        self.assertFalse(otra.log_ids)
        self.ana.suplein_sms_opt_out = False
        tercera = self._campaign(self.ana)
        tercera.action_launch()
        tercera.action_cancel()
        self.assertEqual(tercera.state, "cancelled")
        self.assertFalse(tercera.log_ids)
        self.assertEqual(self.post.call_count, 1)

    def test_campana_pausa_con_tope_diario(self):
        self._param("dry_run", "0")
        self._param("daily_limit", "1")
        campaign = self._campaign(self.ana | self.beto)
        campaign.action_launch()
        Campaign = self.env["suplein.sms.campaign"]
        Campaign._cron_process_campaigns()
        Campaign._cron_process_campaigns()
        self.assertEqual((campaign.state, campaign.sent_count, campaign.pending_count), ("sending", 1, 1))
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(Campaign._cupo_hoy(), (1, 1))   # los reintentos no inflan el contador
        self.env["suplein.labsmobile.cupo"].sudo().search([]).unlink()   # día siguiente
        Campaign._cron_process_campaigns()
        self.assertEqual((campaign.state, campaign.sent_count), ("done", 2))

    # -- seguridad -----------------------------------------------------
    def test_portal_y_no_autorizados(self):
        interno = new_test_user(self.env, login="sms_interno", groups="base.group_user")
        portal = new_test_user(self.env, login="sms_portal", password="sms_portal_pw",
                               groups="base.group_portal")
        publico = self.env.ref("base.public_user")
        for user in (interno, portal, publico):
            with self.subTest(user=user.login):
                with self.assertRaises(AccessError):
                    self._wizard(self.ana, user=user)
                for model in ("suplein.sms.template", "suplein.sms.campaign", "suplein.sms.log"):
                    with self.assertRaises(AccessError):
                        self.env[model].with_user(user).search([])
                with self.assertRaises(AccessError):
                    self.ana.with_user(user).action_suplein_sms_wizard()
        campaign = self._campaign(self.ana)
        with self.assertRaises(AccessError):
            campaign.with_user(self.vendedor).action_launch()
        with self.assertRaises(AccessError):
            self.env["suplein.sms.log"].with_user(self.gerente).create({"origin": "manual"})
        for method in ("_cron_process_campaigns", "_iniciar"):
            with self.assertRaises(AccessError):
                get_public_method(self.env["suplein.sms.campaign"], method)
        self.authenticate("sms_portal", "sms_portal_pw")
        res = self.url_open("/web/dataset/call_kw", data=json.dumps({
            "jsonrpc": "2.0", "method": "call", "id": 1, "params": {
                "model": "suplein.sms.send.wizard", "method": "create",
                "args": [{"partner_id": self.ana.id, "body": "x"}], "kwargs": {}}}),
            headers={"Content-Type": "application/json"})
        self.assertIn("error", res.json())
        self.post.assert_not_called()

    def test_vendedor_solo_ve_sus_envios(self):
        self._wizard(self.ana).action_send()
        self._wizard(self.beto, user=self.gerente).action_send()
        Log = self.env["suplein.sms.log"]
        mios = Log.with_user(self.vendedor).search([])
        self.assertEqual(mios.partner_id, self.ana)
        self.assertIn(self.beto, Log.with_user(self.gerente).search([]).partner_id)

    # -- métricas ------------------------------------------------------
    def test_metricas(self):
        Dashboard = self.env["suplein.sms.dashboard"].with_user(self.gerente)
        antes = Dashboard._metricas()
        self._wizard(self.ana).action_send()
        self._param("dry_run", "0")
        self._wizard(self.ana).action_send()
        self.post.return_value.json.return_value = {"code": "35"}
        self._wizard(self.ana).action_send()
        record = Dashboard.browse(Dashboard.action_open()["res_id"])
        self.assertEqual(record.sent_count - antes["sent_count"], 1)
        self.assertEqual(record.dry_run_count - antes["dry_run_count"], 1)
        self.assertEqual(record.failed_count - antes["failed_count"], 1)
        total = record.sent_count + record.dry_run_count + record.failed_count
        self.assertAlmostEqual(record.success_rate,
                               100 * (record.sent_count + record.dry_run_count) / total, 1)
        self.assertEqual((record.today_used, record.daily_limit), (2, 300))
        with self.assertRaises(AccessError):
            self.env["suplein.sms.dashboard"].with_user(self.vendedor).action_open()
        # Las vistas cargan para el gerente.
        self.env["suplein.sms.log"].with_user(self.gerente).get_views(
            [(False, "graph"), (False, "pivot"), (False, "list"), (False, "search")])
