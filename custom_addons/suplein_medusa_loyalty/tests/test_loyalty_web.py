# -*- coding: utf-8 -*-
"""Con `sale_loyalty` instalado y una promoción automática activa en Odoo, el pedido web se crea y
confirma con lo cobrado en Medusa (sin recompensas de Odoo); los pedidos manuales no cambian."""
import json
import os
import time
from unittest.mock import patch

from odoo.tests import HttpCase, tagged

from odoo.addons.suplein_medusa_bridge import bridge_security as bs

SECRET = "loyalty-secret-" + "l" * 40


@tagged("post_install", "-at_install")
class TestPedidoWebSinLealtadOdoo(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.producto = cls.env["product.product"].create({
            "name": "Producto lealtad test", "default_code": "TEST-LOY-WEB", "type": "consu",
            "is_storable": True, "list_price": 100000, "taxes_id": [(5, 0, 0)]})
        cls.programa = cls.env["loyalty.program"].create({
            "name": "Promo 10 % test", "program_type": "promotion", "trigger": "auto",
            "applies_on": "current",
            "rule_ids": [(0, 0, {"minimum_amount": 0, "reward_point_amount": 1, "reward_point_mode": "order"})],
            "reward_ids": [(0, 0, {"reward_type": "discount", "discount": 10, "discount_mode": "percent",
                                   "discount_applicability": "order", "required_points": 1})],
        })

    def setUp(self):
        super().setUp()
        env_patch = patch.dict(os.environ, {bs.ENV_WEBHOOK_SECRET: SECRET})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _post(self, pedido):
        body = json.dumps({"event_id": "loy-%s" % pedido["id"], "event_type": "order.created",
                           "order": pedido}).encode()
        ts = int(time.time())
        return self.url_open("/suplein/medusa/v1/orders/create", data=body, headers={
            "Content-Type": "application/json", bs.HEADER_TIMESTAMP: str(ts),
            bs.HEADER_SIGNATURE: bs.compute_signature(SECRET, ts, body)})

    def test_pedido_web_ignora_programas_de_odoo(self):
        res = self._post({"id": "order_TEST_LOY_1", "currency_code": "cop",
                          "customer": {"id": "cus_TEST_LOY_1", "email": "loy.test@example.com",
                                       "first_name": "Loy"},
                          "items": [{"sku": "TEST-LOY-WEB", "quantity": 2, "unit_price": 90000}],
                          "shipping_total": 0, "total": 180000})
        self.assertEqual(res.status_code, 200, res.text)
        order = self.env["sale.order"].search([("medusa_order_id", "=", "order_TEST_LOY_1")])
        self.assertEqual((order.state, order.amount_total), ("sale", 180000))
        self.assertFalse(order.order_line.filtered("is_reward_line"))
        self.assertFalse(order.coupon_point_ids)

    def test_pedido_manual_sigue_usando_lealtad(self):
        cliente = self.env["res.partner"].create({"name": "Cliente mostrador lealtad test"})
        lineas = [(0, 0, {"product_id": self.producto.id, "product_uom_qty": 1, "price_unit": 100000,
                          "tax_id": [(5, 0, 0)]})]
        manual = self.env["sale.order"].create({"partner_id": cliente.id, "order_line": lineas})
        web = self.env["sale.order"].create({"partner_id": cliente.id, "order_line": lineas,
                                             "medusa_order_id": "order_TEST_LOY_2"})
        manual._update_programs_and_rewards()
        web._update_programs_and_rewards()
        self.assertTrue(manual.coupon_point_ids, "El pedido manual sigue evaluando los programas de Odoo")
        self.assertFalse(web.coupon_point_ids)
        manual.action_confirm()
        self.assertEqual(manual.state, "sale")
