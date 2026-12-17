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
            "customer_name": "Carlos Pérez", "phone": "573990000111", "city": "Barranquilla",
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
                         ("Carlos Pérez", "3990000111", "Barranquilla", "CO"))
        self.assertEqual(partner.street, "Calle 84 # 45-20")
        self.assertEqual(body["amount_total"], order.amount_total)

    def test_reutiliza_cliente_por_telefono_sin_sobrescribir(self):
        existente = self.env["res.partner"].create({
            "name": "Cliente Antiguo", "mobile": "399 000 0111", "street": "Dirección vieja"})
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


    def test_items_como_string_json_y_qty_string(self):
        payload = self._payload(items=json.dumps([{"sku": "WA-TEST-CRE-1", "qty": "2.0"}]))
        res = self._post(payload)
        self.assertEqual(res.status_code, 200, res.text)
        order = self.env["sale.order"].browse(res.json()["quotation_id"])
        self.assertEqual(order.order_line.product_uom_qty, 2)

    def test_telefono_numerico_aceptado(self):
        res = self._post(self._payload(phone=573990000111, external_id=98765))
        self.assertEqual(res.status_code, 200, res.text)

    def test_rechazos_400_con_reason(self):
        casos = [
            (self._payload(items=[{"sku": "X", "qty": 0}]), "item_invalid_qty"),
            (self._payload(items=[{"sku": "X", "qty": "abc"}]), "item_invalid_qty"),
            (self._payload(items=[{"sku": "X", "qty": "-1"}]), "item_invalid_qty"),
            (self._payload(items=[{"qty": 1}]), "item_missing_sku"),
            (self._payload(items="[no es json"), "items_invalid_type"),
            (self._payload(items={"sku": "X"}), "items_invalid_type"),
            (self._payload(items=[]), "items_empty_or_too_many"),
            (self._payload(items=["X"]), "item_not_object"),
            (self._payload(phone=""), "missing_field:phone"),
            (self._payload(phone="12"), "phone_invalid_length"),
            (["lista"], "body_not_object"),
        ]
        for payload, reason in casos:
            res = self._post(payload)
            self.assertEqual(res.status_code, 400, (reason, res.text))
            self.assertEqual(res.json(), {"ok": False, "error": "invalid_payload", "reason": reason})

    def test_json_invalido_y_log_sin_datos_personales(self):
        headers = {"Content-Type": "application/json", "X-Suplein-Token": TOKEN}
        with self.assertLogs("odoo.addons.suplein_whatsapp_orders.controllers.main", "WARNING") as cm:
            res = self.url_open(URL, data=b"{no json", headers=headers)
            self._post(self._payload(items=[{"sku": "X", "qty": "abc"}]))
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["reason"], "json_decode_error")
        logs = "\n".join(cm.output)
        self.assertIn("reason=item_invalid_qty", logs)
        self.assertIn("qty_type=str", logs)
        for privado in ("Carlos", "3990000111", "Calle 84", TOKEN):
            self.assertNotIn(privado, logs)

    # --- Formato plano de BuilderBot: items="SKU1, SKU2", qty="1, 2" en la raíz ---

    def test_plano_un_sku(self):
        res = self._post(self._payload(items="wa-test-cre-1", qty="1"))
        self.assertEqual(res.status_code, 200, res.text)
        order = self.env["sale.order"].browse(res.json()["quotation_id"])
        self.assertEqual(order.order_line.product_id, self.producto)
        self.assertEqual(order.order_line.product_uom_qty, 1)

    def test_plano_varios_skus_y_cantidades(self):
        otro = self.env["product.product"].create({
            "name": "Otro WA", "default_code": "WA-TEST-OTRO", "type": "consu",
            "is_storable": True, "list_price": 10000})
        res = self._post(self._payload(items="WA-TEST-CRE-1, WA-TEST-OTRO, NO-EXISTE", qty="1, 2, 3"))
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(body["missing_skus"], ["NO-EXISTE"])
        order = self.env["sale.order"].browse(body["quotation_id"])
        reales = order.order_line.filtered(lambda l: not l.display_type)
        self.assertEqual({l.product_id: l.product_uom_qty for l in reales},
                         {self.producto: 1, otro: 2})
        self.assertEqual(order.order_line.filtered(lambda l: l.display_type).name,
                         "[SKU no encontrado en Odoo: NO-EXISTE x 3]")

    def test_plano_una_cantidad_para_varios_skus_y_numerica(self):
        res = self._post(self._payload(items="WA-TEST-CRE-1, NO-EXISTE", qty=2))
        self.assertEqual(res.status_code, 200, res.text)
        order = self.env["sale.order"].browse(res.json()["quotation_id"])
        self.assertEqual(order.order_line.filtered(lambda l: not l.display_type).product_uom_qty, 2)

    def test_external_id_wpp_no_bloquea_pedidos(self):
        p = self._payload(external_id="wpp ", items="WA-TEST-CRE-1", qty="1")
        a = self._post(p).json()
        b = self._post(p).json()
        self.assertNotEqual(a["quotation_id"], b["quotation_id"])
        orden = self.env["sale.order"].browse(a["quotation_id"])
        self.assertFalse(orden.client_order_ref)

    def test_plano_rechazos_con_reason(self):
        casos = [
            (self._payload(items="WA-TEST-CRE-1", qty="abc"), "item_invalid_qty"),
            (self._payload(items="WA-TEST-CRE-1", qty="0"), "item_invalid_qty"),
            (self._payload(items="WA-TEST-CRE-1"), "item_invalid_qty"),
            (self._payload(items="A, B", qty="1, x"), "item_invalid_qty"),
            (self._payload(items="A, B", qty="1, 2, 3"), "items_qty_mismatch"),
            (self._payload(items=" , ,", qty="1"), "items_empty"),
            (self._payload(items="", qty="1"), "items_empty"),
        ]
        for payload, reason in casos:
            res = self._post(payload)
            self.assertEqual(res.status_code, 400, (reason, res.text))
            self.assertEqual(res.json()["reason"], reason)
