# -*- coding: utf-8 -*-
"""Alertas internas por pedido nuevo (WhatsApp y tienda web). LabsMobile siempre está mockeado.

Viven aquí porque `suplein_sms` es el único módulo que ve los dos canales sin crear ciclos."""
import json
import os
import time
from unittest.mock import MagicMock, patch

from odoo import Command
from odoo.exceptions import ValidationError
from odoo.tests import HttpCase, tagged

from odoo.addons.suplein_medusa_bridge import bridge_security as bs

POST = "odoo.addons.suplein_reventa.models.labsmobile_service.requests.post"
SEND = "odoo.addons.suplein_reventa.models.labsmobile_service.SupleinLabsmobileService._send_sms"
PARAM_PHONE = "suplein_sms.stock_alert_phone"
TOKEN = "wa-alert-token-" + "x" * 30
SECRET = "alert-secret-" + "w" * 40
WPP_BODY = "SUPLEIN WPP: Nuevo pedido {pedido} de {nombre} ({telefono}) por ${total} COP. Ciudad: {ciudad}."
WEB_BODY = "SUPLEIN WEB: Nuevo pedido {pedido} de {nombre} ({telefono}) por ${total} COP. Estado: {estado_pago}."


@tagged("post_install", "-at_install")
class TestInternalOrderAlerts(HttpCase):

    def setUp(self):
        super().setUp()
        entorno = {k: v for k, v in os.environ.items() if not k.startswith("LABSMOBILE_")}
        entorno.update({"SUPLEIN_WHATSAPP_WEBHOOK_TOKEN": TOKEN, bs.ENV_WEBHOOK_SECRET: SECRET})
        patcher = patch.dict(os.environ, entorno, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        icp = self.env["ir.config_parameter"]
        for key, value in (("username", "usuario@test"), ("api_token", "token-test"),
                           ("dry_run", "0"), ("daily_limit", "300")):
            icp.set_param("suplein_reventa.labsmobile_" + key, value)
        icp.set_param(PARAM_PHONE, "")
        resp = MagicMock(status_code=200, content=b"x")
        resp.json.return_value = {"code": "0"}
        post = patch(POST, return_value=resp)
        self.post = post.start()
        self.addCleanup(post.stop)
        self.env["suplein.labsmobile.cupo"].sudo().search([]).unlink()
        # El usuario puede haber editado las reglas en esta base: se parte de fábrica (se revierte).
        self.wpp = self.env.ref("suplein_sms.auto_rule_internal_order_whatsapp")
        self.web = self.env.ref("suplein_sms.auto_rule_internal_order_medusa")
        self.wpp.write({"body": WPP_BODY, "active_sending": True, "internal_phones": "3001112233"})
        self.web.write({"body": WEB_BODY, "active_sending": True, "internal_phones": "3001112233"})
        self.env.ref("suplein_sms.auto_rule_sale_confirmed").write({"active_sending": False})
        self.producto = self.env["product.product"].create({
            "name": "Creatina alerta", "default_code": "TEST-ALERTA-CRE", "type": "consu",
            "is_storable": True, "list_price": 65000, "taxes_id": [Command.clear()]})
        wh = self.env["stock.warehouse"].search([("code", "=", "BQ"), ("company_id", "=", self.env.company.id)])
        self.env["stock.quant"]._update_available_quantity(self.producto, wh.lot_stock_id, 50)
        self.ultimo_log = self.env["suplein.sms.log"].search([], order="id desc", limit=1).id

    # ------------------------------------------------------------------
    def _logs(self):
        return self.env["suplein.sms.log"].search(
            [("id", ">", self.ultimo_log), ("origin", "=", "internal_order_alert")], order="id")

    def _whatsapp(self, external_id="wa-alerta-1", **extra):
        if not self.env.ref("suplein_whatsapp_orders.user_whatsapp_orders", raise_if_not_found=False):
            self.skipTest("suplein_whatsapp_orders no está instalado")
        data = {"external_id": external_id, "customer_name": "Carlos Alerta", "phone": "573990007771",
                "city": "Soledad", "items": [{"sku": "TEST-ALERTA-CRE", "qty": 2}]}
        data.update(extra)
        return self.url_open("/suplein/whatsapp/v1/quotation", data=json.dumps(data).encode(),
                             headers={"Content-Type": "application/json", "X-Suplein-Token": TOKEN})

    def _medusa(self, event_id, medusa_id="order_TEST_ALERTA", **extra):
        pedido = {"id": medusa_id, "display_id": 2001, "currency_code": "cop",
                  "customer": {"id": "cus_TEST_ALERTA", "email": "alerta.test@example.com",
                               "first_name": "Laura", "last_name": "Web", "phone": "3990007772"},
                  "items": [{"sku": "TEST-ALERTA-CRE", "quantity": 2, "unit_price": 65000}],
                  "shipping_total": 0, "total": 130000}
        pedido.update(extra)
        body = json.dumps({"event_id": event_id, "event_type": "order.created", "order": pedido}).encode()
        ts = int(time.time())
        return self.url_open("/suplein/medusa/v1/orders/create", data=body, headers={
            "Content-Type": "application/json", bs.HEADER_TIMESTAMP: str(ts),
            bs.HEADER_SIGNATURE: bs.compute_signature(SECRET, ts, body)})

    def _orden_web(self, medusa_id="order_TEST_ALERTA"):
        return self.env["sale.order"].search([("medusa_order_id", "=", medusa_id)])

    # ------------------------------------------------------------------
    def test_whatsapp_alerta_una_sola_vez(self):
        res = self._whatsapp()
        self.assertEqual(res.status_code, 200, res.text)
        order = self.env["sale.order"].browse(res.json()["quotation_id"])
        log = self._logs()
        self.assertEqual((len(log), log.phone, log.state), (1, "573001112233", "sent"))
        self.assertFalse(log.partner_id)
        self.assertEqual(log.body, "SUPLEIN WPP: Nuevo pedido %s de Carlos Alerta (3990007771) por $130.000 "
                                   "COP. Ciudad: Soledad." % order.name)
        self.assertTrue(order.suplein_sms_internal_alert_sent)
        self.assertEqual(self._whatsapp().json()["quotation_id"], order.id)
        self.assertEqual((len(self._logs()), self.post.call_count), (1, 1))

    def test_medusa_pendiente_y_luego_pagado_no_duplica(self):
        res = self._medusa("alerta-evt-1", payment_status="pending")
        self.assertEqual(res.status_code, 200, res.text)
        order = self._orden_web()
        self.assertEqual(self._logs().mapped("body"),
                         ["SUPLEIN WEB: Nuevo pedido %s de Laura Web (3990007772) por $130.000 COP. "
                          "Estado: Pendiente." % order.name])
        for event_id in ("alerta-evt-1", "alerta-evt-2"):
            self.assertEqual(self._medusa(event_id, payment_status="captured").status_code, 200)
        order.invalidate_recordset()
        self.assertEqual(order.state, "sale")
        self.assertEqual((len(self._logs()), self.post.call_count), (1, 1))

    def test_medusa_pagado(self):
        self.assertEqual(self._medusa("alerta-evt-pag").status_code, 200)
        self.assertIn("Estado: Pagado.", self._logs().body)

    def test_pedido_manual_no_alerta(self):
        order = self.env["sale.order"].create({
            "partner_id": self.env["res.partner"].create({"name": "Manual", "mobile": "3990007773"}).id,
            "order_line": [Command.create({"product_id": self.producto.id, "product_uom_qty": 1})]})
        order.action_confirm()
        self.assertFalse(self._logs())
        self.assertFalse(order.suplein_sms_internal_alert_sent)

    def test_regla_apagada_o_sin_telefono_no_rompe(self):
        self.wpp.active_sending = False
        self.web.internal_phones = False
        res = self._whatsapp()
        self.assertEqual(res.status_code, 200, res.text)
        with self.assertLogs("odoo.addons.suplein_sms.models.suplein_sms_auto_rule", "WARNING"):
            res = self._medusa("alerta-evt-sintel")
        self.assertEqual(res.status_code, 200, res.text)
        self.assertFalse(self._logs())
        self.assertFalse(self._orden_web().suplein_sms_internal_alert_sent)
        self.post.assert_not_called()

    def test_varios_numeros_y_respaldo(self):
        self.wpp.internal_phones = "300 111 2233, 3114445566"
        self.assertEqual(self._whatsapp("wa-alerta-varios").status_code, 200)
        self.assertEqual(self._logs().mapped("phone"), ["573001112233", "573114445566"])
        self.ultimo_log = self._logs()[-1].id
        self.wpp.internal_phones = False
        self.env["ir.config_parameter"].set_param(PARAM_PHONE, "3127778899")
        self.assertEqual(self._whatsapp("wa-alerta-respaldo").status_code, 200)
        self.assertEqual(self._logs().mapped("phone"), ["573127778899"])

    def test_error_en_el_envio_no_impide_los_pedidos(self):
        with patch(SEND, side_effect=RuntimeError("boom")):
            wa = self._whatsapp("wa-alerta-error")
            web = self._medusa("alerta-evt-error")
        self.assertEqual((wa.status_code, web.status_code), (200, 200), wa.text + web.text)
        self.assertTrue(self.env["sale.order"].browse(wa.json()["quotation_id"]).exists())
        self.assertEqual(self._orden_web().state, "sale")
        self.assertFalse(self._orden_web().suplein_sms_internal_alert_sent)

    def test_numero_interno_invalido_y_vista_previa(self):
        with self.assertRaises(ValidationError):
            self.wpp.internal_phones = "3001112233, 12345"
        self.assertIn("{estado_pago}", self.web.available_variables)
        self.assertIn("Estado: Pagado", self.web.preview_text)
