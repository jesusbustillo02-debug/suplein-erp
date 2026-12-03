# -*- coding: utf-8 -*-
"""Fase 5: transportadora, guía, «Marcar entregado» y estado de seguimiento web hacia Medusa."""
import json

from odoo import Command
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged

from .test_orders import _setup_catalogo


@tagged("post_install", "-at_install")
class TestDespachoYSeguimiento(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _setup_catalogo(cls)
        cls.bodeguero = new_test_user(cls.env, login="bridge_desp_stock",
                                      groups="base.group_user,stock.group_stock_user")
        cls.portal = new_test_user(cls.env, login="bridge_desp_portal", groups="base.group_portal")
        cls.cliente = cls.env["res.partner"].create({
            "name": "Cliente despacho test", "email": "despacho.test@example.com", "phone": "3990007701",
            "medusa_customer_id": "cus_TEST_DESP"})
        cls.sin_stock = cls.env["product.product"].create({
            "name": "Producto sin stock test", "default_code": "TEST-BR-DESP-0", "type": "consu",
            "is_storable": True, "list_price": 80000})
        cls.Outbox = cls.env["suplein.medusa.outbox"]

    def _orden(self, product, qty=1, medusa_order_id=False):
        order = self.env["sale.order"].create({
            "partner_id": self.cliente.id, "warehouse_id": self.wh_bq.id, "medusa_order_id": medusa_order_id,
            "order_line": [Command.create({"product_id": product.id, "product_uom_qty": qty,
                                           "price_unit": product.list_price, "tax_id": [Command.clear()]})]})
        order.action_confirm()
        return order

    def _despacho(self, order):
        return order.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")

    def _validar(self, picking):
        picking = picking.with_user(self.bodeguero)
        picking.action_assign()
        for move in picking.move_ids:
            move.write({"quantity": move.product_uom_qty, "picked": True})
        picking.button_validate()
        self.assertEqual(picking.state, "done")

    def _eventos(self, medusa_id):
        return self.Outbox.search([("event_type", "=", "order.status.updated"),
                                   ("dedupe_key", "=like", "order:%s:r%%" % medusa_id)], order="id asc")

    def _ultimo(self, medusa_id):
        return json.loads(self._eventos(medusa_id)[-1].payload_json)

    # ------------------------------------------------------------------
    def test_ciclo_completo_de_un_pedido_web(self):
        order = self._orden(self.sin_stock, 2, "order_TEST_DESP_1")
        despacho = self._despacho(order)
        self.assertEqual(order.suplein_web_status, "confirmado", "Sin stock reservado aún")
        self.assertEqual([e.dedupe_key for e in self._eventos("order_TEST_DESP_1")],
                         ["order:order_TEST_DESP_1:r1:confirmed"])

        # Llega mercancía a BQ y se reserva: «preparando».
        self.env["stock.quant"]._update_available_quantity(self.sin_stock, self.wh_bq.lot_stock_id, 5)
        despacho.with_user(self.bodeguero).action_assign()
        self.assertEqual(order.suplein_web_status, "preparando")
        self.assertEqual(self._ultimo("order_TEST_DESP_1")["status"], "preparing")

        # Se carga transportadora y guía (con espacios sobrantes) antes de validar.
        despacho.with_user(self.bodeguero).write({"suplein_transportadora": "  Servientrega ",
                                                  "suplein_numero_guia": " SV 0001 2345 "})
        self.assertEqual((despacho.suplein_transportadora, despacho.suplein_numero_guia),
                         ("Servientrega", "SV 0001 2345"))
        ultimo = self._ultimo("order_TEST_DESP_1")
        self.assertEqual((ultimo["status"], ultimo["carrier"], ultimo["tracking_number"]),
                         ("preparing", "Servientrega", "SV 0001 2345"))

        # Validar el despacho: «despachado».
        self._validar(despacho)
        self.assertEqual(order.suplein_web_status, "despachado")
        self.assertEqual(self._ultimo("order_TEST_DESP_1")["status"], "shipped")
        self.assertIsNone(self._ultimo("order_TEST_DESP_1")["delivered_at"])

        # Botón «Marcar entregado»: «entregado», con fecha.
        despacho.with_user(self.bodeguero).action_suplein_marcar_entregado()
        self.assertTrue(despacho.suplein_entregado and despacho.suplein_entregado_at)
        self.assertEqual(order.suplein_web_status, "entregado")
        eventos = self._eventos("order_TEST_DESP_1")
        payload = json.loads(eventos[-1].payload_json)
        self.assertEqual(eventos[-1].dedupe_key, "order:order_TEST_DESP_1:r5:delivered")
        self.assertTrue(payload.pop("updated_at").endswith("Z"))
        self.assertEqual(payload, {
            "medusa_order_id": "order_TEST_DESP_1", "odoo_order": order.name, "status": "delivered",
            "carrier": "Servientrega", "tracking_number": "SV 0001 2345",
            "delivered_at": despacho.suplein_entregado_at.strftime("%Y-%m-%dT%H:%M:%SZ"), "revision": 5})
        self.assertEqual([e.state for e in eventos], ["descartado"] * 4 + ["pendiente"],
                         "Solo la última foto queda pendiente de envío")
        self.assertTrue(all(e.create_uid == self.bridge_user for e in eventos))
        for dato in ("despacho.test", "3990007701", "Cliente despacho"):
            self.assertNotIn(dato, eventos[-1].payload_json)
        # Pulsar otra vez no hace nada.
        despacho.with_user(self.bodeguero).action_suplein_marcar_entregado()
        self.assertEqual(len(self._eventos("order_TEST_DESP_1")), 5)

    def test_actualizar_guia_tras_despachar_sin_duplicar(self):
        order = self._orden(self.prod_a, 1, "order_TEST_DESP_2")
        despacho = self._despacho(order)
        self._validar(despacho)
        n = len(self._eventos("order_TEST_DESP_2"))
        despacho.write({"suplein_transportadora": "Coordinadora", "suplein_numero_guia": "CO-111"})
        self.assertEqual(len(self._eventos("order_TEST_DESP_2")), n + 1)
        # Mismos valores (o con espacios sobrantes): no hay evento nuevo.
        despacho.write({"suplein_transportadora": "Coordinadora", "suplein_numero_guia": " CO-111 "})
        self.assertEqual(len(self._eventos("order_TEST_DESP_2")), n + 1)
        self.assertEqual(self.env["sale.order"]._cron_suplein_estado_pedidos_web(), 0)
        # Corrección de la guía: una actualización limpia con el nuevo número.
        despacho.write({"suplein_numero_guia": "CO-222"})
        ultimo = self._ultimo("order_TEST_DESP_2")
        self.assertEqual((ultimo["status"], ultimo["carrier"], ultimo["tracking_number"]),
                         ("shipped", "Coordinadora", "CO-222"))
        self.assertEqual(len(self._eventos("order_TEST_DESP_2")), n + 2)
        # Borrar la guía también se informa (tracking_number = null).
        despacho.write({"suplein_numero_guia": False})
        self.assertIsNone(self._ultimo("order_TEST_DESP_2")["tracking_number"])

    def test_pedido_manual_no_encola_nada(self):
        antes = self.Outbox.search([("event_type", "=like", "order.%")])
        order = self._orden(self.prod_a, 1)
        despacho = self._despacho(order)
        despacho.with_user(self.bodeguero).write({"suplein_transportadora": "Domicilio Barranquilla",
                                                  "suplein_numero_guia": "DOM-1"})
        self._validar(despacho)
        despacho.with_user(self.bodeguero).action_suplein_marcar_entregado()
        self.assertEqual(order.suplein_web_status, "entregado", "El estado se calcula igual en Odoo")
        self.assertEqual(order._suplein_medusa_sincronizar_estado(), 0)
        self.env["sale.order"]._cron_suplein_estado_pedidos_web()
        self.assertEqual(self.Outbox.search([("event_type", "=like", "order.%")]), antes,
                         "Ningún evento de pedido para órdenes manuales")
        self.assertFalse(self.Outbox.search([("payload_json", "ilike", "DOM-1")]))

    def test_estados_recibido_y_cancelado(self):
        borrador = self.env["sale.order"].create({"partner_id": self.cliente.id, "medusa_order_id": "order_TEST_DESP_3"})
        self.assertEqual(borrador.suplein_web_status, "recibido")
        order = self._orden(self.prod_a, 1, "order_TEST_DESP_4")
        order._action_cancel()
        self.assertEqual(order.suplein_web_status, "cancelado")
        self.assertEqual(self._ultimo("order_TEST_DESP_4")["status"], "cancelled")

    def test_permisos_y_validaciones(self):
        order = self._orden(self.prod_a, 1, "order_TEST_DESP_5")
        despacho = self._despacho(order)
        with self.assertRaises(UserError):
            despacho.with_user(self.bodeguero).action_suplein_marcar_entregado()   # aún no validado
        recepcion = self.env["stock.picking"].create({
            "picking_type_id": self.wh_bq.in_type_id.id,
            "location_id": self.env.ref("stock.stock_location_suppliers").id,
            "location_dest_id": self.wh_bq.lot_stock_id.id})
        with self.assertRaises(UserError):
            recepcion.action_suplein_marcar_entregado()
        despacho.write({"suplein_numero_guia": "linea1\nlinea2\t "})
        self.assertEqual(despacho.suplein_numero_guia, "linea1 linea2", "Saltos y espacios se normalizan")
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            despacho.write({"suplein_transportadora": "x" * 65})
        self._validar(despacho)
        quants_antes = self.env["stock.quant"].search([("product_id", "=", self.prod_a.id)]).read(
            ["quantity", "reserved_quantity"])
        with self.assertRaises(AccessError):
            despacho.with_user(self.portal).action_suplein_marcar_entregado()
        despacho.with_user(self.bodeguero).action_suplein_marcar_entregado()
        self.assertEqual(self.env["stock.quant"].search([("product_id", "=", self.prod_a.id)]).read(
            ["quantity", "reserved_quantity"]), quants_antes, "Marcar entregado no toca stock.quant")
        self.assertFalse(despacho.copy().suplein_entregado)
        # El usuario técnico no puede tocar entregas de pedidos manuales (regla de registro).
        manual = self._despacho(self._orden(self.prod_b, 1))
        with self.assertRaises(AccessError):
            manual.with_user(self.bridge_user).write({"suplein_numero_guia": "X-1"})
        cron = self.env.ref("suplein_medusa_bridge.ir_cron_suplein_estado_pedidos_web")
        self.assertTrue(cron.active)
        self.assertEqual(cron.code.strip(), "model._cron_suplein_estado_pedidos_web()")
