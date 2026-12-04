# -*- coding: utf-8 -*-
"""Fase 6: cotización de puntos, reserva por carrito y canje estricto en pedidos web.

Reglas de prueba (las de suplein_puntos): 100 pts = 60 COP; tope 15 % si margen > 30 %, si no 10 %;
los servicios no cuentan. Datos sintéticos; todo se revierte."""
import json
import os
import time
from datetime import timedelta
from unittest.mock import patch

import psycopg2

from odoo import Command, fields
from odoo.exceptions import AccessError
from odoo.tests import HttpCase, TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger

from odoo.addons.suplein_medusa_bridge import bridge_security as bs

SECRET = "points-secret-" + "p" * 40
BASE = "/suplein/medusa/v1"


def _setup(cls):
    cls.env.company.write({
        "suplein_puntos_cop_por_bloque": 10000, "suplein_puntos_por_bloque": 500,
        "suplein_puntos_mult_premium": 1.5, "suplein_puntos_auto": True,
        "suplein_canje_puntos": 100, "suplein_canje_cop": 60, "suplein_canje_umbral_margen": 30.0,
        "suplein_canje_tope_alto": 15.0, "suplein_canje_tope_bajo": 10.0,
    })
    P = cls.env["product.product"]
    comunes = {"type": "consu", "is_storable": True, "list_price": 100000, "taxes_id": [Command.clear()]}
    cls.alto = P.create(dict(comunes, name="Margen alto test", default_code="TEST-PTS-ALTO", standard_price=50000))
    cls.bajo = P.create(dict(comunes, name="Margen bajo test", default_code="TEST-PTS-BAJO", standard_price=80000))
    cls.sin_costo = P.create(dict(comunes, name="Sin costo test", default_code="TEST-PTS-SINCOSTO"))
    cls.servicio = P.create({"name": "Servicio test", "default_code": "TEST-PTS-SERV", "type": "service",
                             "list_price": 30000, "taxes_id": [Command.clear()]})
    bq = cls.env["stock.warehouse"].search([("code", "=", "BQ"), ("company_id", "=", cls.env.company.id)])
    for producto in (cls.alto, cls.bajo, cls.sin_costo):
        cls.env["stock.quant"]._update_available_quantity(producto, bq.lot_stock_id, 50)
    cls.bridge_user = cls.env.ref("suplein_medusa_bridge.user_medusa_bridge")
    cls.Mov = cls.env["suplein.puntos.movimiento"]
    cls.cliente = cls._cliente_con_saldo("cus_TEST_PTS", 100000)


def _cliente_con_saldo(cls, medusa_id, puntos):
    partner = cls.env["res.partner"].create({"name": "Cliente puntos %s" % medusa_id,
                                             "email": "%s@example.com" % medusa_id.lower(),
                                             "medusa_customer_id": medusa_id})
    if puntos:
        cls.env["suplein.puntos.movimiento"].create({"partner_id": partner.id, "tipo": "ajuste",
                                                     "puntos": puntos, "motivo": "Saldo de prueba"})
    return partner


@tagged("post_install", "-at_install")
class TestPuntosCheckoutHttp(HttpCase):

    _cliente_con_saldo = classmethod(_cliente_con_saldo)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _setup(cls)

    def setUp(self):
        super().setUp()
        env_patch = patch.dict(os.environ, {bs.ENV_WEBHOOK_SECRET: SECRET})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.Reserva = self.env["suplein.medusa.points.reservation"]

    def _post(self, ruta, cuerpo):
        body = json.dumps(cuerpo).encode()
        ts = int(time.time())
        return self.url_open(BASE + ruta, data=body, headers={
            "Content-Type": "application/json", bs.HEADER_TIMESTAMP: str(ts),
            bs.HEADER_SIGNATURE: bs.compute_signature(SECRET, ts, body)})

    def _carrito(self, con_servicio=True):
        items = [{"sku": "TEST-PTS-ALTO", "qty": 1, "unit_price": 90000},      # margen 44 % -> 15 %
                 {"sku": "TEST-PTS-BAJO", "qty": 1, "unit_price": 100000},     # margen 20 % -> 10 %
                 {"sku": "TEST-PTS-SINCOSTO", "qty": 1, "unit_price": 100000}]  # sin costo -> 10 %
        if con_servicio:
            items.append({"sku": "TEST-PTS-SERV", "qty": 1, "unit_price": 30000})
        return items

    def _reservar(self, cart_id, puntos, medusa_id="cus_TEST_PTS", items=None):
        return self._post("/points/reserve", {"medusa_customer_id": medusa_id, "cart_id": cart_id,
                                              "points": puntos, "items": items or self._carrito()})

    # ------------------------------------------------------------------
    def test_cotizacion_con_mezcla_de_margenes_sin_filtrar_costos(self):
        res = self._post("/points/quote", {"medusa_customer_id": "cus_TEST_PTS", "items": self._carrito()})
        self.assertEqual(res.status_code, 200, res.text)
        # Tope = 13.500 + 10.000 + 10.000 = 33.500 COP -> 55.832 pts (= 33.499 COP); el servicio no cuenta.
        self.assertEqual(res.json(), {"ok": True, "points_balance": 100000, "max_redeemable_points": 55832,
                                      "max_discount_cop": 33499, "cop_per_100_points": 60})
        for prohibido in ("cost", "standard", "margin", "margen", "pct", "50000", "80000"):
            self.assertNotIn(prohibido, res.text.lower())
        sin_servicio = self._post("/points/quote", {"medusa_customer_id": "cus_TEST_PTS",
                                                     "items": self._carrito(con_servicio=False)})
        self.assertEqual(sin_servicio.json()["max_redeemable_points"], 55832, "Los servicios no suman tope")
        # Mismo resultado que suplein_puntos sobre una orden real con esas líneas.
        orden = self.env["sale.order"].create({"partner_id": self.cliente.id, "order_line": [
            Command.create({"product_id": p.id, "product_uom_qty": 1, "price_unit": precio, "tax_id": [Command.clear()]})
            for p, precio in ((self.alto, 90000), (self.bajo, 100000), (self.sin_costo, 100000))]})
        self.assertEqual(orden._suplein_puntos_resumen_canje()["max_puntos"], 55832)
        # El saldo limita; SKU desconocido no suma; cliente desconocido -> ceros.
        pobre = self._cliente_con_saldo("cus_TEST_PTS_POBRE", 1000)
        res = self._post("/points/quote", {"medusa_customer_id": "cus_TEST_PTS_POBRE", "items": self._carrito()})
        self.assertEqual((res.json()["points_balance"], res.json()["max_redeemable_points"],
                          res.json()["max_discount_cop"]), (1000, 1000, 600))
        self.assertTrue(pobre)
        res = self._post("/points/quote", {"medusa_customer_id": "cus_TEST_PTS",
                                           "items": [{"sku": "TEST-PTS-NOEXISTE", "qty": 1, "unit_price": 1000}]})
        self.assertEqual(res.json()["max_redeemable_points"], 0)
        res = self._post("/points/quote", {"medusa_customer_id": "cus_TEST_NADIE", "items": self._carrito()})
        self.assertEqual(res.json()["points_balance"], 0)
        self.assertEqual(self._post("/points/quote", {"items": self._carrito()}).status_code, 400)

    def test_reserva_descuenta_disponible_bloquea_exceso_y_libera(self):
        grande = [{"sku": "TEST-PTS-ALTO", "qty": 10, "unit_price": 100000}]   # tope 150.000 COP
        res = self._reservar("cart_TEST_1", 60000, items=grande)
        self.assertEqual(res.status_code, 200, res.text)
        cuerpo = res.json()
        self.assertEqual((cuerpo["points_reserved"], cuerpo["discount_cop"], cuerpo["points_balance"]),
                         (60000, 36000, 40000))
        reserva = self.Reserva.search([("cart_id", "=", "cart_TEST_1")])
        self.assertEqual((reserva.state, reserva.partner_id, reserva.create_uid),
                         ("activa", self.cliente, self.bridge_user))
        self.assertAlmostEqual(reserva.expires_at, fields.Datetime.now() + timedelta(minutes=20),
                               delta=timedelta(minutes=1))

        # Otro carrito solo ve 40.000 disponibles.
        res = self._post("/points/quote", {"medusa_customer_id": "cus_TEST_PTS", "cart_id": "cart_TEST_2",
                                           "items": grande})
        self.assertEqual((res.json()["points_balance"], res.json()["max_redeemable_points"]), (40000, 40000))
        res = self._reservar("cart_TEST_2", 50000, items=grande)
        self.assertEqual(res.status_code, 409)
        self.assertEqual((res.json()["error"], res.json()["max_redeemable_points"]), ("points_not_available", 40000))
        self.assertFalse(self.Reserva.search([("cart_id", "=", "cart_TEST_2")]))
        self.assertEqual(self._reservar("cart_TEST_2", 40000, items=grande).status_code, 200)

        # Actualizar el propio carrito no cuenta su reserva anterior; puntos sin valor exacto -> 409.
        self.assertEqual(self._reservar("cart_TEST_1", 30000, items=grande).json()["points_reserved"], 30000)
        self.assertEqual(self.Reserva.search_count([("cart_id", "=", "cart_TEST_1")]), 1)
        self.assertEqual(self._reservar("cart_TEST_1", 101, items=grande).json()["error"], "points_not_normalized")
        # Tope por margen del carrito.
        res = self._reservar("cart_TEST_3", 20000, items=[{"sku": "TEST-PTS-BAJO", "qty": 1, "unit_price": 100000}])
        self.assertEqual((res.status_code, res.json()["max_redeemable_points"]), (409, 16665))
        # Cliente desconocido / carrito de otro cliente.
        self.assertEqual(self._reservar("cart_TEST_4", 100, medusa_id="cus_TEST_NADIE").status_code, 404)
        self._cliente_con_saldo("cus_TEST_PTS_OTRO", 5000)
        res = self._reservar("cart_TEST_1", 1000, medusa_id="cus_TEST_PTS_OTRO")
        self.assertEqual((res.status_code, res.json()["error"]), (409, "cart_belongs_to_other_customer"))

        # Liberar (idempotente).
        res = self._post("/points/release", {"cart_id": "cart_TEST_2"})
        self.assertEqual(res.json(), {"ok": True, "cart_id": "cart_TEST_2", "released": True})
        self.assertEqual(self._post("/points/release", {"cart_id": "cart_TEST_2"}).json()["released"], False)
        self.assertEqual(self.Reserva.search([("cart_id", "=", "cart_TEST_2")]).state, "liberada")
        res = self._post("/points/quote", {"medusa_customer_id": "cus_TEST_PTS", "items": grande})
        self.assertEqual(res.json()["points_balance"], 70000, "100.000 - 30.000 del carrito 1")

    def _pedido(self, medusa_id, puntos, descuento, cart_id=None, cliente="cus_TEST_PTS", envio=12000):
        items = [{"sku": "TEST-PTS-ALTO", "quantity": 1, "unit_price": 90000},
                 {"sku": "TEST-PTS-BAJO", "quantity": 1, "unit_price": 100000}]
        pedido = {"id": medusa_id, "currency_code": "cop", "customer": {"id": cliente, "first_name": "Puntos"},
                  "items": items, "shipping_total": envio, "points_redeemed": puntos,
                  "points_discount_cop": descuento, "total": 190000 + envio - descuento}
        if cart_id:
            pedido["cart_id"] = cart_id
        return pedido

    def _crear(self, event_id, pedido):
        return self._post("/orders/create", {"event_id": event_id, "event_type": "order.created", "order": pedido})

    def _orden(self, medusa_id):
        return self.env["sale.order"].search([("medusa_order_id", "=", medusa_id)])

    def test_pedido_con_canje_valido_consumiendo_reserva(self):
        self.assertEqual(self._reservar("cart_TEST_ORD", 30000).status_code, 200)
        res = self._crear("pts-evt-ok", self._pedido("order_TEST_PTS_OK", 30000, 18000, cart_id="cart_TEST_ORD"))
        self.assertEqual(res.status_code, 200, res.text)
        order = self._orden("order_TEST_PTS_OK")
        self.assertEqual((order.state, order.amount_total), ("sale", 172000), "Sin domicilio")
        self.assertEqual(order.user_id, self.env.ref("base.user_admin"))
        descuento = self.env.ref("suplein_puntos.product_suplein_puntos_descuento")
        linea = order.order_line.filtered(lambda l: l.product_id == descuento)
        self.assertEqual((linea.price_total, bool(linea.tax_id)), (-18000, False))
        movs = self.Mov.search([("sale_order_id", "=", order.id)])
        canje = movs.filtered(lambda m: m.tipo == "redencion")
        compra = movs.filtered(lambda m: m.tipo == "compra")
        self.assertEqual((canje.puntos, canje.monto_cop), (-30000, 18000))
        # Puntos ganados sobre el neto pagado sin envío: 90.000 + 100.000 - 18.000 = 172.000 -> 8.500.
        self.assertEqual((compra.monto_cop, compra.puntos), (172000, 8500))
        self.env.invalidate_all()
        reserva = self.Reserva.search([("cart_id", "=", "cart_TEST_ORD")])
        self.assertEqual((reserva.state, reserva.order_id), ("consumida", order))
        self.assertEqual(self.cliente.suplein_puntos_saldo, 78500)
        estado = self.env["suplein.medusa.outbox"].search([("event_type", "=", "customer.state.updated"),
                                                          ("dedupe_key", "=like", "customer:cus_TEST_PTS:r%")],
                                                         order="id desc", limit=1)
        self.assertEqual(json.loads(estado.payload_json)["points_balance"], 78500)
        # La reserva ya consumida no se puede reutilizar.
        res = self._crear("pts-evt-ok-2", self._pedido("order_TEST_PTS_OK2", 30000, 18000, cart_id="cart_TEST_ORD"))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(self._reservar("cart_TEST_ORD", 1000).json()["error"], "cart_already_ordered")

    def test_pedido_pendiente_con_canje_bloquea_puntos_y_cancelar_los_devuelve(self):
        self.assertEqual(self._reservar("cart_TEST_PEND", 30000).status_code, 200)
        pedido = self._pedido("order_TEST_PTS_PEND", 30000, 18000, cart_id="cart_TEST_PEND")
        pedido["payment_status"] = "pending"
        res = self._crear("pts-evt-pend", pedido)
        self.assertEqual(res.status_code, 200, res.text)
        order = self._orden("order_TEST_PTS_PEND")
        self.assertEqual((order.state, order.medusa_payment_status, order.amount_total), ("draft", "pending", 172000))
        movs = self.Mov.search([("sale_order_id", "=", order.id)])
        self.assertEqual(movs.mapped("tipo"), ["redencion"], "Canje aplicado; sin puntos de compra aún")
        self.env.invalidate_all()
        reserva = self.Reserva.search([("cart_id", "=", "cart_TEST_PEND")])
        self.assertEqual((reserva.state, reserva.order_id), ("consumida", order))
        self.assertEqual(self.cliente.suplein_puntos_saldo, 70000, "Los puntos no se pueden gastar dos veces")

        # El pago no llega: cancelar la cotización devuelve exactamente lo canjeado.
        order._action_cancel()
        self.env.invalidate_all()
        self.assertEqual(self.cliente.suplein_puntos_saldo, 100000)
        # Un pago capturado tardío para la orden ya cancelada queda en revisión manual.
        pedido["payment_status"] = "captured"
        res = self._crear("pts-evt-pend-2", pedido)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(order.state, "cancel")
        self.assertEqual(self.env["sale.order"].search_count([("medusa_order_id", "=", "order_TEST_PTS_PEND")]), 1)

    def test_pedido_pendiente_con_canje_y_pago_confirmado(self):
        pedido = self._pedido("order_TEST_PTS_PEND_OK", 30000, 18000)
        pedido["payment_status"] = "pending"
        self.assertEqual(self._crear("pts-evt-pok-1", pedido).status_code, 200)
        order = self._orden("order_TEST_PTS_PEND_OK")
        self.assertEqual(order.state, "draft")
        pedido["payment_status"] = "captured"
        res = self._crear("pts-evt-pok-2", pedido)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual((order.state, order.medusa_payment_status), ("sale", "captured"))
        movs = self.Mov.search([("sale_order_id", "=", order.id)])
        self.assertEqual(sorted(movs.mapped("tipo")), ["compra", "redencion"])
        self.assertEqual(movs.filtered(lambda m: m.tipo == "compra").puntos, 8500)
        self.env.invalidate_all()
        self.assertEqual(self.cliente.suplein_puntos_saldo, 78500)

    def test_canje_sin_reserva_valido(self):
        res = self._crear("pts-evt-sinres", self._pedido("order_TEST_PTS_SR", 20000, 12000))
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self._orden("order_TEST_PTS_SR").amount_total, 178000)

    def test_modo_estricto_revision_sin_pedido_ni_recorte(self):
        self._cliente_con_saldo("cus_TEST_PTS_POCO", 1000)
        self.assertEqual(self._reservar("cart_TEST_OTRO", 30000).status_code, 200)
        self.assertEqual(self._reservar("cart_TEST_MISMATCH", 10000).status_code, 200)
        casos = {
            "tope": self._pedido("order_TEST_PTS_E1", 40000, 24000),                       # tope 23.500 COP
            "saldo": self._pedido("order_TEST_PTS_E2", 5000, 3000, cliente="cus_TEST_PTS_POCO"),
            "tasa": self._pedido("order_TEST_PTS_E3", 30000, 20000),                       # 30.000 pts = 18.000
            "no-normalizado": self._pedido("order_TEST_PTS_E4", 101, 60),
            "reserva-distinta": self._pedido("order_TEST_PTS_E5", 20000, 12000, cart_id="cart_TEST_MISMATCH"),
        }
        saldo_antes = self.cliente.suplein_puntos_saldo
        movs_antes = self.Mov.search_count([])
        for nombre, pedido in casos.items():
            with self.subTest(caso=nombre):
                res = self._crear("pts-evt-err-%s" % nombre, pedido)
                self.assertEqual(res.status_code, 409, res.text)
                evento = self.env["suplein.medusa.evento"].search([("event_id", "=", "pts-evt-err-%s" % nombre)])
                self.assertEqual(evento.state, "revision")
                self.assertIn("no se", evento.error_summary)
                self.assertNotIn("example.com", evento.error_summary)
                self.assertFalse(self._orden(pedido["id"]), "Sin pedido parcial")
        self.assertEqual(self.Mov.search_count([]), movs_antes, "Ningún movimiento de puntos")
        self.assertEqual(self.cliente.suplein_puntos_saldo, saldo_antes)
        self.assertEqual(self.Reserva.search([("cart_id", "=", "cart_TEST_MISMATCH")]).state, "activa")

        # Otro carrito tiene 90.000 reservados: sin reserva propia solo quedan 10.000.
        self.assertEqual(self._post("/points/release", {"cart_id": "cart_TEST_OTRO"}).status_code, 200)
        grande = [{"sku": "TEST-PTS-ALTO", "qty": 10, "unit_price": 100000}]
        self.assertEqual(self._reservar("cart_TEST_OTRO2", 90000, items=grande).status_code, 200)
        res = self._crear("pts-evt-err-reservado", self._pedido("order_TEST_PTS_E6", 20000, 12000))
        self.assertEqual(res.status_code, 409)
        self.assertIn("saldo disponible", self.env["suplein.medusa.evento"].search(
            [("event_id", "=", "pts-evt-err-reservado")]).error_summary)

    def test_payload_de_canje_invalido_400(self):
        malo = self._pedido("order_TEST_PTS_BAD", 30000, 18000)
        malo["total"] = 202000          # no descuenta el canje
        self.assertEqual(self._crear("pts-evt-bad-1", malo).status_code, 400)
        solo_puntos = self._pedido("order_TEST_PTS_BAD", 30000, 0)
        self.assertEqual(self._crear("pts-evt-bad-2", solo_puntos).status_code, 400)
        self.assertEqual(self._reservar("cart con espacio", 100).status_code, 400)
        self.assertEqual(self._post("/points/release", {}).status_code, 400)


@tagged("post_install", "-at_install")
class TestPuntosCheckoutModelo(TransactionCase):

    _cliente_con_saldo = classmethod(_cliente_con_saldo)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _setup(cls)
        cls.Reserva = cls.env["suplein.medusa.points.reservation"]
        cls.vendedor = new_test_user(cls.env, login="bridge_pts_sales",
                                     groups="base.group_user,sales_team.group_sale_salesman")
        cls.gerente = new_test_user(cls.env, login="bridge_pts_manager",
                                    groups="base.group_user,sales_team.group_sale_manager")

    def _reserva(self, cart_id, puntos, minutos=20):
        return self.Reserva.create({"cart_id": cart_id, "partner_id": self.cliente.id, "points_reserved": puntos,
                                    "discount_cop": puntos * 60 // 100,
                                    "expires_at": fields.Datetime.now() + timedelta(minutes=minutos)})

    def test_cron_vence_reservas(self):
        vieja = self._reserva("cart_TEST_CRON_1", 1000, minutos=-1)
        nueva = self._reserva("cart_TEST_CRON_2", 1000)
        self.assertEqual(self.Reserva._puntos_reservados(self.cliente.id), 1000, "La vencida ya no cuenta")
        self.assertGreaterEqual(self.Reserva._cron_vencer(), 1)
        self.assertEqual((vieja.state, nueva.state), ("vencida", "activa"))
        cron = self.env.ref("suplein_medusa_bridge.ir_cron_suplein_reservas_puntos")
        self.assertEqual((cron.interval_number, cron.interval_type, cron.active), (10, "minutes", True))

    def test_canje_en_odoo_respeta_reservas_web(self):
        self._reserva("cart_TEST_BO", 90000)
        orden = self.env["sale.order"].with_user(self.vendedor).create({
            "partner_id": self.cliente.id,
            "order_line": [Command.create({"product_id": self.alto.id, "product_uom_qty": 10,
                                           "price_unit": 100000, "tax_id": [Command.clear()]})]})
        info = orden._suplein_puntos_resumen_canje()
        self.assertEqual((info["saldo"], info["max_puntos"]), (10000, 10000))
        mov, recortado = orden._suplein_puntos_canjear(50000)
        self.assertTrue(recortado)
        self.assertEqual(mov.puntos, -10000, "El canje de mostrador no toma puntos reservados por la web")

    def test_un_solo_carrito_activo_y_permisos(self):
        self._reserva("cart_TEST_UNICO", 1000)
        with mute_logger("odoo.sql_db"), self.assertRaises(psycopg2.IntegrityError), self.env.cr.savepoint():
            self._reserva("cart_TEST_UNICO", 1000)
            self.env.flush_all()
        reserva = self.Reserva.search([("cart_id", "=", "cart_TEST_UNICO")])
        for user in (self.vendedor, self.env.ref("base.public_user")):
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                self.Reserva.with_user(user).search([])
        self.assertEqual(self.Reserva.with_user(self.gerente).search([("id", "=", reserva.id)]), reserva)
        with self.assertRaises(AccessError):
            reserva.with_user(self.gerente).write({"state": "liberada"})
        with self.assertRaises(AccessError):
            reserva.with_user(self.bridge_user).unlink()
        with self.assertRaises(AccessError):
            self.env["suplein.medusa.points.lock"].with_user(self.vendedor).search([])
        with self.assertRaises(AccessError):
            self.env["suplein.medusa.points.lock"].with_user(self.bridge_user).create({"partner_id": self.cliente.id})
