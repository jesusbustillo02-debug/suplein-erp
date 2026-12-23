# -*- coding: utf-8 -*-
"""Embajadores entre Odoo y Medusa: endpoints firmados, atribución, entrega, `ambassador.updated` y
aislamiento de pedidos manuales. Datos sintéticos; todo se revierte al terminar cada test."""
import json
import os
import time
from datetime import timedelta
from unittest.mock import patch

from odoo import Command, fields
from odoo.exceptions import AccessError
from odoo.tests import HttpCase, TransactionCase, new_test_user, tagged

from odoo.addons.suplein_embajadores.models.suplein_embajador_periodo import nombre_periodo, periodo_colombia, rango_utc
from odoo.addons.suplein_embajadores.tests.test_constancia import PARAMETROS
from odoo.addons.suplein_medusa_bridge import bridge_security as bs

from .test_orders import _setup_catalogo

SECRET = "embajadores-secret-" + "e" * 40
BASE = "/suplein/medusa/v1/"
HASH = "c" * 64


def _setup_embajador(cls):
    cls.env.company.write(PARAMETROS)
    cls.partner_emb = cls.env["res.partner"].create({
        "name": "Embajadora Web Test", "email": "emb.web.test@example.com", "phone": "3990008801",
        "medusa_customer_id": "cus_TEST_EMB"})
    cls.embajador = cls.env["suplein.embajador"].create({
        "partner_id": cls.partner_emb.id, "slug": "test-emb-web", "display_name_public": "@test-emb-web"})
    cls.embajador.action_aprobar()


def _eventos(env, embajador):
    return env["suplein.medusa.outbox"].search([
        ("event_type", "=", "ambassador.updated"), ("dedupe_key", "=like", "ambassador:%s:r%%" % embajador.id)],
        order="id")


@tagged("post_install", "-at_install")
class TestEmbajadoresEndpoints(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _setup_catalogo(cls)
        _setup_embajador(cls)

    def setUp(self):
        super().setUp()
        env_patch = patch.dict(os.environ, {bs.ENV_WEBHOOK_SECRET: SECRET})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _post(self, ruta, cuerpo, secret=SECRET):
        body = json.dumps(cuerpo).encode()
        ts = int(time.time())
        return self.url_open(BASE + ruta, data=body, headers={
            "Content-Type": "application/json", bs.HEADER_TIMESTAMP: str(ts),
            bs.HEADER_SIGNATURE: bs.compute_signature(secret, ts, body)})

    def _pedir(self, n, status=200, cliente=None, **extra):
        pedido = {"id": "order_TEST_EMB_%s" % n, "currency_code": "cop",
                  "customer": cliente or {"id": "cus_TEST_EMB_C%s" % n, "first_name": "Seguidor",
                                          "email": "seguidor%s.emb@example.com" % n},
                  "items": [{"sku": "TEST-BR-ORD-A", "quantity": 1, "unit_price": 90000},
                            {"sku": "TEST-BR-ORD-B", "quantity": 1, "unit_price": 45000}],
                  "shipping_total": 12000, "total": 147000}
        pedido.update(extra)
        res = self._post("orders/create", {"event_id": "emb-ord-%s-%s" % (n, extra.get("payment_status", "x")),
                                           "event_type": "order.created", "order": pedido})
        self.assertEqual(res.status_code, status, res.text)
        order = self.env["sale.order"].search([("medusa_order_id", "=", pedido["id"])])
        return order, order.suplein_ambassador_commission_id

    # ------------------------------------------------------------------
    def test_firma_obligatoria(self):
        for ruta in ("ambassadors/apply", "ambassadors/visit", "ambassadors/username", "ambassadors/summary"):
            with self.subTest(ruta=ruta):
                self.assertEqual(self._post(ruta, {}, secret="otro-" + "q" * 40).status_code, 401)
                self.assertEqual(self._post(ruta, {}).status_code, 400)

    def test_visita(self):
        cuerpo = {"slug": "TEST-emb-web", "visitor_hash": HASH, "landing_path": "/producto/x?email=a@b.co#z"}
        res = self._post("ambassadors/visit", cuerpo)
        self.assertEqual((res.status_code, res.json()),
                         (200, {"ok": True, "slug": "test-emb-web", "coupon_code": "TESTEMBWEB", "unique": True}))
        self.assertFalse(self._post("ambassadors/visit", cuerpo).json()["unique"])
        visita = self.env["suplein.embajador.visita"].search([("ambassador_id", "=", self.embajador.id)])
        self.assertEqual((len(visita), visita.hits, visita.landing_path), (1, 2, "/producto/x"))
        self.assertEqual(visita.create_uid, self.bridge_user)
        self.assertEqual(self._post("ambassadors/visit", dict(cuerpo, slug="no-existe")).status_code, 404)
        for malo in ({"visitor_hash": "190.0.0.1"}, {"visitor_hash": "3001234567"}, {"landing_path": "//x.co"},
                     {"landing_path": "https://x.co"}, {"slug": 5}):
            with self.subTest(malo=malo):
                self.assertEqual(self._post("ambassadors/visit", dict(cuerpo, **malo)).status_code, 400)
        self.embajador.action_pausar()
        self.assertEqual(self._post("ambassadors/visit", cuerpo).status_code, 404)

    def test_cambio_de_usuario(self):
        def cambiar(slug, cliente="cus_TEST_EMB"):
            res = self._post("ambassadors/username", {"medusa_customer_id": cliente, "slug": slug})
            return res.status_code, res.json()
        self.assertEqual(cambiar("test-emb-x", "cus_NADIE")[0], 404)
        self.assertEqual(cambiar("no válido"), (400, {"ok": False, "error": "slug_invalid"}))
        self.assertEqual(cambiar("checkout"), (400, {"ok": False, "error": "slug_reserved"}))
        otro = self.env["suplein.embajador"].create({
            "partner_id": self.env["res.partner"].create({"name": "Otro emb"}).id, "slug": "test-emb-otro"})
        self.assertEqual(cambiar("test-emb-otro"), (409, {"ok": False, "error": "slug_taken"}))

        status, cuerpo = cambiar("Test-Emb-Nuevo")
        self.assertEqual(status, 200)
        self.assertTrue(cuerpo.pop("next_change_at"))
        self.assertEqual(cuerpo, {"ok": True, "slug": "test-emb-nuevo", "coupon_code": "TESTEMBNUEVO",
                                  "display_name": "@test-emb-nuevo", "previous_slugs": ["test-emb-web"]})
        payload = json.loads(_eventos(self.env, self.embajador)[-1].payload_json)
        self.assertEqual((payload["slug"], payload["previous_slugs"], payload["previous_coupon_codes"]),
                         ("test-emb-nuevo", ["test-emb-web"], ["TESTEMBWEB"]))

        self.assertEqual(cambiar("test-emb-nuevo")[0], 200, "Repetir la petición es inofensivo")
        status, cuerpo = cambiar("test-emb-tres")
        self.assertEqual((status, cuerpo["error"]), (429, "cooldown"))
        self.embajador.slug_changed_at -= timedelta(days=8)
        self.assertEqual(cambiar("test-emb-tres")[0], 200)
        self.embajador.action_pausar()
        self.assertEqual(cambiar("test-emb-cuatro"), (409, {"ok": False, "error": "not_active"}))
        self.assertTrue(otro.exists())

    def test_resumen_no_embajador(self):
        no = {"ok": True, "is_ambassador": False}
        self.env["res.partner"].create({"name": "Cliente web", "medusa_customer_id": "cus_TEST_NOEMB",
                                        "email": "noemb@example.com"})
        for cuerpo in ({"medusa_customer_id": "cus_TEST_NOEMB"}, {"medusa_customer_id": "cus_NADIE"},
                       {"email": "noemb@example.com", "email_verified": True},
                       # El id manda: el correo de un embajador no abre su ficha a otro cliente.
                       {"medusa_customer_id": "cus_TEST_NOEMB", "email": "emb.web.test@example.com",
                        "email_verified": True}):
            with self.subTest(cuerpo=cuerpo):
                res = self._post("ambassadors/summary", cuerpo)
                self.assertEqual((res.status_code, res.json()), (200, no))

    def test_resumen_por_correo_solo_verificado_y_enlazado(self):
        def pedir(**cuerpo):
            return self._post("ambassadors/summary", cuerpo)
        self.assertEqual(pedir(email="EMB.web.test@example.com", email_verified=True).json()["slug"], "test-emb-web")
        for extra in ({}, {"email_verified": False}, {"email_verified": "true"}, {"email_verified": 1}):
            with self.subTest(extra=extra):
                self.assertEqual(pedir(email="emb.web.test@example.com", **extra).status_code, 400)
        self.assertEqual(pedir(email="no-es-correo", email_verified=True).status_code, 400)
        partner = self.env["res.partner"].create({"name": "Sin web", "email": "sinweb.emb@example.com"})
        self.env["suplein.embajador"].create({"partner_id": partner.id, "slug": "test-emb-sinweb"}).action_aprobar()
        self.assertFalse(pedir(email="sinweb.emb@example.com", email_verified=True).json()["is_ambassador"],
                         "Ficha sin enlazar: no se expone ni se enlaza")
        self.assertFalse(partner.medusa_customer_id)

    def test_resumen_con_comisiones_sin_datos_del_comprador(self):
        def resumen():
            res = self._post("ambassadors/summary", {"medusa_customer_id": "cus_TEST_EMB"})
            self.assertEqual(res.status_code, 200, res.text)
            return res
        cuerpo = resumen().json()
        self.assertEqual(cuerpo.pop("monthly_score")["score_percent"], 0.0)
        self.assertEqual(cuerpo, {
            "ok": True, "is_ambassador": True, "state": "active", "slug": "test-emb-web",
            "coupon_code": "TESTEMBWEB", "display_name": "@test-emb-web", "commission_rate": 10.0,
            "discount_percent": 10.0, "can_change_username": True, "next_username_change_at": None,
            "stats": {"visits": 0, "orders": 0, "conversion_rate": 0.0, "pending_cop": 0, "approved_cop": 0,
                      "paid_cop": 0},
            "recent_commissions": []})

        for visitante in (HASH, "d" * 64):
            self._post("ambassadors/visit", {"slug": "test-emb-web", "visitor_hash": visitante})
        comisiones = {}
        for n, estado in enumerate(("pending", "approved", "paid", "rejected"), 20):
            _order, comisiones[estado] = self._pedir(
                n, display_id=9000 + n, ambassador_slug="test-emb-web",
                ambassador_visitor_hash=HASH if estado == "pending" else None)
            comisiones[estado].state = estado
        # Una venta manual del mismo embajador no sale de Odoo.
        manual = self.env["sale.order"].create({
            "partner_id": self.env["res.partner"].create({"name": "Mostrador"}).id,
            "suplein_ambassador_id": self.embajador.id,
            "order_line": [Command.create({"product_id": self.prod_a.id, "price_unit": 777000})]})
        manual.action_confirm()
        self.assertTrue(manual.suplein_ambassador_commission_id)
        self.embajador.slug_changed_at = fields.Datetime.now()

        res = resumen()
        cuerpo = res.json()
        self.assertEqual(cuerpo["stats"], {"visits": 2, "orders": 3, "conversion_rate": 50.0, "pending_cop": 13500,
                                           "approved_cop": 13500, "paid_cop": 13500})
        self.assertFalse(cuerpo["can_change_username"])
        self.assertTrue(cuerpo["next_username_change_at"].endswith("Z"))
        self.assertEqual([(c["order_ref"], c["state"]) for c in cuerpo["recent_commissions"]],
                         [("9023", "rejected"), ("9022", "paid"), ("9021", "approved"), ("9020", "pending")])
        fila = cuerpo["recent_commissions"][0]
        self.assertTrue(fila.pop("date").endswith("Z"))
        self.assertEqual(fila, {"order_ref": "9023", "source": "link", "base_cop": 135000, "rate": 10.0,
                                "commission_cop": 13500, "state": "rejected"})
        for dato in ("Seguidor", "seguidor", "example.com", "cus_TEST_EMB_C", "Mostrador", manual.name, "777000"):
            self.assertNotIn(dato, res.text)

        # Máximo 20, de la más reciente a la más antigua.
        for n in range(30, 48):
            self._pedir(n, display_id=9000 + n, coupon_code="TESTEMBWEB")
        refs = [c["order_ref"] for c in resumen().json()["recent_commissions"]]
        self.assertEqual((len(refs), refs[0], refs[-1]), (20, "9047", "9022"))
        self.embajador.action_pausar()
        cuerpo = resumen().json()
        self.assertEqual((cuerpo["is_ambassador"], cuerpo["state"], cuerpo["can_change_username"]),
                         (True, "paused", False))

    def test_resumen_constancia_mensual(self):
        def constancia():
            res = self._post("ambassadors/summary", {"medusa_customer_id": "cus_TEST_EMB"})
            self.assertEqual(res.status_code, 200, res.text)
            return res.json().get("monthly_score")
        Mes = self.env["suplein.embajador.mes"]
        periodo = periodo_colombia()
        self.assertEqual(constancia()["criteria"]["stories"],
                         {"current": 0, "target": 6, "points": 0.0, "max_points": 30.0})
        self.assertFalse(Mes.search([("ambassador_id", "=", self.embajador.id)]), "Consultar no escribe")

        mes = Mes.create({"ambassador_id": self.embajador.id, "period_key": periodo, "stories_count": 6,
                          "collabs_count": 3})
        self.env["suplein.embajador.visita"].create([
            {"ambassador_id": self.embajador.id, "visitor_hash": "v%s" % n} for n in range(75)])
        _order, comision = self._pedir(60, coupon_code="TESTEMBWEB")
        cuerpo = constancia()
        self.assertEqual((cuerpo["score_percent"], cuerpo["criteria"]["orders"]["pending"]), (61.1, 1))
        comision._suplein_aprobar()
        self.assertEqual(constancia(), {
            "period": periodo, "period_label": nombre_periodo(periodo), "score_percent": 83.3,
            "threshold_percent": 80.0, "eligible_for_redemption": True, "redemption_state": "none",
            "ondemand_requested": False,
            "criteria": {
                "stories": {"current": 6, "target": 6, "points": 30.0, "max_points": 30.0},
                "collabs": {"current": 3, "target": 4, "points": 15.0, "max_points": 20.0},
                "visits": {"current": 75, "target": 150, "points": 10.0, "max_points": 20.0},
                "orders": {"current": 1, "pending": 0, "points_per_order": 20.0, "points": 20.0,
                           "base_weight": 20.0},
                "ondemand": {"required": False, "current": 0, "target": 1, "points": 0.0, "max_points": 10.0}}})
        mes._suplein_canjear("Suplemento interno")
        res = self._post("ambassadors/summary", {"medusa_customer_id": "cus_TEST_EMB"})
        cuerpo = res.json()["monthly_score"]
        self.assertEqual((cuerpo["redemption_state"], cuerpo["eligible_for_redemption"]), ("redeemed", False))
        self.assertNotIn("Suplemento interno", res.text)
        self.embajador.action_pausar()
        self.assertIsNone(constancia(), "Solo para embajadores activos")

    def test_postulacion(self):
        def postular(evento, cliente="cus_TEST_POST", **solicitud):
            return self._post("ambassadors/apply", {
                "event_id": evento, "event_type": "ambassador.applied",
                "customer": {"id": cliente, "email": "%s@example.com" % cliente.lower(), "first_name": "Postulante"},
                "application": solicitud})
        res = postular("emb-post-1", instagram_handle="@Test.Emb_Post", city="Soledad")
        self.assertEqual(res.status_code, 200, res.text)
        emb = self.env["suplein.embajador"].search([("partner_id.medusa_customer_id", "=", "cus_TEST_POST")])
        self.assertEqual((emb.state, emb.slug, emb.coupon_code, emb.city),
                         ("pending", "test-emb-post", "TESTEMBPOST", "Soledad"))
        self.assertEqual((emb.create_uid, emb.payout_method), (self.bridge_user, "productos"))
        self.assertFalse(_eventos(self.env, emb), "Una solicitud nueva no se devuelve a la tienda")
        self.assertEqual(postular("emb-post-1", city="Otra").json()["status"], "duplicado")
        self.assertEqual(emb.city, "Soledad")
        emb.action_rechazar()
        postular("emb-post-2", city="Malambo")
        self.assertEqual((emb.state, emb.city), ("pending", "Malambo"))
        emb.action_aprobar()
        postular("emb-post-3", city="Galapa", desired_slug="test-emb-robo")
        self.assertEqual((emb.state, emb.city, emb.slug), ("active", "Malambo", "test-emb-post"))
        # Usuario ocupado: la solicitud entra y el usuario lo define quien aprueba.
        res = postular("emb-post-4", cliente="cus_TEST_POST2", desired_slug="test-emb-web")
        self.assertEqual(res.status_code, 200, res.text)
        otro = self.env["suplein.embajador"].search([("partner_id.medusa_customer_id", "=", "cus_TEST_POST2")])
        self.assertEqual((otro.state, otro.slug), ("pending", False))
        self.assertEqual(postular("emb-post-5", display_name="<b>x</b>").status_code, 400)

    def test_correo_sin_verificar_no_toma_el_perfil_de_un_embajador(self):
        partner = self.env["res.partner"].create({"name": "Emb mostrador", "email": "emb.mostrador@example.com"})
        emb = self.env["suplein.embajador"].create({"partner_id": partner.id, "slug": "test-emb-mostr"})
        emb.action_aprobar()
        cuerpo = {"event_id": "emb-sec-1", "event_type": "customer.upsert",
                  "customer": {"id": "cus_TEST_ATAC", "email": "emb.mostrador@example.com", "first_name": "X"}}
        self.assertEqual(self._post("customers/upsert", cuerpo).status_code, 200)
        self.assertFalse(partner.medusa_customer_id)
        res = self._post("ambassadors/username", {"medusa_customer_id": "cus_TEST_ATAC", "slug": "test-emb-robado"})
        self.assertEqual((res.status_code, emb.slug), (404, "test-emb-mostr"))
        # Con el correo verificado por Medusa sí se enlaza.
        duena = self.env["res.partner"].create({"name": "Emb verificada", "email": "emb.verificada@example.com"})
        self.env["suplein.embajador"].create({"partner_id": duena.id, "slug": "test-emb-verif"})
        self._post("customers/upsert", {"event_id": "emb-sec-2", "event_type": "customer.upsert", "customer": {
            "id": "cus_TEST_DUENA", "email": "emb.verificada@example.com", "email_verified": True}})
        self.assertEqual(duena.medusa_customer_id, "cus_TEST_DUENA")

    # ------------------------------------------------------------------
    def test_atribucion_por_enlace_convierte_la_visita(self):
        self._post("ambassadors/visit", {"slug": "test-emb-web", "visitor_hash": HASH})
        order, comision = self._pedir(1, ambassador_slug="test-emb-web", ambassador_visitor_hash=HASH,
                                      coupon_code="BIENVENIDO10")
        self.assertEqual((order.state, order.suplein_ambassador_id), ("sale", self.embajador))
        self.assertEqual((comision.attribution_source, comision.state, comision.commissionable_base_cop,
                          comision.commission_amount_cop), ("link", "pending", 135000, 13500))
        self.assertEqual(comision.create_uid, self.bridge_user, "Usuario técnico, sin sudo")
        visita = self.env["suplein.embajador.visita"].search([("ambassador_id", "=", self.embajador.id)])
        self.assertEqual((visita.converted, visita.sale_order_id), (True, order))

    def test_atribucion_por_codigo_y_alias(self):
        self.embajador.slug = "test-emb-cambio"
        _order, comision = self._pedir(2, coupon_code="testembweb")
        self.assertEqual((comision.ambassador_id, comision.attribution_source), (self.embajador, "coupon"))

    def test_auto_referido_web(self):
        order, comision = self._pedir(3, coupon_code="TESTEMBWEB", cliente={
            "id": "cus_TEST_EMB_ALT", "email": "otro.correo@example.com", "first_name": "X",
            "phone": "+57 399 000 8801"})
        self.assertEqual(order.state, "sale")
        self.assertFalse(comision or order.suplein_ambassador_id)
        self.assertTrue(order.message_ids.filtered(lambda m: "auto-referido" in (m.body or "")))

    def test_atribucion_invalida_nunca_rechaza_el_pedido(self):
        self.embajador.action_pausar()
        for n, extra in enumerate(({"coupon_code": "TESTEMBWEB"}, {"ambassador_slug": 123},
                                   {"ambassador_slug": "x" * 500}, {"ambassador_slug": "no-existe"},
                                   {"ambassador_slug": "test-emb-web", "ambassador_visitor_hash": {"a": 1}}), 10):
            with self.subTest(extra=extra):
                order, comision = self._pedir(n, **extra)
                self.assertEqual(order.state, "sale")
                self.assertFalse(comision)

    def test_pago_pendiente_y_luego_capturado(self):
        order, comision = self._pedir(4, coupon_code="TESTEMBWEB", payment_status="pending")
        self.assertEqual((order.state, comision.state), ("draft", "pending"))
        order2, comision2 = self._pedir(4, coupon_code="TESTEMBWEB", payment_status="captured")
        self.assertEqual((order2, comision2), (order, comision))
        self.assertEqual((order.state, comision.state, comision.attribution_source), ("sale", "pending", "coupon"))


@tagged("post_install", "-at_install")
class TestEmbajadoresPuente(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _setup_catalogo(cls)
        _setup_embajador(cls)
        cls.bodeguero = new_test_user(cls.env, login="emb_bodega", groups="base.group_user,stock.group_stock_user")
        cls.cliente = cls.env["res.partner"].create({"name": "Seguidor", "medusa_customer_id": "cus_TEST_EMB_S"})

    def _orden(self, medusa_order_id=False):
        order = self.env["sale.order"].create({
            "partner_id": self.cliente.id, "warehouse_id": self.wh_bq.id, "medusa_order_id": medusa_order_id,
            "suplein_ambassador_id": self.embajador.id,
            "order_line": [Command.create({"product_id": self.prod_a.id, "price_unit": 100000,
                                           "tax_id": [Command.clear()]})]})
        order.action_confirm()
        return order

    def _entregar(self, order):
        picking = order.picking_ids.with_user(self.bodeguero)
        for move in picking.move_ids:
            move.write({"quantity": move.product_uom_qty, "picked": True})
        picking.button_validate()
        self.assertEqual(order.suplein_ambassador_commission_id.state, "pending", "Despachado aún no es entregado")
        picking.action_suplein_marcar_entregado()

    def test_entrega_aprueba_pedido_web_y_manual(self):
        for medusa_id in ("order_TEST_EMB_W", False):
            with self.subTest(medusa_id=medusa_id):
                order = self._orden(medusa_id)
                self._entregar(order)
                comision = order.suplein_ambassador_commission_id
                self.assertEqual((order.suplein_web_status, comision.state), ("entregado", "approved"))
                self.assertTrue(comision.approved_at)
                self.assertEqual(comision.write_uid, self.bridge_user if medusa_id else self.bodeguero)

    def test_pedido_manual_no_sale_hacia_medusa(self):
        Outbox = self.env["suplein.medusa.outbox"]
        antes = Outbox.search([("event_type", "in", ("order.status.updated", "ambassador.updated"))])
        order = self._orden()
        self._entregar(order)
        order._action_cancel()
        self.env["suplein.embajador"]._cron_publicar_medusa()
        self.assertEqual(Outbox.search([("event_type", "in", ("order.status.updated", "ambassador.updated"))]), antes)
        self.assertFalse(Outbox.search([("payload_json", "ilike", order.name)]))

    def test_compras_del_mes_solo_web_aprobadas_y_una_vez(self):
        Mes = self.env["suplein.embajador.mes"]
        actual, anterior = (Mes.create({"ambassador_id": self.embajador.id, "period_key": p})
                            for p in (periodo_colombia(), "2020-01"))
        vendedor = new_test_user(self.env, login="emb_vend_mes", groups="sales_team.group_sale_salesman")

        def conteos(mes):
            self.env.invalidate_all()
            # Mismo resultado para el equipo, un vendedor que no ve esos pedidos y el usuario técnico.
            vistas = {(m.orders_count, m.pending_orders_count, m.score_percent)
                      for m in (mes, mes.with_user(vendedor), mes.with_user(self.bridge_user))}
            self.assertEqual(len(vistas), 1, vistas)
            return vistas.pop()

        manual = self._orden()
        self._entregar(manual)
        self.assertEqual(manual.suplein_ambassador_commission_id.state, "approved")
        self.assertEqual(conteos(actual), (0, 0, 0.0), "Un pedido manual no suma")

        order = self._orden("order_TEST_EMB_MES")
        order.user_id = self.env.ref("base.user_admin")
        comision = order.suplein_ambassador_commission_id
        self.assertEqual(conteos(actual), (0, 1, 0.0))
        self._entregar(order)
        self.assertEqual(conteos(actual), (1, 0, 22.2))
        comision.state = "paid"
        self.assertEqual(conteos(actual), (1, 0, 22.2))
        # Manda la fecha de aprobación, con el límite en hora de Colombia.
        inicio, fin = rango_utc("2020-01")
        for fecha, esperado in ((inicio, 1), (fin - timedelta(seconds=1), 1), (fin, 0),
                                (inicio - timedelta(seconds=1), 0)):
            comision.approved_at = fecha
            self.assertEqual((conteos(anterior)[0], conteos(actual)[0]), (esperado, 0), fecha)
        comision.approved_at = False
        self.assertEqual((conteos(anterior)[0], conteos(actual)[0]), (0, 1), "Sin aprobación: fecha de creación")
        comision.state = "rejected"
        self.assertEqual(conteos(actual), (0, 0, 0.0))

    def test_constancia_minimo_privilegio(self):
        mes = self.env["suplein.embajador.mes"].create({"ambassador_id": self.embajador.id})
        sin_enlace = self.env["suplein.embajador"].create({
            "partner_id": self.env["res.partner"].create({"name": "Sin web"}).id, "slug": "test-emb-mesweb"})
        ajeno = self.env["suplein.embajador.mes"].create({"ambassador_id": sin_enlace.id})
        tecnico = self.env["suplein.embajador.mes"].with_user(self.bridge_user)
        self.assertEqual(tecnico.search([("id", "in", (mes | ajeno).ids)]).ids, mes.ids)
        for operacion in (lambda: tecnico.browse(mes.id).write({"stories_count": 9}),
                          lambda: tecnico.browse(mes.id).unlink(),
                          lambda: tecnico.create({"ambassador_id": self.embajador.id, "period_key": "2020-01"}),
                          lambda: self.env["suplein.embajador.actividad"].with_user(self.bridge_user).search([])):
            with self.assertRaises(AccessError):
                operacion()

    def test_evento_ambassador_updated(self):
        evento = _eventos(self.env, self.embajador)
        self.assertEqual(evento.dedupe_key, "ambassador:%s:r1" % self.embajador.id)
        self.assertEqual(evento.create_uid, self.bridge_user)
        self.assertEqual(json.loads(evento.payload_json), {
            "ambassador_id": self.embajador.id, "medusa_customer_id": "cus_TEST_EMB",
            "email": "emb.web.test@example.com", "slug": "test-emb-web", "previous_slugs": [],
            "coupon_code": "TESTEMBWEB", "previous_coupon_codes": [], "display_name": "@test-emb-web",
            "state": "active", "commission_rate": 10.0, "discount_percent": 10.0, "revision": 1})
        for revision, vals in enumerate(({"commission_rate": 12}, {"discount_percent": 5},
                                         {"display_name_public": "Test"}, {"coupon_code": "TESTOTRO"},
                                         {"slug": "test-emb-slug"}), 2):
            self.embajador.write(vals)
            self.assertEqual(json.loads(_eventos(self.env, self.embajador)[-1].payload_json)["revision"], revision)
        self.embajador.write({"notes": "interna", "commission_rate": 12})
        eventos = _eventos(self.env, self.embajador)
        self.assertEqual(len(eventos), 6, "Sin cambios publicados no hay evento")
        self.assertEqual(eventos.mapped("state"), ["descartado"] * 5 + ["pendiente"])
        self.assertNotIn("interna", eventos[-1].payload_json)
        self.embajador.action_pausar()
        self.assertEqual(json.loads(_eventos(self.env, self.embajador)[-1].payload_json)["state"], "paused")
        self.embajador.action_reenviar_medusa()
        self.assertEqual(len(_eventos(self.env, self.embajador)), 8)

    def test_cron_publica_alias_vencido(self):
        self.embajador.slug = "test-emb-slug"
        n = len(_eventos(self.env, self.embajador))
        self.env["suplein.embajador"]._cron_publicar_medusa()
        self.assertEqual(len(_eventos(self.env, self.embajador)), n)
        self.embajador.alias_ids.expires_at = fields.Datetime.now() - timedelta(minutes=1)
        self.env["suplein.embajador"]._cron_publicar_medusa()
        ultimo = json.loads(_eventos(self.env, self.embajador)[-1].payload_json)
        self.assertEqual((ultimo["previous_slugs"], ultimo["previous_coupon_codes"]), ([], []))

    def test_minimo_privilegio_del_usuario_tecnico(self):
        manual = self._orden().suplein_ambassador_commission_id
        web = self._orden("order_TEST_EMB_ACL").suplein_ambassador_commission_id
        Comision = self.env["suplein.embajador.comision"].with_user(self.bridge_user)
        self.assertEqual(Comision.search([("ambassador_id", "=", self.embajador.id)]).ids, web.ids)
        with self.assertRaises(AccessError):
            manual.with_user(self.bridge_user).write({"state": "approved"})
        sin_enlace = self.env["suplein.embajador"].create({
            "partner_id": self.env["res.partner"].create({"name": "Sin web"}).id, "slug": "test-emb-sinweb"})
        with self.assertRaises(AccessError):
            sin_enlace.with_user(self.bridge_user).write({"notes": "x"})
        for registro in (web, self.embajador):
            with self.assertRaises(AccessError):
                registro.with_user(self.bridge_user).unlink()
        for modelo in ("suplein.embajador.liquidacion",):
            with self.assertRaises(AccessError):
                self.env[modelo].with_user(self.bridge_user).search([])
        with self.assertRaises(AccessError):
            self.embajador.with_user(self.bridge_user).read(["payout_details"])
        # Un embajador sin cuenta web igual se publica (con medusa_customer_id nulo).
        sin_enlace.action_aprobar()
        self.assertIsNone(json.loads(_eventos(self.env, sin_enlace).payload_json)["medusa_customer_id"])
