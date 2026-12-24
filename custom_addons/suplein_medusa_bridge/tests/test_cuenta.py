# -*- coding: utf-8 -*-
"""Fase 2A: cumpleaños, enlace por teléfono con OTP, historial de pedidos, misiones, referidos y
regalo de cumpleaños. Datos sintéticos (example.com, celulares 399…); todo se revierte."""
import json
import os
import re
import time
from datetime import date, timedelta
from unittest.mock import patch

from psycopg2 import IntegrityError

from odoo import Command, fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import Form, HttpCase, TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger

from odoo.addons.suplein_medusa_bridge import bridge_security as bs
from odoo.addons.suplein_medusa_bridge.customer_payload import celular_colombia
from odoo.addons.suplein_medusa_bridge.models.suplein_puntos_mision_log import PARAMETRO, VALORES_DEFECTO

from .test_orders import _setup_catalogo

SECRET = "cuenta-secret-" + "c" * 40
BASE = "/suplein/medusa/v1/"
RUTAS = ("customers/phone-lookup", "customers/phone-link", "customers/orders-history",
         "customers/referral/apply", "missions/status", "missions/claim")
CEL = "3990002001"


class CuentaMixin:
    """Datos y atajos compartidos por las pruebas HTTP y de modelo."""

    @classmethod
    def _setup_cuenta(cls):
        _setup_catalogo(cls)
        ICP = cls.env["ir.config_parameter"]
        for nombre, valor in VALORES_DEFECTO.items():
            ICP.set_param(PARAMETRO + nombre, valor)
        cls.Partner = cls.env["res.partner"].with_context(active_test=False)
        cls.Log = cls.env["suplein.puntos.mision.log"]
        cls.Mov = cls.env["suplein.puntos.movimiento"]
        cls.Outbox = cls.env["suplein.medusa.outbox"]

    def _partner(self, nombre, medusa_id=False, **vals):
        return self.Partner.create(dict(vals, name=nombre, medusa_customer_id=medusa_id))

    def _puntos(self, partner, puntos):
        return self.Mov.create({"partner_id": partner.id, "tipo": "ajuste", "puntos": puntos, "motivo": "Saldo test"})

    def _orden(self, partner, medusa_order_id=False, confirmar=True, **vals):
        order = self.env["sale.order"].create(dict({
            "partner_id": partner.id, "warehouse_id": self.wh_bq.id, "medusa_order_id": medusa_order_id,
            "order_line": [Command.create({"product_id": self.prod_a.id, "product_uom_qty": 1,
                                           "price_unit": 90000, "tax_id": [Command.clear()]})]}, **vals))
        if confirmar:
            order.action_confirm()
        return order

    def _entregar(self, order):
        for picking in order.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing"):
            picking.action_assign()
            for move in picking.move_ids:
                move.write({"quantity": move.product_uom_qty, "picked": True})
            picking.button_validate()
            picking.action_suplein_marcar_entregado()
        self.assertEqual(order.suplein_web_status, "entregado")

    def _logs(self, partner, tipo=None):
        return self.Log.search([("partner_id", "in", partner.ids)] + ([("mission_type", "=", tipo)] if tipo else []))

    def _estados(self, medusa_id):
        return self.Outbox.search([("event_type", "=", "customer.state.updated"),
                                   ("dedupe_key", "=like", "customer:%s:r%%" % medusa_id)], order="id")


class CuentaHttp(CuentaMixin, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_cuenta()

    def setUp(self):
        super().setUp()
        env_patch = patch.dict(os.environ, {bs.ENV_WEBHOOK_SECRET: SECRET})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _post(self, ruta, cuerpo, secret=SECRET, ts=None):
        body = json.dumps(cuerpo).encode()
        ts = ts or int(time.time())
        return self.url_open(BASE + ruta, data=body, timeout=60, headers={
            "Content-Type": "application/json", bs.HEADER_TIMESTAMP: str(ts),
            bs.HEADER_SIGNATURE: bs.compute_signature(secret, ts, body)})

    def _api(self, ruta, **cuerpo):
        res = self._post(ruta, cuerpo)
        return res.status_code, res.json()


@tagged("post_install", "-at_install")
class TestTelefono(CuentaHttp):

    def _consultar(self, medusa_id, phone=CEL):
        res = self._post("customers/phone-lookup", {"medusa_customer_id": medusa_id, "phone": phone})
        self.assertEqual(res.status_code, 200, res.text)
        return res

    def _enlazar(self, medusa_id, phone=CEL, otp=True, **extra):
        return self._api("customers/phone-link", medusa_customer_id=medusa_id, phone=phone, otp_verified=otp, **extra)

    # ------------------------------------------------------------------
    def test_firma_ventana_y_cuerpos_invalidos(self):
        for ruta in RUTAS:
            with self.subTest(ruta=ruta):
                self.assertEqual(self._post(ruta, {}, secret="otro-" + "q" * 40).status_code, 401)
                self.assertEqual(self._post(ruta, {}, ts=int(time.time()) - 301).status_code, 401)
                self.assertEqual(self._post(ruta, {}).status_code, 400)
                self.assertEqual(self._post(ruta, []).status_code, 400)
                self.assertEqual(self._post(ruta, {"medusa_customer_id": "no válido"}).status_code, 400)
                grande = {"medusa_customer_id": "cus_X", "x": "x" * (64 * 1024)}
                self.assertEqual(self._post(ruta, grande).status_code, 413)
        for otp in (None, "true", 1):
            self.assertEqual(self._enlazar("cus_TEST_CTA", otp=otp), (400, {"ok": False, "error": "invalid_payload"}))

    def test_celular_colombiano(self):
        for valor in ("3990002001", "+57 399 000 2001", "57-399-000-2001", "0057 3990002001", "(399) 000 2001"):
            self.assertEqual(celular_colombia(valor), CEL, valor)
        for valor in (None, "", 3990002001, "+1 399 000 2001", "6053990002", "399000200", "39900020011"):
            self.assertEqual(celular_colombia(valor), "", valor)
        for ruta, extra in (("customers/phone-lookup", {}), ("customers/phone-link", {"otp_verified": True})):
            for malo in ("6051234567", "+1 399 000 2001", None, 5):
                self.assertEqual(self._api(ruta, medusa_customer_id="cus_TEST_CTA", phone=malo, **extra),
                                 (400, {"ok": False, "error": "invalid_phone"}))

    def test_lookup_cinco_estados_sin_datos_personales(self):
        web = self._partner("Web Secreta", "cus_TEST_L1", email="web.l1@example.com")
        self.assertEqual(self._consultar("cus_TEST_L1").json(),
                         {"ok": True, "status": "not_found", "requires_otp": False})
        historico = self._partner("Nombre Secreto", mobile="+57 399 000 2001", email="secreto@example.com",
                                  street="Calle Secreta 1", city="Soledad")
        self._puntos(historico, 7777)
        otra = self._partner("Otra Secreta", phone="399 000 2002", email="otra@example.com")
        otra.medusa_customer_id = "cus_TEST_L2"
        res = self._consultar("cus_TEST_L1")
        self.assertEqual(res.json(), {"ok": True, "status": "match_unlinked", "requires_otp": True})
        res_otro = self._consultar("cus_TEST_L1", "3990002002")
        self.assertEqual(res_otro.json(), {"ok": True, "status": "conflict_linked_other", "requires_otp": False})
        self.assertEqual(self._consultar("cus_TEST_L2", "3990002002").json(),
                         {"ok": True, "status": "already_linked_self", "requires_otp": False, "phone_verified": False})
        self._partner("Duplicada Secreta", phone=CEL)
        antes = self.Partner.search_count([])
        res_dup = self._consultar("cus_TEST_L1")
        self.assertEqual(res_dup.json(), {"ok": True, "status": "ambiguous", "requires_otp": False})
        for texto in (res.text, res_otro.text, res_dup.text):
            for dato in ("Secret", "secret", "otra@", "Calle", "Soledad", "7777", str(historico.id), CEL):
                self.assertNotIn(dato, texto)
        self.assertEqual(self.Partner.search_count([]), antes, "Consultar no escribe")
        self.assertFalse(historico.medusa_customer_id or web.phone)

    def test_lookup_casos_de_borde(self):
        historico = self._partner("Histórico", mobile=CEL)
        # Medusa guardó el número en la cuenta recién creada: no compite con el histórico.
        web = self._partner("Web", "cus_TEST_B1", phone=CEL)
        self.assertEqual(self._consultar("cus_TEST_B1").json()["status"], "match_unlinked")
        # Con historial propio, dos fichas con el mismo número son ambiguas.
        self._orden(web, confirmar=False)
        self.assertEqual(self._consultar("cus_TEST_B1").json()["status"], "ambiguous")
        web.phone = False
        # Una dirección del mismo contacto no cuenta aparte; una suelta de otra entidad no se enlaza.
        self.Partner.create({"name": "Dirección", "type": "delivery", "parent_id": historico.id, "phone": CEL})
        self.assertEqual(self._consultar("cus_TEST_B2").json()["status"], "match_unlinked")
        empresa = self._partner("Empresa", is_company=True)
        self.Partner.create({"name": "Destinatario", "type": "delivery", "parent_id": empresa.id,
                             "phone": "3990002009"})
        self.assertEqual(self._consultar("cus_TEST_B2", "3990002009").json()["status"], "ambiguous")
        # Mismo final en otro país y contactos archivados: no son ese cliente.
        self._partner("Extranjero", phone="+1 399 000 2010")
        self._partner("Archivado", phone="3990002011", active=False)
        for numero in ("3990002010", "3990002011"):
            self.assertEqual(self._consultar("cus_TEST_B2", numero).json()["status"], "not_found")

    # ------------------------------------------------------------------
    def test_link_numero_nuevo(self):
        status, cuerpo = self._enlazar("cus_TEST_N1", otp=False, email="N1@example.com", name="Nueva Cuenta")
        self.assertEqual(status, 200)
        partner = self.Partner.search([("medusa_customer_id", "=", "cus_TEST_N1")])
        self.assertEqual((partner.name, partner.email, partner.phone), ("Nueva Cuenta", "n1@example.com", CEL))
        self.assertEqual(partner.create_uid, self.bridge_user)
        self.assertEqual(cuerpo, {
            "ok": True, "linked": True, "merged_from_provisional": False, "phone_verified": False,
            "points_balance": 0, "is_premium": False, "premium_until": None,
            "profile": {"name": "Nueva Cuenta", "phone": CEL, "street": None, "street2": None, "city": None,
                        "state_name": None, "birthday": None}})
        status, cuerpo = self._enlazar("cus_TEST_N1")
        self.assertEqual((status, cuerpo["phone_verified"], cuerpo["merged_from_provisional"]), (200, True, False))
        self.assertTrue(partner.suplein_phone_verified and partner.suplein_phone_verified_at)
        self.assertTrue(self._consultar("cus_TEST_N1").json()["phone_verified"])
        self.assertEqual(self._enlazar("cus_TEST_N2", "3990002012")[0], 200, "Sin nombre ni correo también crea")
        # Cambiar a otro número sin OTP: deja de estar verificado.
        status, cuerpo = self._enlazar("cus_TEST_N1", "3990002013", otp=False)
        self.assertEqual((status, cuerpo["phone_verified"], partner.phone), (200, False, "3990002013"))

    def test_verificacion_se_pierde_al_cambiar_el_celular(self):
        partner = self._partner("Verificada", "cus_TEST_V1", phone=CEL, suplein_phone_verified=True,
                                suplein_phone_verified_at=fields.Datetime.now())
        partner.phone = "+57 399 000 2001"
        self.assertTrue(partner.suplein_phone_verified, "Mismo número con otro formato")
        res = self._post("customers/upsert", {"event_id": "cta-v1", "event_type": "customer.upsert", "customer": {
            "id": "cus_TEST_V1", "first_name": "Verificada", "phone": "3990002014"}})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual((partner.phone, partner.suplein_phone_verified, partner.suplein_phone_verified_at),
                         ("3990002014", False, False))

    def test_link_historico_exige_otp(self):
        historico = self._partner("Histórico", mobile=CEL)
        self.assertEqual(self._enlazar("cus_TEST_O1", otp=False), (403, {"ok": False, "error": "otp_required"}))
        self.assertFalse(historico.medusa_customer_id)
        self.assertFalse(self.Partner.search([("medusa_customer_id", "=", "cus_TEST_O1")]))

    def test_link_transfiere_del_provisional_al_historico(self):
        historico = self._partner("Cliente WhatsApp", mobile="+57 399 000 2001", suplein_es_premium=True)
        historico.write({"suplein_premium_desde": "2026-01-01", "suplein_premium_hasta": "2099-12-31"})
        orden = self._orden(historico)
        saldo = historico.suplein_puntos_saldo
        self.assertGreater(saldo, 0)
        movimientos = historico.suplein_puntos_movimiento_ids
        foto_orden = orden.read(["partner_id", "state", "amount_total", "write_date"])
        provisional = self._partner("Registro Web", "cus_TEST_T1", phone=CEL, email="T1@example.com",
                                    street="Calle 1 # 2-3", city="Barranquilla", suplein_birthday="1990-05-20")
        codigo = provisional._suplein_asegurar_codigo_referido()
        amigo = self._partner("Amigo", "cus_TEST_T2", suplein_referred_by_id=provisional.id)
        revision = json.loads(self._estados("cus_TEST_T1")[-1].payload_json)["revision"]

        status, cuerpo = self._enlazar("cus_TEST_T1", name="No Sobrescribe")
        self.assertEqual(status, 200, cuerpo)
        esperado = saldo + 2000                      # + misión de perfil: teléfono, dirección y cumpleaños
        self.assertEqual(cuerpo, {
            "ok": True, "linked": True, "merged_from_provisional": True, "phone_verified": True,
            "points_balance": esperado, "is_premium": True, "premium_until": "2099-12-31",
            "profile": {"name": "Cliente WhatsApp", "phone": "+57 399 000 2001", "street": "Calle 1 # 2-3",
                        "street2": None, "city": "Barranquilla", "state_name": None, "birthday": "1990-05-20"}})
        self.assertEqual(historico.medusa_customer_id, "cus_TEST_T1")
        self.assertEqual((historico.email, historico.name), ("t1@example.com", "Cliente WhatsApp"))
        self.assertEqual((provisional.medusa_customer_id, provisional.active), (False, False))
        self.assertTrue(provisional.message_ids.filtered(lambda m: "id %s" % historico.id in (m.body or "")))
        self.assertEqual((historico.suplein_referral_code, amigo.suplein_referred_by_id), (codigo, historico))
        self.assertLessEqual(movimientos, historico.suplein_puntos_movimiento_ids)
        self.assertEqual(historico.suplein_puntos_saldo, esperado)
        self.assertEqual(orden.read(["partner_id", "state", "amount_total", "write_date"]), foto_orden)
        # Medusa recibe el estado del histórico con una revisión mayor que la última del provisional.
        estados = self._estados("cus_TEST_T1")
        ultimo = json.loads(estados[-1].payload_json)
        self.assertEqual((ultimo["points_balance"], ultimo["is_premium"]), (esperado, True))
        self.assertGreater(ultimo["revision"], revision)
        self.assertEqual(estados[-1].state, "pendiente")
        self.assertEqual(self._consultar("cus_TEST_T1").json()["status"], "already_linked_self")
        self.assertEqual(self._enlazar("cus_TEST_T1")[1]["points_balance"], esperado, "Repetir no paga otra vez")

    def test_link_historico_sin_cambios_tambien_avisa_a_medusa(self):
        """Histórico y provisional con el mismo estado (0 puntos): igual sale una revisión nueva."""
        historico = self._partner("Histórico", mobile=CEL, email="original@example.com")
        self._partner("Web", "cus_TEST_T3", phone=CEL, email="web.t3@example.com")
        self._estados("cus_TEST_T3").write({"state": "enviado"})
        self.assertEqual(self._enlazar("cus_TEST_T3")[0], 200)
        self.assertEqual(historico.email, "original@example.com", "El correo existente se conserva")
        nuevo = self._estados("cus_TEST_T3")[-1]
        self.assertEqual((nuevo.state, json.loads(nuevo.payload_json)["revision"]), ("pendiente", 2))

    def test_link_no_fusiona_si_ambos_tienen_historial(self):
        historico = self._partner("Histórico", mobile=CEL)
        self._puntos(historico, 4000)

        def con_puntos(p):
            self._puntos(p, 500)

        def con_embajador(p):
            self.env["suplein.embajador"].create({"partner_id": p.id, "slug": "test-cta-emb"})
        casos = {
            "PUNTOS": con_puntos,
            "PEDIDO": lambda p: self._orden(p, confirmar=False),
            "PREMIUM": lambda p: p.write({"suplein_es_premium": True}),
            "EMB": con_embajador,
        }
        for nombre, preparar in casos.items():
            with self.subTest(caso=nombre):
                medusa_id = "cus_TEST_M_%s" % nombre
                web = self._partner("Web %s" % nombre, medusa_id, email="m.%s@example.com" % nombre.lower())
                preparar(web)
                for intento in (1, 2):
                    self.assertEqual(self._enlazar(medusa_id), (409, {"ok": False, "error": "manual_review_required"}))
                    evento = self.env["suplein.medusa.evento"].search(
                        [("event_id", "=", "phone-link:%s:%s" % (medusa_id, historico.id))])
                    self.assertEqual((evento.state, evento.attempts), ("revision", intento))
                self.assertIn("id %s" % historico.id, evento.error_summary)
                for dato in (CEL, "@", "Web %s" % nombre, "Histórico"):
                    self.assertNotIn(dato, evento.error_summary)
                self.assertTrue(web.active)
                self.assertEqual(web.medusa_customer_id, medusa_id)
        self.assertEqual((historico.medusa_customer_id, historico.suplein_puntos_saldo), (False, 4000))

    def test_link_conflictos(self):
        self._partner("Otra cuenta", "cus_TEST_C1", phone=CEL)
        self.assertEqual(self._enlazar("cus_TEST_C2"), (409, {"ok": False, "error": "phone_already_linked"}))
        self._partner("Doble A", phone="3990002015")
        self._partner("Doble B", mobile="3990002015")
        self.assertEqual(self._enlazar("cus_TEST_C2", "3990002015"), (409, {"ok": False, "error": "phone_ambiguous"}))
        self.assertFalse(self.Partner.search([("medusa_customer_id", "=", "cus_TEST_C2")]))
        self._partner("Web archivada", "cus_TEST_C3", active=False)
        self.assertEqual(self._enlazar("cus_TEST_C3", "3990002016")[1]["error"], "manual_review_required")

    # ------------------------------------------------------------------
    def test_upsert_con_cumpleanos(self):
        def upsert(evento, **cliente):
            return self._post("customers/upsert", {"event_id": evento, "event_type": "customer.upsert",
                                                   "customer": dict({"id": "cus_TEST_U1", "first_name": "U"}, **cliente)})
        manana = (date.today() + timedelta(days=2)).isoformat()
        for n, malo in enumerate(("20/05/1990", "1990-02-30", "1850-01-01", manana, 19900520, "1990-5-2")):
            self.assertEqual(upsert("cta-u-malo-%s" % n, birthday=malo).status_code, 400, malo)
        self.assertEqual(upsert("cta-u1", birthday="1990-05-20").status_code, 200)
        partner = self.Partner.search([("medusa_customer_id", "=", "cus_TEST_U1")])
        self.assertEqual(partner.suplein_birthday, date(1990, 5, 20))
        self.assertEqual(upsert("cta-u2").status_code, 200)
        self.assertEqual(partner.suplein_birthday, date(1990, 5, 20), "Lo no enviado no se borra")
        self.assertEqual(upsert("cta-u3", birthday="1991-06-21").status_code, 200)
        self.assertEqual(partner.suplein_birthday, date(1991, 6, 21))
        with self.assertRaises(ValidationError):
            partner.suplein_birthday = "2999-01-01"
        # Por correo: solo completa lo vacío.
        libre = self._partner("Mostrador", email="u2@example.com", suplein_birthday="1980-01-01")
        self.assertEqual(upsert("cta-u4", id="cus_TEST_U2", email="u2@example.com",
                                birthday="1999-09-09").status_code, 200)
        self.assertEqual((libre.medusa_customer_id, libre.suplein_birthday), ("cus_TEST_U2", date(1980, 1, 1)))

    def test_correo_sin_verificar_no_abre_el_historial_de_compras(self):
        """Un cliente con pedidos pero sin saldo tampoco se enlaza por correo sin verificar."""
        cliente = self._partner("Con pedidos", email="pedidos.cta@example.com")
        self._orden(cliente, confirmar=False).action_cancel()
        res = self._post("customers/upsert", {"event_id": "cta-sec", "event_type": "customer.upsert", "customer": {
            "id": "cus_TEST_S1", "email": "pedidos.cta@example.com", "first_name": "Curioso"}})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertFalse(cliente.medusa_customer_id)
        self.assertEqual(self._api("customers/orders-history", medusa_customer_id="cus_TEST_S1"),
                         (200, {"ok": True, "orders": []}))


@tagged("post_install", "-at_install")
class TestHistorial(CuentaHttp):

    def _historial(self, medusa_id="cus_TEST_H1", **extra):
        res = self._post("customers/orders-history", dict(extra, medusa_customer_id=medusa_id))
        self.assertEqual(res.status_code, 200, res.text)
        return res

    def test_pedidos_web_y_manuales(self):
        self.prod_a.standard_price = 61234
        cliente = self._partner("Cliente Historial", "cus_TEST_H1", email="h1@example.com")
        self._puntos(cliente, 50000)
        ajeno = self._orden(self._partner("Ajeno", "cus_TEST_H2"), date_order="2026-06-01 10:00:00")

        descuento = self.env["sale.order"]._suplein_producto_descuento()
        manual = self._orden(cliente, confirmar=False, note="<p>Nota interna test</p>")
        manual._suplein_puntos_canjear(10000)                         # $6.000
        self.assertIn(descuento, manual.order_line.product_id)
        manual.write({"order_line": [
            Command.create({"product_id": self.envio.id, "price_unit": 8000, "tax_id": [Command.clear()]}),
            Command.create({"display_type": "line_note", "name": "Nota de línea test"})]})
        manual.action_confirm()
        self._entregar(manual)
        manual.picking_ids.write({"suplein_transportadora": "Coordinadora", "suplein_numero_guia": "CO-9"})
        web = self._orden(cliente, "order_TEST_H1", medusa_display_id="1077")
        cancelada = self._orden(cliente, confirmar=False)
        cancelada.action_cancel()
        self._orden(cliente, confirmar=False)                         # borrador: no aparece
        migrada = self._orden(cliente, confirmar=False, client_order_ref="S90001", name="S90001",
                              order_line=[Command.create({"product_id": self.prod_b.id, "product_uom_qty": 2,
                                                          "price_unit": 50000, "tax_id": [Command.clear()]})])
        migrada.write({"state": "sale", "locked": True})              # como el importador: sin despacho
        migrada.picking_ids.unlink()
        for order, fecha in ((migrada, "2026-05-01"), (manual, "2026-07-01"), (web, "2026-09-01"),
                             (cancelada, "2026-08-01")):
            order.date_order = "%s 15:00:00" % fecha

        ordenes_out = self.Outbox.search([("event_type", "=like", "order.%")])
        total_out = self.Outbox.search_count([])
        fotos = (manual | migrada | web).read(["write_date", "state", "amount_total"])
        res = self._historial()
        orders = res.json()["orders"]
        self.assertEqual([(o["order_ref"], o["source"], o["status"]) for o in orders], [
            (web.name, "web", "packing"), (cancelada.name, "store", "cancelled"),
            (manual.name, "store", "delivered"), ("S90001", "store", "delivered")])
        self.assertEqual((orders[0]["medusa_order_id"], orders[0]["medusa_display_id"]), ("order_TEST_H1", "1077"))
        self.assertEqual(orders[2], {
            "order_ref": manual.name, "medusa_order_id": None, "medusa_display_id": None, "source": "store",
            "date_order": "2026-07-01T15:00:00Z", "status": "delivered", "total_cop": 92000,
            "carrier": "Coordinadora", "tracking_number": "CO-9",
            "delivered_at": manual.picking_ids.suplein_entregado_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "items": [{"sku": "TEST-BR-ORD-A", "name": "Whey test pedidos", "qty": 1, "unit_price_cop": 90000}]})
        self.assertEqual((orders[3]["items"], orders[3]["total_cop"], orders[3]["delivered_at"]), (
            [{"sku": "TEST-BR-ORD-B", "name": "Creatina test pedidos", "qty": 2, "unit_price_cop": 50000}], 100000, None))
        for dato in ("61234", "margin", "cost", "interna", "Nota de", "h1@example.com", ajeno.name, "Cliente Historial"):
            self.assertNotIn(dato, res.text)

        # Solo lectura: ni un evento nuevo ni un pedido tocado.
        self.assertEqual(self.Outbox.search([("event_type", "=like", "order.%")]), ordenes_out)
        self.assertEqual(self.Outbox.search_count([]), total_out)
        self.assertFalse(self.Outbox.search([("payload_json", "ilike", '"odoo_order":"%s"' % manual.name)]))
        self.assertEqual((manual | migrada | web).read(["write_date", "state", "amount_total"]), fotos)
        self.assertFalse(manual._suplein_es_pedido_medusa())

        self.assertEqual([o["order_ref"] for o in self._historial(limit=2).json()["orders"]],
                         [web.name, cancelada.name])
        self.assertEqual(self._historial("cus_NADIE").json(), {"ok": True, "orders": []})
        self.assertEqual(len(self._historial(limit=500).json()["orders"]), 4)
        for malo in (0, -1, "5", True, 2.5):
            self.assertEqual(self._api("customers/orders-history", medusa_customer_id="cus_TEST_H1", limit=malo)[0], 400)

    def test_limite_por_defecto_y_maximo(self):
        cliente = self._partner("Muchos pedidos", "cus_TEST_H3")
        self.env["sale.order"].create([{"partner_id": cliente.id, "state": "cancel"} for _i in range(55)])
        self.assertEqual(len(self._historial("cus_TEST_H3").json()["orders"]), 20)
        self.assertEqual(len(self._historial("cus_TEST_H3", limit=51).json()["orders"]), 50)

    def test_el_puente_sigue_sin_ver_pedidos_manuales(self):
        cliente = self._partner("Aislado", "cus_TEST_H4")
        manual = self._orden(cliente)
        Order = self.env["sale.order"].with_user(self.bridge_user)
        self.assertFalse(Order.search([("id", "=", manual.id)]))
        with self.assertRaises(AccessError):
            manual.with_user(self.bridge_user).write({"note": "x"})


@tagged("post_install", "-at_install")
class TestMisiones(CuentaHttp):

    def setUp(self):
        super().setUp()
        self.cliente = self._partner("Cliente Misiones", "cus_TEST_MI", phone=CEL)

    def _estado(self, medusa_id="cus_TEST_MI"):
        status, cuerpo = self._api("missions/status", medusa_customer_id=medusa_id)
        self.assertEqual(status, 200, cuerpo)
        cuerpo["missions"] = {m["id"]: m for m in cuerpo["missions"]}
        return cuerpo

    def _reclamar(self, mission_id, medusa_id="cus_TEST_MI", **extra):
        return self._api("missions/claim", medusa_customer_id=medusa_id, mission_id=mission_id, **extra)

    def test_estado_inicial(self):
        cuerpo = self._estado()
        misiones = cuerpo.pop("missions")
        codigo = cuerpo.pop("referral_code")
        self.assertRegex(codigo, r"^SUP-[A-HJKMNP-Z2-9]{6}$")
        self.assertEqual(cuerpo, {
            "ok": True, "points_balance": 0, "phone_verified": False, "birthday": None, "has_address": False,
            "has_delivered_order": False, "is_active_ambassador": False,
            "referral_stats": {"completed": 0, "pending": 0, "total_points_earned": 0}})
        self.assertEqual({k: (m["points"], m["status"], m["lock_reason"]) for k, m in misiones.items()}, {
            "profile_complete": (2000, "locked", "profile_incomplete"),
            "wa_channel": (1000, "locked", "phone_not_verified"),
            "ig_follow": (1000, "locked", "phone_not_verified"),
            "google_review": (1500, "locked", "delivered_order_required"),
            "referral": (5000, "available", None),
            "birthday": (3000, "locked", "birthday_required")})
        self.assertEqual({k: m["action_url"] for k, m in misiones.items() if m["action_url"]}, {
            "wa_channel": "https://whatsapp.com/channel/0029Vb6w6292phHN7U3HZ81G",
            "ig_follow": "https://www.instagram.com/suplein.co/",
            "google_review": "https://g.page/r/CaoW8AIPLj41EBM/review"})
        self.assertEqual([k for k, m in misiones.items() if m["requires_secret_code"]], ["wa_channel"])
        self.assertEqual(self._estado()["referral_code"], codigo, "El código no cambia")
        self.assertEqual(self.cliente.suplein_referral_code, codigo)
        self.assertEqual(self._api("missions/status", medusa_customer_id="cus_NADIE"),
                         (404, {"ok": False, "error": "customer_not_found"}))

    def test_perfil_completo_exige_los_tres_datos(self):
        completo = {"suplein_phone_verified": True, "street": "Calle 1", "city": "Soledad",
                    "suplein_birthday": "1990-05-20"}
        vacio = {"suplein_phone_verified": False, "street": False, "city": False, "suplein_birthday": False}
        for campo, faltante in (("suplein_phone_verified", "phone_verified"), ("street", "address"),
                                ("city", "address"), ("suplein_birthday", "birthday")):
            with self.subTest(sin=campo):
                self.cliente.write(dict(completo, **{campo: vacio[campo]}))
                self.assertEqual(self._reclamar("profile_complete"), (
                    400, {"ok": False, "error": "profile_incomplete", "missing": [faltante]}))
        self.cliente.write(completo)
        self.assertEqual(self._estado()["missions"]["profile_complete"]["status"], "available")
        self.assertEqual(self._reclamar("profile_complete"), (200, {
            "ok": True, "mission_id": "profile_complete", "status": "claimed", "points_awarded": 2000,
            "points_balance": 2000}))
        premio = self._logs(self.cliente)
        self.assertEqual((premio.mission_key, premio.points_awarded, premio.create_uid),
                         ("profile_complete", 2000, self.bridge_user))
        self.assertEqual((premio.movimiento_id.tipo, premio.movimiento_id.puntos, premio.movimiento_id.partner_id),
                         ("ajuste", 2000, self.cliente))
        self.assertEqual(json.loads(self._estados("cus_TEST_MI")[-1].payload_json)["points_balance"], 2000)
        self.assertEqual(self._estado()["missions"]["profile_complete"]["status"], "claimed")

    def test_canal_de_whatsapp(self):
        self.assertEqual(self._reclamar("wa_channel", secret_code="CANALSUPLEIN"),
                         (400, {"ok": False, "error": "phone_not_verified"}), "Ni con el código correcto")
        self.cliente.suplein_phone_verified = True
        self.assertEqual(self._estado()["missions"]["wa_channel"]["status"], "available")
        for malo in ({}, {"secret_code": ""}, {"secret_code": "OTRO"}):
            self.assertEqual(self._reclamar("wa_channel", **malo),
                             (400, {"ok": False, "error": "invalid_channel_code"}))
        self.assertFalse(self._logs(self.cliente))
        status, cuerpo = self._reclamar("wa_channel", secret_code=" canal  Suplein ")
        self.assertEqual((status, cuerpo["points_balance"]), (200, 1000))
        # Sin doble cobro, con o sin código correcto.
        for codigo in ("CANALSUPLEIN", "OTRO"):
            self.assertEqual(self._reclamar("wa_channel", secret_code=codigo),
                             (409, {"ok": False, "error": "already_claimed"}))
        self.assertEqual(self.cliente.suplein_puntos_saldo, 1000)

    def test_instagram_exige_telefono_verificado(self):
        self.assertEqual(self._reclamar("ig_follow"), (400, {"ok": False, "error": "phone_not_verified"}))
        self.cliente.suplein_phone_verified = True
        self.assertEqual(self._reclamar("ig_follow")[0], 200)
        self.assertEqual(self._reclamar("ig_follow")[0], 409)
        self.assertEqual(self.cliente.suplein_puntos_saldo, 1000)

    def test_resena_exige_pedido_entregado(self):
        error = (400, {"ok": False, "error": "delivered_order_required"})
        self.assertEqual(self._reclamar("google_review"), error)
        manual = self._orden(self.cliente)
        self.assertEqual(self._reclamar("google_review"), error, "Confirmado no es entregado")
        self._entregar(manual)
        antes = self.cliente.suplein_puntos_saldo
        self.assertTrue(self._estado()["has_delivered_order"])
        self.assertEqual(self._reclamar("google_review")[1]["points_balance"], antes + 1500)
        self.assertEqual(self._reclamar("google_review")[0], 409)

    def test_estado_del_cumpleanos(self):
        def motivo():
            mision = self._estado()["missions"]["birthday"]
            self.assertEqual(mision["status"], "locked")
            return mision["lock_reason"]

        self.cliente.suplein_birthday = "1990-05-20"
        self.assertEqual(motivo(), "phone_not_verified")
        self.cliente.suplein_phone_verified = True
        self.assertEqual(motivo(), "credited_on_birthday")
        self.cliente.suplein_phone_verified = False
        self._orden(self.cliente)
        self.assertEqual(motivo(), "credited_on_birthday", "Con una compra no hace falta verificar")

    def test_misiones_no_reclamables_y_desactivadas(self):
        for mision in ("referral", "birthday", "referral:1", "", "_api_reclamar"):
            self.assertEqual(self._reclamar(mision), (400, {"ok": False, "error": "invalid_mission"}))
        self.env["ir.config_parameter"].set_param(PARAMETRO + "wa_channel_points", "0")
        self.assertEqual(self._reclamar("wa_channel", secret_code="CANALSUPLEIN"),
                         (400, {"ok": False, "error": "mission_disabled"}))
        self.assertEqual(self._estado()["missions"]["wa_channel"]["lock_reason"], "mission_disabled")

    def test_aplicar_referido(self):
        def aplicar(codigo, medusa_id="cus_TEST_MI"):
            return self._api("customers/referral/apply", medusa_customer_id=medusa_id, referral_code=codigo)
        referente = self._partner("Referente", "cus_TEST_R1", email="ref@example.com", mobile="3990002101")
        codigo = self._estado("cus_TEST_R1")["referral_code"]
        self.assertEqual(aplicar("SUP-ZZZZZZ"), (404, {"ok": False, "error": "referral_code_not_found"}))
        self.assertEqual(aplicar(None)[0], 404)
        propio = (400, {"ok": False, "error": "self_referral_not_allowed"})
        self.assertEqual(aplicar(codigo, "cus_TEST_R1"), propio)
        self._partner("Doble correo", "cus_TEST_R2", email="REF@example.com")
        self.assertEqual(aplicar(codigo, "cus_TEST_R2"), propio)
        self._partner("Doble teléfono", "cus_TEST_R3", phone="+57 399 000 2101")
        self.assertEqual(aplicar(codigo, "cus_TEST_R3"), propio)
        comprador = self._partner("Ya compró", "cus_TEST_R4")
        self._orden(comprador)
        self.assertEqual(aplicar(codigo, "cus_TEST_R4"), (409, {"ok": False, "error": "has_confirmed_orders"}))

        self.assertEqual(aplicar(" %s " % codigo.lower()), (200, {"ok": True, "applied": True}))
        self.assertEqual(self.cliente.suplein_referred_by_id, referente)
        self.assertEqual(self._estado("cus_TEST_R1")["referral_stats"]["pending"], 1)
        self.assertEqual(aplicar(codigo), (409, {"ok": False, "error": "already_referred"}))
        self.assertEqual(aplicar(codigo, "cus_NADIE")[0], 404)

    def test_codigo_de_embajador_no_es_referido(self):
        partner = self._partner("Embajadora", "cus_TEST_E1", email="emb.cta@example.com", suplein_phone_verified=True)
        codigo = partner._suplein_asegurar_codigo_referido()
        embajador = self.env["suplein.embajador"].create({"partner_id": partner.id, "slug": "test-cta-emb"})
        embajador.action_aprobar()
        for valor in (codigo, embajador.coupon_code, "test-cta-emb"):
            self.assertEqual(self._api("customers/referral/apply", medusa_customer_id="cus_TEST_MI", referral_code=valor),
                             (400, {"ok": False, "error": "ambassador_code_not_referral"}), valor)
        cuerpo = self._estado("cus_TEST_E1")
        self.assertEqual((cuerpo["is_active_ambassador"], cuerpo["referral_code"]), (True, None))
        self.assertEqual(cuerpo["missions"]["referral"]["status"], "disabled_for_ambassador")
        self.assertEqual(cuerpo["missions"]["wa_channel"]["status"], "available", "Lo demás sigue disponible")
        embajador.action_pausar()
        self.assertEqual(self._estado("cus_TEST_E1")["referral_code"], codigo)


@tagged("post_install", "-at_install")
class TestReferidosCumpleanosYAccesos(CuentaMixin, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_cuenta()
        cls.referente = cls.Partner.create({"name": "Referente Test", "medusa_customer_id": "cus_TEST_RF",
                                            "email": "rf@example.com"})
        cls.amigo = cls.Partner.create({"name": "Amigo Test", "medusa_customer_id": "cus_TEST_AM",
                                        "email": "am@example.com", "suplein_referred_by_id": cls.referente.id})

    # ------------------------------------------------------------------
    # Referidos
    # ------------------------------------------------------------------
    def test_primera_compra_entregada_premia_una_vez(self):
        bodeguero = new_test_user(self.env, login="cta_bodega", groups="base.group_user,stock.group_stock_user")
        primera = self._orden(self.amigo)                             # manual: también cuenta
        self.assertFalse(self._logs(self.referente), "Confirmar no premia")
        despacho = primera.picking_ids.with_user(bodeguero)
        despacho.action_assign()
        for move in despacho.move_ids:
            move.write({"quantity": move.product_uom_qty, "picked": True})
        despacho.button_validate()
        self.assertFalse(self._logs(self.referente), "Despachar no premia")
        despacho.action_suplein_marcar_entregado()
        premio = self._logs(self.referente)
        self.assertEqual((premio.mission_key, premio.points_awarded), ("referral:%s" % primera.id, 5000))
        self.assertEqual(self.referente.suplein_puntos_saldo, 5000)
        self.assertNotIn(self.amigo.name, premio.movimiento_id.motivo)
        self.assertEqual(json.loads(self._estados("cus_TEST_RF")[-1].payload_json)["points_balance"], 5000)
        self.assertFalse(self.Outbox.search([("event_type", "=like", "order.%"),
                                             ("payload_json", "ilike", '"odoo_order":"%s"' % primera.name)]))
        # Volver a escribir la entrega o entregar la segunda compra no paga de nuevo.
        primera.picking_ids.write({"suplein_numero_guia": "G-1"})
        self._entregar(self._orden(self.amigo, "order_TEST_RF2"))
        self.assertEqual(self._logs(self.referente), premio)
        self.assertEqual(self.Log._suplein_resumen_referidos(self.referente),
                         {"completed": 1, "pending": 0, "total_points_earned": 5000})

    def test_cancelar_la_primera_no_habilita_otro_premio(self):
        primera = self._orden(self.amigo)
        self._entregar(primera)
        premio = self._logs(self.referente)
        self.assertTrue(premio)
        primera._action_cancel()
        self._entregar(self._orden(self.amigo))
        self.assertEqual(self._logs(self.referente), premio)

    def test_embajadores_no_cobran_doble(self):
        partner = self._partner("Embajador", email="emb.rf@example.com")
        embajador = self.env["suplein.embajador"].create({"partner_id": partner.id, "slug": "test-cta-rf"})
        embajador.action_aprobar()
        # El pedido generó comisión: el referente no cobra, y la segunda compra ya no es la primera.
        con_comision = self._orden(self.amigo, suplein_ambassador_id=embajador.id)
        self.assertTrue(con_comision.suplein_ambassador_commission_id)
        self._entregar(con_comision)
        self._entregar(self._orden(self.amigo))
        self.assertFalse(self._logs(self.referente))
        # Referente que hoy es embajador activo.
        otro = self._partner("Amigo dos", suplein_referred_by_id=partner.id)
        self._entregar(self._orden(otro))
        self.assertFalse(self._logs(partner))
        self.assertEqual(partner.suplein_puntos_saldo, 0)

    def test_misma_persona_no_premia(self):
        self.amigo.phone = self.referente.phone = "3990002102"
        self._entregar(self._orden(self.amigo))
        self.assertFalse(self._logs(self.referente))

    def test_un_fallo_del_premio_no_bloquea_la_entrega(self):
        order = self._orden(self.amigo)
        with patch.object(type(self.Log), "_suplein_acreditar", side_effect=ValueError("x")), \
                mute_logger("odoo.addons.suplein_medusa_bridge.models.sale_order_cliente"):
            self._entregar(order)
        self.assertFalse(self._logs(self.referente))

    def test_referente_se_asigna_una_sola_vez(self):
        otro = self._partner("Otro referente")
        for valor in (otro.id, False):
            with self.assertRaises(ValidationError):
                self.amigo.suplein_referred_by_id = valor
        self.amigo.suplein_referred_by_id = self.referente
        comprador = self._partner("Comprador")
        with self.assertRaises(ValidationError):
            comprador.suplein_referred_by_id = comprador
        self._orden(comprador)
        with self.assertRaises(ValidationError):
            comprador.suplein_referred_by_id = otro

    # ------------------------------------------------------------------
    # Idempotencia
    # ------------------------------------------------------------------
    def test_unique_en_base_de_datos(self):
        premio = self.Log._suplein_acreditar(self.referente, "wa_channel", "wa_channel")
        self.assertEqual(len(premio), 1)
        self.assertFalse(self.Log._suplein_acreditar(self.referente, "wa_channel", "wa_channel"))
        with mute_logger("odoo.sql_db"), self.assertRaises(IntegrityError), self.env.cr.savepoint():
            self.Log.create({"partner_id": self.referente.id, "mission_key": "wa_channel", "mission_type": "wa_channel",
                             "points_awarded": 1, "movimiento_id": premio.movimiento_id.id})
        # Carrera: aunque la revisión previa no la vea, el índice deshace también el movimiento.
        with mute_logger("odoo.sql_db"), patch.object(type(self.Log), "_suplein_acreditada", return_value=False):
            self.assertFalse(self.Log._suplein_acreditar(self.referente, "wa_channel", "wa_channel"))
        self.assertEqual(self.Mov.search_count([("partner_id", "=", self.referente.id)]), 1)
        self.assertEqual(self.referente.suplein_puntos_saldo, 1000)

    def test_codigo_de_referido_unico(self):
        codigo = self.referente._suplein_asegurar_codigo_referido()
        self.assertTrue(re.fullmatch(r"SUP-[A-HJKMNP-Z2-9]{6}", codigo))
        with mute_logger("odoo.sql_db"), self.assertRaises(IntegrityError), self.env.cr.savepoint():
            self.amigo.suplein_referral_code = codigo
            self.env.flush_all()

    # ------------------------------------------------------------------
    # Cumpleaños
    # ------------------------------------------------------------------
    def _cumpleanos(self, hoy):
        # Los contactos reales de la base no participan en la prueba.
        self.Partner.search([("suplein_birthday", "!=", False),
                             ("id", "not in", getattr(self, "cumplen", self.Partner).ids)]).suplein_birthday = False
        return self.Log._cron_cumpleanos(hoy)

    def test_cumpleanos_exige_telefono_o_compra(self):
        falsa = self._partner("Cuenta sin verificar", "cus_TEST_CU3", suplein_birthday="1990-03-10")
        cliente = self._partner("Cuenta con compra", "cus_TEST_CU4", suplein_birthday="1990-03-10")
        self._orden(cliente)
        self.cumplen = falsa | cliente
        self.assertEqual(self._cumpleanos(date(2027, 3, 10)), 1)
        self.assertTrue(self._logs(cliente, "birthday"))
        self.assertFalse(self._logs(falsa))
        falsa.suplein_phone_verified = True
        self.assertEqual(self._cumpleanos(date(2027, 3, 10)), 1)
        self.assertEqual(falsa.suplein_puntos_saldo, 3000)

    def test_cumpleanos_una_vez_al_ano(self):
        mostrador = self._partner("Mostrador con compra", suplein_birthday="1985-03-10")
        self._orden(mostrador)
        base = mostrador.suplein_puntos_saldo
        sin_compras = self._partner("Solo contacto", suplein_birthday="1985-03-10")
        otro_dia = self._partner("Otro día", "cus_TEST_CU2", suplein_birthday="1985-03-11",
                                 suplein_phone_verified=True)
        self.referente.write({"suplein_birthday": "1990-03-10", "suplein_phone_verified": True})
        self.cumplen = self.referente | mostrador | sin_compras | otro_dia
        self.assertEqual(self._cumpleanos(date(2027, 3, 10)), 2)
        self.assertEqual(self._cumpleanos(date(2027, 3, 10)), 0, "Segunda corrida del mismo día")
        self.assertEqual((self.referente.suplein_puntos_saldo, mostrador.suplein_puntos_saldo), (3000, base + 3000))
        self.assertEqual(self._logs(self.referente).mission_key, "birthday:2027")
        self.assertFalse(self._logs(sin_compras | otro_dia))
        self.assertEqual(json.loads(self._estados("cus_TEST_RF")[-1].payload_json)["points_balance"], 3000)
        # Cambiar la fecha no da otro regalo el mismo año; el siguiente año sí.
        self.referente.suplein_birthday = "1990-03-11"
        self.assertEqual(self._cumpleanos(date(2027, 3, 11)), 1)
        self.assertEqual(self._logs(otro_dia).mission_key, "birthday:2027")
        self.assertEqual(self._cumpleanos(date(2028, 3, 11)), 2)
        self.assertEqual(self.referente.suplein_puntos_saldo, 6000)

    def test_cumpleanos_29_de_febrero(self):
        self.referente.write({"suplein_birthday": "1992-02-29", "suplein_phone_verified": True})
        self.cumplen = self.referente
        self.assertEqual(self._cumpleanos(date(2027, 2, 28)), 1)
        self.assertEqual(self._cumpleanos(date(2028, 2, 28)), 0, "Bisiesto: se espera al 29")
        self.assertEqual(self._cumpleanos(date(2028, 2, 29)), 1)
        cron = self.env.ref("suplein_medusa_bridge.ir_cron_suplein_cumpleanos")
        self.assertEqual((cron.active, cron.interval_type, cron.interval_number), (True, "days", 1))
        self.assertEqual(cron.code.strip(), "model._cron_cumpleanos()")

    # ------------------------------------------------------------------
    # Permisos y ajustes
    # ------------------------------------------------------------------
    def test_permisos_de_misiones(self):
        premio = self.Log._suplein_acreditar(self.referente, "wa_channel", "wa_channel")
        vals = {"partner_id": self.amigo.id, "mission_key": "x", "mission_type": "wa_channel", "points_awarded": 1,
                "movimiento_id": premio.movimiento_id.id}
        puente = premio.with_user(self.bridge_user)
        self.assertEqual(puente.points_awarded, 1000)
        self.assertTrue(self.Log.with_user(self.bridge_user).create(vals))
        with self.assertRaises(AccessError):
            puente.write({"points_awarded": 9})
        with self.assertRaises(AccessError):
            puente.unlink()
        with self.assertRaises(AccessError):                          # el libro sigue cerrado para el puente
            self.Mov.with_user(self.bridge_user).create({
                "partner_id": self.referente.id, "tipo": "ajuste", "puntos": 1000, "motivo": "x"})
        with self.assertRaises(AccessError):
            self.env["ir.config_parameter"].with_user(self.bridge_user).get_param(PARAMETRO + "referral_points")
        gerente = new_test_user(self.env, login="cta_gerente", groups="base.group_user,sales_team.group_sale_manager")
        self.assertTrue(premio.with_user(gerente).read(["points_awarded"]))
        for user in (gerente, self.admin):
            with self.assertRaises(AccessError):
                self.Log.with_user(user).create(dict(vals, mission_key="y"))
            with self.assertRaises(AccessError):
                premio.with_user(user).unlink()
        vendedor = new_test_user(self.env, login="cta_vendedor",
                                 groups="base.group_user,sales_team.group_sale_salesman,base.group_partner_manager")
        portal = new_test_user(self.env, login="cta_portal", groups="base.group_portal")
        for user in (vendedor, portal, self.env.ref("base.public_user")):
            with self.assertRaises(AccessError):
                self.Log.with_user(user).search([])
        # Un vendedor edita el cumpleaños, no lo que da puntos.
        ficha = self.amigo.with_user(vendedor)
        ficha.suplein_birthday = "1990-01-01"
        for vals in ({"suplein_phone_verified": True}, {"suplein_referral_code": "SUP-AAAAAA"},
                     {"suplein_referred_by_id": self.referente.id}):
            with self.assertRaises(AccessError):
                ficha.write(vals)
            with self.assertRaises(AccessError):
                ficha.create(dict(vals, name="x"))
        self.amigo.write({"phone": CEL, "suplein_phone_verified": True})
        ficha.phone = "3990002103"
        self.assertFalse(self.amigo.suplein_phone_verified, "Cambiar el teléfono retira la verificación")

    def test_ajustes_editables(self):
        ajustes = self.env["res.config.settings"].create({})
        self.assertEqual((ajustes.suplein_mission_referral_points, ajustes.suplein_mission_wa_channel_code),
                         (5000, "CANALSUPLEIN"))
        ajustes.write({"suplein_mission_referral_points": 7000, "suplein_mission_birthday_points": 0,
                       "suplein_mission_wa_channel_code": "Nuevo Código"})
        ajustes.set_values()
        self.assertEqual(self.Log._suplein_puntos_mision("referral"), 7000)
        self.assertEqual(self.Log._suplein_puntos_mision("birthday"), 0, "0 desactiva, no vuelve al defecto")
        self.assertEqual(self.env["res.config.settings"].create({}).suplein_mission_birthday_points, 0)
        for malo in ({"suplein_mission_profile_points": -1}, {"suplein_mission_ig_url": "javascript:alert(1)"},
                     {"suplein_mission_wa_channel_code": "  "}):
            with self.assertRaises(ValidationError):
                self.env["res.config.settings"].create(malo)
        for nombre in VALORES_DEFECTO:
            self.assertEqual(self.env.ref("suplein_medusa_bridge.param_mission_%s" % nombre).key, PARAMETRO + nombre)

    def test_vistas_cargan(self):
        ficha = Form(self.referente)
        ficha.suplein_birthday = "1990-01-01"
        ficha.save()
        self.assertEqual(self.referente.suplein_birthday, date(1990, 1, 1))
        arch = self.env["res.config.settings"].get_view(view_type="form")["arch"]
        self.assertIn("suplein_mission_wa_channel_code", arch)
        self.Log.get_view(view_type="list")
