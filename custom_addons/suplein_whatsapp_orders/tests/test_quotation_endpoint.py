# -*- coding: utf-8 -*-
import json
import os
from unittest.mock import patch

from odoo.tests import HttpCase, tagged

TOKEN = "wa-test-token-" + "x" * 30
URL = "/suplein/whatsapp/v1/quotation"


@tagged("post_install", "-at_install")
class TestWhatsappQuotation(HttpCase):

    def setUp(self):
        super().setUp()
        p = patch.dict(os.environ, {"SUPLEIN_WHATSAPP_WEBHOOK_TOKEN": TOKEN})
        p.start()
        self.addCleanup(p.stop)
        self.producto = self.env["product.product"].create({
            "name": "Creatina test WA", "default_code": "WA-TEST-CRE-1",
            "type": "consu", "is_storable": True, "list_price": 50000,
        })

    def _payload(self, **extra):
        data = {
            "external_id": "wa-msg-test-1", "source": "WhatsApp - BuilderBot",
            "customer_name": "Carlos Pérez", "phone": "573001234567", "city": "Barranquilla",
            "address": "Calle 84 # 45-20", "payment_method": "Transferencia",
            "notes": "Entregar en la tarde",
            "items": [{"sku": "wa-test-cre-1", "qty": 2}],
        }
        data.update(extra)
        return data

    def _post(self, payload, token=TOKEN):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["X-Suplein-Token"] = token
        return self.url_open(URL, data=json.dumps(payload).encode(), headers=headers)

    def test_token_invalido_o_ausente_401(self):
        self.assertEqual(self._post(self._payload(), token=None).status_code, 401)
        self.assertEqual(self._post(self._payload(), token="otro").status_code, 401)
        with patch.dict(os.environ, {"SUPLEIN_WHATSAPP_WEBHOOK_TOKEN": ""}):
            self.assertEqual(self._post(self._payload(), token="").status_code, 401)
        self.assertFalse(self.env["sale.order"].search([("client_order_ref", "=", "wa-msg-test-1")]))

    def test_cliente_nuevo_y_cotizacion_con_source(self):
        res = self._post(self._payload())
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["missing_skus"], [])
        order = self.env["sale.order"].browse(body["quotation_id"])
        self.assertEqual(order.state, "draft")
        self.assertEqual(order.source_id.name, "WhatsApp - BuilderBot")
        self.assertEqual(order.origin, "WhatsApp - BuilderBot")
        self.assertEqual(order.client_order_ref, "wa-msg-test-1")
        self.assertEqual(order.order_line.product_id, self.producto)
        self.assertEqual(order.order_line.product_uom_qty, 2)
        self.assertIn("Transferencia", order.note)
        partner = order.partner_id
        self.assertEqual((partner.name, partner.phone, partner.city, partner.country_id.code),
                         ("Carlos Pérez", "3001234567", "Barranquilla", "CO"))
        self.assertEqual(partner.street, "Calle 84 # 45-20")
        self.assertEqual(body["amount_total"], order.amount_total)

    def test_reutiliza_cliente_por_telefono_sin_sobrescribir(self):
        existente = self.env["res.partner"].create({
            "name": "Cliente Antiguo", "mobile": "300 123 4567", "street": "Dirección vieja"})
        body = self._post(self._payload()).json()
        self.assertEqual(body["partner_id"], existente.id)
        existente.invalidate_recordset()
        self.assertEqual(existente.street, "Dirección vieja")
        self.assertEqual(existente.city, "Barranquilla")
        self.assertEqual(existente.name, "Cliente Antiguo")

    def test_idempotencia_external_id(self):
        first = self._post(self._payload()).json()
        second = self._post(self._payload()).json()
        self.assertEqual(first["quotation_id"], second["quotation_id"])
        self.assertEqual(self.env["sale.order"].search_count(
            [("client_order_ref", "=", "wa-msg-test-1")]), 1)

    def test_sku_inexistente_queda_como_nota(self):
        payload = self._payload(items=[{"sku": "WA-TEST-CRE-1", "qty": 1}, {"sku": "NO-EXISTE", "qty": 3}])
        res = self._post(payload)
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(body["missing_skus"], ["NO-EXISTE"])
        order = self.env["sale.order"].browse(body["quotation_id"])
        notas = order.order_line.filtered(lambda l: l.display_type == "line_note")
        self.assertEqual(notas.name, "[SKU no encontrado en Odoo: NO-EXISTE x 3]")
        self.assertEqual(len(order.order_line.filtered(lambda l: not l.display_type)), 1)

    def test_payload_invalido_400(self):
        self.assertEqual(self._post(self._payload(items=[])).status_code, 400)
        self.assertEqual(self._post(self._payload(phone="")).status_code, 400)
