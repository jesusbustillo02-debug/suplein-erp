# -*- coding: utf-8 -*-
"""Fase 4: ingesta de pedidos web (POST /suplein/medusa/v1/orders/create) y aislamiento de
pedidos manuales. Datos sintéticos; todo se revierte al terminar cada test."""
import json
import os
import time
from unittest.mock import patch

from odoo import Command
from odoo.exceptions import AccessError
from odoo.tests import HttpCase, TransactionCase, new_test_user, tagged

from odoo.addons.suplein_medusa_bridge import bridge_security as bs
from odoo.addons.suplein_medusa_bridge import order_payload
from odoo.addons.suplein_medusa_bridge.models import product_product as pp_mod

SECRET = "orders-secret-" + "w" * 40
URL = "/suplein/medusa/v1/orders/create"


def _setup_catalogo(cls):
    """Productos de prueba con «19% IVA» excluido, como el catálogo real."""
    cls.env.company.write({
        "suplein_puntos_cop_por_bloque": 10000, "suplein_puntos_por_bloque": 500,
        "suplein_puntos_mult_premium": 1.5, "suplein_puntos_auto": True,
    })
    Tax = cls.env["account.tax"]
    cls.iva = Tax.search([("company_id", "=", cls.env.company.id), ("type_tax_use", "=", "sale"),
                          ("amount_type", "=", "percent"), ("amount", "=", 19.0)]).filtered(
        lambda t: not t.price_include)[:1] or Tax.create({
            "name": "19% IVA test", "amount": 19.0, "amount_type": "percent", "type_tax_use": "sale"})
    Product = cls.env["product.product"]
    cls.prod_a = Product.create({"name": "Whey test pedidos", "default_code": "TEST-BR-ORD-A", "type": "consu",
                                 "is_storable": True, "list_price": 100000, "taxes_id": [Command.set(cls.iva.ids)]})
    cls.prod_b = Product.create({"name": "Creatina test pedidos", "default_code": "TEST-BR-ORD-B",
                                 "type": "consu", "is_storable": True, "list_price": 50000,
                                 "taxes_id": [Command.set(cls.iva.ids)]})
    cls.no_vendible = Product.create({"name": "Insumo test", "default_code": "TEST-BR-ORD-NOSALE",
                                      "type": "consu", "is_storable": True, "sale_ok": False})
    cls.wh_bq = cls.env["stock.warehouse"].search([("code", "=", "BQ"), ("company_id", "=", cls.env.company.id)])
    cls.env["stock.quant"]._update_available_quantity(cls.prod_a, cls.wh_bq.lot_stock_id, 20)
    cls.env["stock.quant"]._update_available_quantity(cls.prod_b, cls.wh_bq.lot_stock_id, 20)
    cls.bridge_user = cls.env.ref("suplein_medusa_bridge.user_medusa_bridge")
    cls.envio = cls.env.ref("suplein_medusa_bridge.product_suplein_envio")
    cls.team_web = cls.env.ref("suplein_medusa_bridge.crm_team_web")
    cls.admin = cls.env.ref("base.user_admin")


@tagged("post_install", "-at_install")
class TestOrdersEndpoint(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _setup_catalogo(cls)

    def setUp(self):
        super().setUp()
        env_patch = patch.dict(os.environ, {bs.ENV_WEBHOOK_SECRET: SECRET})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.Order = self.env["sale.order"]
        self.Outbox = self.env["suplein.medusa.outbox"]

    def _pedido(self, medusa_id="order_TEST_1", customer=None, items=None, envio=12000, **extra):
        items = items if items is not None else [
            {"sku": "TEST-BR-ORD-A", "quantity": 2, "unit_price": 90000},   # 100.000 - 10 % cupón
            {"sku": "TEST-BR-ORD-B", "quantity": 1, "unit_price": 45000}]
        total = sum(i["quantity"] * i["unit_price"] for i in items) + envio
        pedido = {"id": medusa_id, "display_id": 1001, "currency_code": "cop",
                  "customer": customer or {"id": "cus_TEST_ORD_1", "email": "web.pedido.test@example.com",
                                           "first_name": "Cliente", "last_name": "Web Test",
                                           "phone": "3990005501"},
                  "items": items, "shipping_total": envio, "total": total,
                  "coupon_code": "bienvenido10", "payment_ref": "BOLD-TEST-0001"}
        pedido.update(extra)
        return pedido

    def _post(self, event_id, pedido, event_type="order.created"):
        body = json.dumps({"event_id": event_id, "event_type": event_type, "order": pedido}).encode()
        ts = int(time.time())
        return self.url_open(URL, data=body, headers={
            "Content-Type": "application/json", bs.HEADER_TIMESTAMP: str(ts),
            bs.HEADER_SIGNATURE: bs.compute_signature(SECRET, ts, body)})

    def _evento(self, event_id):
        return self.env["suplein.medusa.evento"].search([("event_id", "=", event_id)])

    def _orden(self, medusa_id):
        return self.Order.search([("medusa_order_id", "=", medusa_id)])

    # ------------------------------------------------------------------
    def test_pedido_web_completo(self):
        res = self._post("ord-evt-1", self._pedido())
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["status"], "procesado")
        order = self._orden("order_TEST_1")
        self.assertEqual(len(order), 1)
        self.assertEqual(order.state, "sale")
        self.assertEqual((order.warehouse_id, order.team_id), (self.wh_bq, self.team_web))
        self.assertEqual(order.user_id, self.admin, "Vendedor: Administrador")
        self.assertEqual((order.medusa_display_id, order.medusa_coupon_code, order.medusa_payment_ref,
                          order.client_order_ref), ("1001", "BIENVENIDO10", "BOLD-TEST-0001", "Web #1001"))
        self.assertEqual(order.create_uid, self.bridge_user, "La crea el usuario técnico, sin sudo")
        self.assertEqual(order.partner_id.medusa_customer_id, "cus_TEST_ORD_1")

        # Precio final cobrado, sin 19 % encima y sin domicilio: 237.000 cobrados - 12.000 de envío.
        self.assertEqual(order.amount_total, 225000)
        self.assertEqual(order.amount_tax, 0)
        linea_a = order.order_line.filtered(lambda l: l.product_id == self.prod_a)
        self.assertEqual((linea_a.product_uom_qty, linea_a.price_unit, linea_a.discount), (2, 90000, 0))
        self.assertFalse(linea_a.tax_id, "Sin gemelo con IVA incluido: línea sin recargo")
        self.assertFalse(order.order_line.filtered(lambda l: l.product_id.default_code == "SUPLEIN-ENVIO"))
        self.assertEqual(order.order_line.product_id, self.prod_a | self.prod_b)
        nota = order.message_ids.filtered(lambda m: "Domicilio cobrado en Medusa" in (m.body or ""))
        self.assertEqual(len(nota), 1, "El envío queda solo como nota informativa en el chatter")
        self.assertIn("$12.000", nota.body)
        self.assertIn("$237.000", nota.body)

        # Entrega en BQ, puntos sin el envío (225.000 -> 22 bloques x 500) y reventa.
        self.assertTrue(order.picking_ids)
        self.assertTrue(all(p.location_id == self.wh_bq.lot_stock_id for p in order.picking_ids))
        compra = self.env["suplein.puntos.movimiento"].search([("sale_order_id", "=", order.id)])
        self.assertEqual((compra.tipo, compra.monto_cop, compra.puntos), ("compra", 225000, 11000))
        self.assertEqual(order.partner_id.suplein_puntos_saldo, 11000)

        # Salidas: estado del pedido web, stock de los SKUs y saldo del cliente.
        # Hay stock en BQ: al confirmar ya queda reservado, así que el primer estado es «preparing».
        estado = self.Outbox.search([("event_type", "=", "order.status.updated"),
                                     ("dedupe_key", "=like", "order:order_TEST_1:r%")])
        self.assertEqual(estado.dedupe_key, "order:order_TEST_1:r1:preparing")
        payload = json.loads(estado.payload_json)
        self.assertTrue(payload.pop("updated_at"))
        self.assertEqual(payload, {"medusa_order_id": "order_TEST_1", "odoo_order": order.name,
                                   "status": "preparing", "carrier": None, "tracking_number": None,
                                   "delivered_at": None, "revision": 1})
        for sku in ("TEST-BR-ORD-A", "TEST-BR-ORD-B"):
            foto = self.env["suplein.medusa.catalog.snapshot"].search([("sku", "=", sku)])
            self.assertTrue(foto.last_outbox_id, sku)
        self.assertEqual(foto.stock_publicado, 19, "20 en BQ - 1 reservado para el pedido")
        cliente = self.Outbox.search([("event_type", "=", "customer.state.updated"),
                                      ("dedupe_key", "=like", "customer:cus_TEST_ORD_1:r%")], order="id desc", limit=1)
        self.assertEqual(json.loads(cliente.payload_json)["points_balance"], 11000)

        evento = self._evento("ord-evt-1")
        self.assertEqual((evento.state, evento.sale_order_id), ("procesado", order))
        self.assertIn(order.name, evento.resultado)
        self.assertEqual(order.medusa_payment_status, "captured", "Sin payment_status: pago capturado")

        # Reventa: un seguimiento por línea con servicios (el envío no cuenta), creado por el puente.
        segs = self._seguimientos(order)
        self.assertEqual(segs.product_id, self.prod_a | self.prod_b)
        self.assertEqual(segs.mapped("sale_order_line_id.order_id"), order)
        self.assertTrue(all(s.partner_id == order.partner_id.commercial_partner_id for s in segs))
        self.assertIn("reventa: 2", evento.resultado)

    def test_vendedor_admin_y_sin_linea_de_domicilio(self):
        """Vendedor = Administrador (visible en «Mis pedidos»); sin línea SUPLEIN-ENVIO; el total de
        Odoo cuadra exacto con `total - shipping_total`; equipo Web, puntos y reventa intactos."""
        res = self._post("ord-evt-vend", self._pedido("order_TEST_VEND", envio=15000))
        self.assertEqual(res.status_code, 200, res.text)
        order = self._orden("order_TEST_VEND")
        self.assertEqual((order.user_id, order.team_id, order.create_uid),
                         (self.admin, self.team_web, self.bridge_user))
        self.assertNotIn("SUPLEIN-ENVIO", order.order_line.product_id.mapped("default_code"))
        self.assertEqual(order.amount_total, 240000 - 15000)
        # Filtro por defecto de Ventas para el Administrador: «Mis pedidos» (user_id = uid).
        self.assertIn(order, self.Order.with_user(self.admin).search([("user_id", "=", self.admin.id)]))
        # Puntos sobre productos (225.000 -> 11.000) y reventa con el Administrador como responsable.
        compra = self.env["suplein.puntos.movimiento"].search([("sale_order_id", "=", order.id)])
        self.assertEqual((compra.monto_cop, compra.puntos), (225000, 11000))
        segs = self._seguimientos(order)
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs.user_id, self.admin)

    def test_pedido_sin_domicilio_no_deja_nota(self):
        res = self._post("ord-evt-sinenv", self._pedido("order_TEST_SINENV", envio=0))
        self.assertEqual(res.status_code, 200, res.text)
        order = self._orden("order_TEST_SINENV")
        self.assertEqual((order.amount_total, order.user_id), (225000, self.admin))
        self.assertFalse(order.message_ids.filtered(lambda m: "Domicilio cobrado" in (m.body or "")))

    def test_total_sin_domicilio_debe_cuadrar_exacto(self):
        """La validación es exacta contra `total - shipping_total`: si se comparara contra el total
        con domicilio, la orden (que ya no lleva línea de envío) descuadraría y no se crearía."""
        pedido = self._pedido("order_TEST_DESCUADRE")
        with patch("odoo.addons.suplein_medusa_bridge.models.sale_order.total_productos",
                   side_effect=lambda p: p["total"]):
            res = self._post("ord-evt-descuadre", pedido)
        self.assertEqual(res.status_code, 500, "Comparar contra el total CON envío debe fallar")
        self.assertEqual(self._evento("ord-evt-descuadre").state, "error")
        self.assertFalse(self._orden("order_TEST_DESCUADRE"))
        self.assertEqual(self._post("ord-evt-descuadre-2", pedido).status_code, 200)
        self.assertEqual(self._orden("order_TEST_DESCUADRE").amount_total, 225000)

    def test_vendedor_ausente_no_bloquea_el_pedido(self):
        with patch("odoo.addons.suplein_medusa_bridge.models.sale_order.VENDEDOR_WEB_XMLID",
                   "suplein_medusa_bridge.no_existe_vendedor"):
            res = self._post("ord-evt-sinvend", self._pedido("order_TEST_SINVEND"))
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self._orden("order_TEST_SINVEND").user_id, self.bridge_user)

    def _seguimientos(self, order):
        return self.env["suplein.reventa.seguimiento"].search([("sale_order_id", "=", order.id)])

    def test_pedido_pendiente_de_pago_queda_en_borrador_y_se_confirma_con_el_pago(self):
        outbox_antes = self.Outbox.search([])
        res = self._post("ord-evt-pend-1", self._pedido("order_TEST_PEND", payment_status="pending"))
        self.assertEqual((res.status_code, res.json()["status"]), (200, "procesado"), res.text)
        order = self._orden("order_TEST_PEND")
        self.assertEqual((order.state, order.medusa_payment_status), ("draft", "pending"))
        self.assertEqual(order.amount_total, 225000, "Cliente, líneas y total (sin domicilio) validados")
        self.assertEqual(order.user_id, self.admin)
        self.assertEqual(order.create_uid, self.bridge_user)
        self.assertFalse(order.picking_ids, "Sin entrega ni reserva de stock hasta confirmar el pago")
        self.assertFalse(self.env["suplein.puntos.movimiento"].search([("sale_order_id", "=", order.id)]))
        self.assertFalse(self._seguimientos(order), "Reventa solo con compra confirmada")
        self.assertFalse((self.Outbox.search([]) - outbox_antes).filtered(
            lambda e: e.event_type == "order.status.updated"), "La orden pendiente no informa estado")
        self.assertIn("pendiente por confirmar pago", self._evento("ord-evt-pend-1").resultado)

        # Reintento idéntico (mismo event_id) y reenvío aún pendiente (otro event_id): nada cambia.
        self.assertEqual(self._post("ord-evt-pend-1", self._pedido(
            "order_TEST_PEND", payment_status="pending")).json()["status"], "duplicado")
        res = self._post("ord-evt-pend-2", self._pedido("order_TEST_PEND", payment_status="pending"))
        self.assertEqual(res.status_code, 200)
        self.assertEqual((order.state, self._orden("order_TEST_PEND")), ("draft", order))

        # Total de productos distinto al de la cotización: revisión, no se confirma.
        res = self._post("ord-evt-pend-3", self._pedido(
            "order_TEST_PEND", payment_status="captured",
            items=[{"sku": "TEST-BR-ORD-A", "quantity": 2, "unit_price": 90000}]))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(order.state, "draft")

        # Pago capturado con otro domicilio (no hace parte de la venta): confirma la MISMA orden
        # y la registra en reventa.
        res = self._post("ord-evt-pend-4", self._pedido("order_TEST_PEND", payment_status="captured", envio=8000))
        self.assertEqual((res.status_code, res.json()["status"]), (200, "procesado"), res.text)
        self.assertEqual(self._orden("order_TEST_PEND"), order)
        self.assertEqual((order.state, order.medusa_payment_status), ("sale", "captured"))
        self.assertTrue(order.picking_ids)
        self.assertEqual(self.env["suplein.puntos.movimiento"].search(
            [("sale_order_id", "=", order.id)]).mapped("tipo"), ["compra"])
        self.assertEqual(len(self._seguimientos(order)), 2)
        self.assertIn("Pago confirmado", self._evento("ord-evt-pend-4").resultado)
        self.assertTrue(self.Outbox.search([("dedupe_key", "=like", "order:order_TEST_PEND:r1:%")]))

        # Reintentos posteriores del pago: sin duplicar orden, puntos ni reventa.
        for event_id in ("ord-evt-pend-4", "ord-evt-pend-5"):
            self.assertEqual(self._post(event_id, self._pedido(
                "order_TEST_PEND", payment_status="captured")).status_code, 200)
        self.assertEqual(self.Order.search_count([("medusa_order_id", "=", "order_TEST_PEND")]), 1)
        self.assertEqual(len(self._seguimientos(order)), 2)
        self.assertEqual(self.env["suplein.puntos.movimiento"].search_count(
            [("sale_order_id", "=", order.id), ("tipo", "=", "compra")]), 1)

    def test_confirmar_en_ventas_un_pedido_pendiente_da_el_pago_por_confirmado(self):
        self._post("ord-evt-pend-man", self._pedido("order_TEST_PEND_MAN", payment_status="pending"))
        order = self._orden("order_TEST_PEND_MAN")
        gerente = new_test_user(self.env, login="bridge_pend_sales",
                                 groups="base.group_user,sales_team.group_sale_manager,stock.group_stock_user")
        order.with_user(gerente).action_confirm()
        self.assertEqual((order.state, order.medusa_payment_status), ("sale", "captured"))
        self.assertEqual(len(self._seguimientos(order)), 2, "La reventa también se registra al confirmar en Ventas")
        # Si Medusa informa luego el pago, no se duplica nada.
        res = self._post("ord-evt-pend-man-2", self._pedido("order_TEST_PEND_MAN", payment_status="captured"))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(self._seguimientos(order)), 2)

    def test_reentrega_completa_la_reventa_sin_duplicar(self):
        """Un pedido confirmado cuyas líneas no se registraron (p. ej. el producto no tenía servicios)
        se completa en el siguiente reenvío de Medusa, sin duplicar las que ya estaban."""
        self.prod_b.product_tmpl_id.suplein_servings_per_unit = 0
        self.assertEqual(self._post("ord-evt-rev-1", self._pedido("order_TEST_REV")).status_code, 200)
        order = self._orden("order_TEST_REV")
        self.assertEqual(self._seguimientos(order).product_id, self.prod_a)
        self.prod_b.product_tmpl_id.suplein_servings_per_unit = 60
        self.assertEqual(self._post("ord-evt-rev-2", self._pedido("order_TEST_REV")).status_code, 200)
        self.assertEqual(self._seguimientos(order).product_id, self.prod_a | self.prod_b)
        self.assertEqual(self._post("ord-evt-rev-3", self._pedido("order_TEST_REV")).status_code, 200)
        self.assertEqual(len(self._seguimientos(order)), 2)

    def test_iva_incluido_si_existe_impuesto_gemelo(self):
        gemelo = self.iva.copy({"name": "19% IVA incluido test", "price_include_override": "tax_included"})
        self.assertTrue(gemelo.price_include)
        res = self._post("ord-evt-iva", self._pedido("order_TEST_IVA", envio=0))
        self.assertEqual(res.status_code, 200, res.text)
        order = self._orden("order_TEST_IVA")
        self.assertEqual(order.amount_total, 225000, "El IVA va dentro del precio cobrado")
        self.assertAlmostEqual(order.amount_untaxed + order.amount_tax, 225000, places=2)
        self.assertGreater(order.amount_tax, 0)
        self.assertEqual(order.order_line.tax_id, gemelo)

    def test_premium_en_pedido_web(self):
        premium = self.env["product.product"].with_context(active_test=False).search(
            [("default_code", "=", "SUPLEIN-PREMIUM-ANUAL")], limit=1)
        if not premium:
            self.skipTest("No existe SUPLEIN-PREMIUM-ANUAL")
        items = [{"sku": "SUPLEIN-PREMIUM-ANUAL", "quantity": 1, "unit_price": 30000},
                 {"sku": "TEST-BR-ORD-A", "quantity": 1, "unit_price": 100000}]
        res = self._post("ord-evt-prem", self._pedido("order_TEST_PREM", items=items, envio=0))
        self.assertEqual(res.status_code, 200, res.text)
        order = self._orden("order_TEST_PREM")
        self.assertTrue(order.partner_id.suplein_es_premium)
        compra = self.env["suplein.puntos.movimiento"].search([("sale_order_id", "=", order.id)])
        self.assertEqual((compra.monto_cop, compra.multiplicador, compra.puntos), (100000, 1.5, 7500))

    def test_idempotencia_por_event_id_y_por_medusa_order_id(self):
        self.assertEqual(self._post("ord-evt-idem-1", self._pedido("order_TEST_IDEM")).status_code, 200)
        order = self._orden("order_TEST_IDEM")
        # Mismo event_id: duplicado, no se reprocesa.
        res = self._post("ord-evt-idem-1", self._pedido("order_TEST_IDEM"))
        self.assertEqual(res.json()["status"], "duplicado")
        # Otro event_id para el mismo pedido de Medusa: no crea otra orden.
        res = self._post("ord-evt-idem-2", self._pedido("order_TEST_IDEM"))
        self.assertEqual((res.status_code, res.json()["status"]), (200, "procesado"))
        self.assertEqual(self._orden("order_TEST_IDEM"), order)
        self.assertIn("ya registrado", self._evento("ord-evt-idem-2").resultado)
        self.assertEqual(self._evento("ord-evt-idem-2").sale_order_id, order)
        self.assertEqual(self.env["suplein.puntos.movimiento"].search_count(
            [("sale_order_id", "=", order.id), ("tipo", "=", "compra")]), 1, "Puntos sin duplicar")

    def test_sku_inexistente_o_no_vendible_no_crea_nada(self):
        partners_antes = self.env["res.partner"].search_count([])
        for sku, event_id in (("TEST-BR-NO-EXISTE", "ord-evt-sku-1"), ("TEST-BR-ORD-NOSALE", "ord-evt-sku-2")):
            with self.subTest(sku=sku):
                items = [{"sku": "TEST-BR-ORD-A", "quantity": 1, "unit_price": 100000},
                         {"sku": sku, "quantity": 1, "unit_price": 5000}]
                res = self._post(event_id, self._pedido("order_TEST_SKU", items=items,
                                                        customer={"id": "cus_TEST_SKU", "first_name": "Sku"}))
                self.assertEqual(res.status_code, 500)
                evento = self._evento(event_id)
                self.assertEqual(evento.state, "error")
                self.assertIn(sku, evento.error_summary)
                self.assertFalse(self._orden("order_TEST_SKU"), "Sin pedido parcial")
                self.assertFalse(evento.sale_order_id)
        self.assertEqual(self.env["res.partner"].search_count([]), partners_antes,
                         "El contacto nuevo también se revierte")
        # Cuando el SKU existe, el reintento de Medusa sí crea el pedido.
        self.no_vendible.sale_ok = True
        res = self._post("ord-evt-sku-2", self._pedido("order_TEST_SKU", items=[
            {"sku": "TEST-BR-ORD-A", "quantity": 1, "unit_price": 100000},
            {"sku": "TEST-BR-ORD-NOSALE", "quantity": 1, "unit_price": 5000}],
            customer={"id": "cus_TEST_SKU", "first_name": "Sku"}))
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(self._orden("order_TEST_SKU"))

    def test_contacto_ambiguo_queda_en_revision_sin_pedido(self):
        self.env["res.partner"].create({"name": "Amb A test", "email": "amb.pedido.test@example.com"})
        self.env["res.partner"].create({"name": "Amb B test", "email": "amb.pedido.test@example.com"})
        res = self._post("ord-evt-amb", self._pedido("order_TEST_AMB", customer={
            "id": "cus_TEST_AMB", "email": "amb.pedido.test@example.com", "first_name": "Amb"}))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(self._evento("ord-evt-amb").state, "revision")
        self.assertFalse(self._orden("order_TEST_AMB"))
        self.assertFalse(self.Outbox.search([("dedupe_key", "=like", "order:order_TEST_AMB:%")]))

    def test_payload_invalido_400(self):
        casos = {
            "total-no-cuadra": self._pedido("order_TEST_BAD", total=1),
            "moneda": self._pedido("order_TEST_BAD", currency_code="usd"),
            "sin-items": self._pedido("order_TEST_BAD", items=[]),
            "cantidad-0": self._pedido("order_TEST_BAD", items=[{"sku": "TEST-BR-ORD-A", "quantity": 0,
                                                                 "unit_price": 1}], envio=0),
            "precio-negativo": self._pedido("order_TEST_BAD", items=[{"sku": "TEST-BR-ORD-A", "quantity": 1,
                                                                      "unit_price": -5}], envio=0),
            "sku-minusculas": self._pedido("order_TEST_BAD", items=[{"sku": "test-a", "quantity": 1,
                                                                     "unit_price": 1}], envio=0),
            "id-malo": self._pedido("order con espacios"),
            "sin-cliente": self._pedido("order_TEST_BAD", customer="x"),
            "pago-desconocido": self._pedido("order_TEST_BAD", payment_status="paid"),
            "pago-no-texto": self._pedido("order_TEST_BAD", payment_status=True),
        }
        for nombre, pedido in casos.items():
            with self.subTest(caso=nombre):
                res = self._post("ord-evt-bad-%s" % nombre, pedido)
                self.assertEqual(res.status_code, 400)
                self.assertFalse(self._evento("ord-evt-bad-%s" % nombre))
        self.assertFalse(self._orden("order_TEST_BAD"))
        self.assertEqual(self._post("ord-evt-bad-tipo", self._pedido(), event_type="ping").status_code, 400)
        self.assertEqual(order_payload.SKU_RE.pattern, pp_mod.SKU_RE.pattern)


@tagged("post_install", "-at_install")
class TestAislamientoPedidosManuales(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _setup_catalogo(cls)
        cls.vendedor = new_test_user(cls.env, login="bridge_ord_sales",
                                     groups="base.group_user,sales_team.group_sale_salesman,stock.group_stock_user")
        cls.cliente = cls.env["res.partner"].create({"name": "Cliente mostrador test",
                                                     "medusa_customer_id": "cus_TEST_MANUAL"})
        cls.Outbox = cls.env["suplein.medusa.outbox"]

    def _orden(self, medusa_order_id=False, user=None):
        Order = self.env["sale.order"].with_user(user) if user else self.env["sale.order"]
        return Order.create({
            "partner_id": self.cliente.id, "warehouse_id": self.wh_bq.id, "medusa_order_id": medusa_order_id,
            "order_line": [Command.create({"product_id": self.prod_a.id, "product_uom_qty": 1,
                                           "price_unit": 100000, "tax_id": [Command.clear()]})]})

    def _entregar(self, order):
        for picking in order.picking_ids:
            picking.action_assign()
            picking.move_ids.write({"quantity": 1, "picked": True})
            picking.button_validate()

    def _eventos_pedido(self):
        return self.Outbox.search([("event_type", "=like", "order.%")])

    def test_pedido_manual_nunca_sale_hacia_medusa(self):
        antes = self._eventos_pedido()
        order = self._orden(user=self.vendedor)
        self.assertFalse(order._suplein_es_pedido_medusa())
        order.action_confirm()
        self._entregar(order)
        self.assertEqual(order.delivery_status, "full")
        order2 = self._orden(user=self.vendedor)
        order2.action_confirm()
        order2._action_cancel()
        self.assertEqual(order._suplein_medusa_sincronizar_estado(), 0)
        self.assertEqual(self._eventos_pedido(), antes, "Ningún evento de pedido para órdenes manuales")
        # El cliente sí está enlazado: sus puntos se publican, pero nunca la orden.
        self.assertFalse(self.Outbox.search([("payload_json", "ilike", order.name)]))

    def test_pedido_web_informa_confirmado_cancelado_y_enviado(self):
        web = self._orden("order_TEST_WEB_EST")
        self.assertTrue(web._suplein_es_pedido_medusa())
        web.action_confirm()
        self._entregar(web)
        web2 = self._orden("order_TEST_WEB_CAN")
        web2.action_confirm()
        web2._action_cancel()
        claves = set(self._eventos_pedido().mapped("dedupe_key"))
        self.assertTrue({"order:order_TEST_WEB_EST:r1:preparing", "order:order_TEST_WEB_EST:r2:shipped",
                         "order:order_TEST_WEB_CAN:r1:preparing", "order:order_TEST_WEB_CAN:r2:cancelled"} <= claves)
        ev = self.Outbox.search([("dedupe_key", "=", "order:order_TEST_WEB_EST:r2:shipped")])
        self.assertEqual(ev.create_uid, self.bridge_user)

    def test_la_cola_rechaza_eventos_de_pedido_sin_id_de_medusa(self):
        Outbox = self.Outbox.with_user(self.bridge_user)
        for payload in ({"odoo_order": "S00001", "status": "confirmed"}, {"medusa_order_id": ""}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                Outbox._encolar("order.status.updated", "order:manual:1", payload)

    def test_usuario_tecnico_no_ve_ni_toca_pedidos_manuales(self):
        manual = self._orden()
        web = self._orden("order_TEST_WEB_ACL")
        Order = self.env["sale.order"].with_user(self.bridge_user)
        visibles = Order.search([("id", "in", (manual | web).ids)])
        self.assertEqual(visibles, web)
        with self.assertRaises(AccessError):
            manual.with_user(self.bridge_user).read(["name"])
        with self.assertRaises(AccessError):
            manual.with_user(self.bridge_user).write({"note": "x"})
        with self.assertRaises(AccessError):
            manual.order_line.with_user(self.bridge_user).write({"price_unit": 1})
        with self.assertRaises(AccessError):
            Order.create({"partner_id": self.cliente.id})
        with self.assertRaises(AccessError):
            web.with_user(self.bridge_user).unlink()
        with self.assertRaises(AccessError):
            self.env["stock.quant"].with_user(self.bridge_user).create(
                {"product_id": self.prod_a.id, "location_id": self.wh_bq.lot_stock_id.id, "quantity": 5})
        with self.assertRaises(AccessError):
            self.env["suplein.puntos.movimiento"].with_user(self.bridge_user).create({
                "partner_id": self.cliente.id, "tipo": "ajuste", "puntos": 1000, "motivo": "x"})
        for grupo in ("sales_team.group_sale_salesman", "stock.group_stock_user", "base.group_system"):
            self.assertFalse(self.bridge_user.has_group(grupo), grupo)

    def test_datos_web(self):
        self.assertEqual((self.envio.type, self.envio.default_code), ("service", "SUPLEIN-ENVIO"))
        self.assertFalse(self.envio.product_tmpl_id.suplein_publicar_web)
        self.assertFalse(self.envio.taxes_id)
        self.assertEqual(self.team_web.name, "Web")
        self.env.cr.execute("SELECT indexdef FROM pg_indexes WHERE indexname = %s",
                            ("suplein_sale_order_medusa_order_id_uniq",))
        self.assertIn("medusa_order_id IS NOT NULL", self.env.cr.fetchone()[0])
        self.assertFalse(self._orden("order_TEST_COPY").copy().medusa_order_id)
