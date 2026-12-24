# -*- coding: utf-8 -*-
"""Regresión de la auditoría 5.1: SEC-03 (enlace sin verificación), SEC-08 (cuerpos chunked) y
SEC-12 (alcance del usuario técnico sobre res.partner). Datos sintéticos; todo se revierte."""
import json
import os
import time
from unittest.mock import patch

import requests

from odoo.exceptions import AccessError
from odoo.tests import HttpCase, TransactionCase, new_test_user, tagged

from odoo.addons.suplein_medusa_bridge import bridge_security as bs
from odoo.addons.suplein_medusa_bridge.controllers.main import (
    MAX_BODY_BYTES, MAX_LECTURA_BYTES, SupleinMedusaBridgeController)

SECRET = "seguridad-secret-" + "s" * 40
URL_UPSERT = "/suplein/medusa/v1/customers/upsert"


@tagged("post_install", "-at_install")
class TestSec03EnlaceVerificado(HttpCase):

    def setUp(self):
        super().setUp()
        env_patch = patch.dict(os.environ, {bs.ENV_WEBHOOK_SECRET: SECRET})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.Partner = self.env["res.partner"].with_context(active_test=False)
        self.Mov = self.env["suplein.puntos.movimiento"]

    def _post(self, event_id, customer, url=URL_UPSERT, event_type="customer.upsert", key="customer"):
        body = json.dumps({"event_id": event_id, "event_type": event_type, key: customer}).encode()
        ts = int(time.time())
        return self.url_open(url, data=body, timeout=60, headers={
            "Content-Type": "application/json", bs.HEADER_TIMESTAMP: str(ts),
            bs.HEADER_SIGNATURE: bs.compute_signature(SECRET, ts, body)})

    def _evento(self, event_id):
        return self.env["suplein.medusa.evento"].search([("event_id", "=", event_id)])

    def _por_medusa(self, medusa_id):
        return self.Partner.search([("medusa_customer_id", "=", medusa_id)])

    def test_sec03_telefono_nunca_enlaza(self):
        victima = self.Partner.create({"name": "Cliente WhatsApp SEC03", "mobile": "+57 399 000 0909"})
        self.Mov.create({"partner_id": victima.id, "tipo": "ajuste", "puntos": 9000, "motivo": "Saldo test"})
        res = self._post("sec03-tel", {"id": "cus_SEC03_TEL", "first_name": "Atacante",
                                       "phone": "399 000 0909"})
        self.assertEqual(res.status_code, 200, res.text)
        nuevo = self._por_medusa("cus_SEC03_TEL")
        self.assertTrue(nuevo)
        self.assertNotEqual(nuevo, victima)
        self.assertFalse(victima.medusa_customer_id)
        self.assertEqual((victima.name, victima.suplein_puntos_saldo), ("Cliente WhatsApp SEC03", 9000))
        self.assertEqual(nuevo.suplein_puntos_saldo, 0, "El atacante no ve ni canjea el saldo ajeno")
        self.assertEqual(self._evento("sec03-tel").resultado, "Contacto nuevo creado")

    def test_sec03_contacto_protegido_no_se_enlaza_sin_correo_verificado(self):
        con_saldo = self.Partner.create({"name": "Con saldo SEC03", "email": "saldo.sec03@example.com"})
        self.Mov.create({"partner_id": con_saldo.id, "tipo": "ajuste", "puntos": 5000, "motivo": "Saldo test"})
        premium = self.Partner.create({"name": "Premium SEC03", "email": "premium.sec03@example.com",
                                       "suplein_es_premium": True})
        portal = new_test_user(self.env, login="portal.sec03@example.com", groups="base.group_portal",
                               email="portal.sec03@example.com").partner_id
        for nombre, victima, motivo in (("saldo", con_saldo, "saldo de puntos"),
                                        ("premium", premium, "Premium"),
                                        ("portal", portal, "usuario con acceso")):
            with self.subTest(protegido=nombre):
                datos = (victima.name, victima.email, victima.phone)
                res = self._post("sec03-%s" % nombre, {
                    "id": "cus_SEC03_%s" % nombre.upper(), "email": victima.email.upper(),
                    "first_name": "Atacante", "phone": "3990001212"})
                self.assertEqual(res.status_code, 200, res.text)
                nuevo = self._por_medusa("cus_SEC03_%s" % nombre.upper())
                self.assertTrue(nuevo and nuevo != victima)
                self.assertFalse(victima.medusa_customer_id)
                self.assertEqual((victima.name, victima.email, victima.phone), datos, "Nada se sobrescribe")
                resultado = self._evento("sec03-%s" % nombre).resultado
                self.assertIn("revisión", resultado)
                self.assertIn("id %s" % victima.id, resultado)
                self.assertIn(motivo, resultado)
                self.assertNotIn("@", resultado, "Sin datos personales en el resultado")
                self.assertTrue(nuevo.message_ids.filtered(lambda m: "Verificar la identidad" in (m.body or "")))

    def test_sec03_correo_verificado_si_enlaza_y_no_protegido_igual_que_antes(self):
        premium = self.Partner.create({"name": "Premium verificado SEC03",
                                       "email": "verificado.sec03@example.com", "suplein_es_premium": True})
        res = self._post("sec03-ok", {"id": "cus_SEC03_OK", "email": "verificado.sec03@example.com",
                                      "email_verified": True, "first_name": "Otro"})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(premium.medusa_customer_id, "cus_SEC03_OK")
        self.assertEqual(premium.name, "Premium verificado SEC03")
        libre = self.Partner.create({"name": "Sin protección SEC03", "email": "libre.sec03@example.com"})
        res = self._post("sec03-libre", {"id": "cus_SEC03_LIBRE", "email": "libre.sec03@example.com"})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(libre.medusa_customer_id, "cus_SEC03_LIBRE", "Contrato actual (sin email_verified)")
        self.assertEqual(libre.write_uid, self.env.ref("suplein_medusa_bridge.user_medusa_bridge"))

    def test_sec03_no_cambia_el_correo_de_un_usuario_sin_verificar(self):
        portal = new_test_user(self.env, login="portal2.sec03@example.com", groups="base.group_portal",
                               email="portal2.sec03@example.com").partner_id
        portal.medusa_customer_id = "cus_SEC03_LINK"
        res = self._post("sec03-mail-1", {"id": "cus_SEC03_LINK", "email": "nuevo.sec03@example.com",
                                          "first_name": "Portal Dos"})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual((portal.email, portal.name), ("portal2.sec03@example.com", "Portal Dos"))
        res = self._post("sec03-mail-2", {"id": "cus_SEC03_LINK", "email": "nuevo.sec03@example.com",
                                          "email_verified": True})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(portal.email, "nuevo.sec03@example.com")

    def test_sec03_pedido_web_con_correo_de_contacto_protegido_no_se_bloquea(self):
        victima = self.Partner.create({"name": "Victima pedido SEC03", "email": "pedido.sec03@example.com"})
        self.Mov.create({"partner_id": victima.id, "tipo": "ajuste", "puntos": 5000, "motivo": "Saldo test"})
        producto = self.env["product.product"].create({
            "name": "Producto SEC03", "default_code": "TEST-SEC03-ORD", "type": "consu",
            "is_storable": True, "list_price": 50000})
        pedido = {"id": "order_SEC03_1", "currency_code": "cop",
                  "customer": {"id": "cus_SEC03_ORD", "email": "pedido.sec03@example.com", "first_name": "X"},
                  "items": [{"sku": "TEST-SEC03-ORD", "quantity": 1, "unit_price": 50000}],
                  "shipping_total": 0, "total": 50000}
        res = self._post("sec03-ord", pedido, url="/suplein/medusa/v1/orders/create",
                         event_type="order.created", key="order")
        self.assertEqual(res.status_code, 200, res.text)
        order = self.env["sale.order"].search([("medusa_order_id", "=", "order_SEC03_1")])
        self.assertTrue(order)
        self.assertNotEqual(order.partner_id, victima)
        self.assertEqual(victima.suplein_puntos_saldo, 5000)

    def test_sec03_email_verified_solo_booleano(self):
        for valor in ("true", 1, "yes"):
            with self.subTest(valor=valor):
                res = self._post("sec03-bad-%s" % valor, {"id": "cus_SEC03_BAD", "email": "x.sec03@example.com",
                                                          "email_verified": valor})
                self.assertEqual(res.status_code, 400)


@tagged("post_install", "-at_install")
class TestSec08CuerpoLimitado(HttpCase):

    def setUp(self):
        super().setUp()
        env_patch = patch.dict(os.environ, {bs.ENV_WEBHOOK_SECRET: SECRET})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_sec08_todas_las_rutas_limitan_el_cuerpo(self):
        rutas = [m for m in vars(SupleinMedusaBridgeController).values() if hasattr(m, "original_routing")]
        self.assertEqual(len(rutas), 17)
        for metodo in rutas:
            self.assertEqual(metodo.original_routing.get("max_content_length"), MAX_LECTURA_BYTES,
                             metodo.__name__)

    def test_sec08_chunked_grande_413_sin_evento(self):
        antes = self.env["suplein.medusa.evento"].search_count([])

        def cuerpo():                                    # sin Content-Length -> Transfer-Encoding: chunked
            for _ in range(MAX_BODY_BYTES // 4096 + 2):
                yield b" " * 4096

        try:
            res = self.url_open("/suplein/medusa/v1/orders/create", data=cuerpo(),
                                headers={"Content-Type": "application/json"})
        except requests.ConnectionError:
            res = None                                   # el servidor puede cortar la subida al pasar el tope
        if res is not None:
            self.assertEqual(res.status_code, 413)
            self.assertEqual(res.json(), {"ok": False, "error": "payload_too_large"})
        self.assertEqual(self.env["suplein.medusa.evento"].search_count([]), antes)
        # El servidor sigue sano.
        res = self.url_open("/suplein/medusa/v1/ping", data=b"{}", headers={"Content-Type": "application/json"})
        self.assertEqual(res.status_code, 401)


@tagged("post_install", "-at_install")
class TestSec12AlcanceContactos(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.bridge_user = cls.env.ref("suplein_medusa_bridge.user_medusa_bridge")
        cls.Partner = cls.env["res.partner"].with_user(cls.bridge_user)
        cls.mostrador = cls.env["res.partner"].create({"name": "Mostrador SEC12", "phone": "3990003434"})
        cls.empresa = cls.env["res.partner"].create({"name": "Empresa SEC12", "is_company": True})
        cls.enlazado = cls.env["res.partner"].create({"name": "Web SEC12", "parent_id": cls.empresa.id,
                                                      "medusa_customer_id": "cus_SEC12_1"})
        cls.hermano = cls.env["res.partner"].create({"name": "Hermano SEC12", "parent_id": cls.empresa.id})

    def test_sec12_no_escribe_contactos_no_enlazados(self):
        mostrador = self.mostrador.with_user(self.bridge_user)
        self.assertEqual(mostrador.name, "Mostrador SEC12", "Puede leer (emparejar)")
        with self.assertRaises(AccessError):
            mostrador.write({"phone": "3000000000"})
        with self.assertRaises(AccessError):
            mostrador.write({"medusa_customer_id": "cus_SEC12_X"})
        with self.assertRaises(AccessError):
            self.Partner.create({"name": "Sin enlace SEC12"})
        self.assertEqual(self.mostrador.phone, "3990003434")

    def test_sec12_escribe_entidad_enlazada_y_crea_contactos_web(self):
        for partner in (self.enlazado, self.empresa, self.hermano):
            partner.with_user(self.bridge_user).write({"street": "Calle SEC12"})
        nuevo = self.Partner.create({"name": "Nuevo web SEC12", "medusa_customer_id": "cus_SEC12_2"})
        self.assertEqual(nuevo.create_uid, self.bridge_user)

    def test_sec12_cron_premium_alinea_contactos_de_mostrador(self):
        cliente = self.env["res.partner"].create({"name": "Premium vencido SEC12", "suplein_es_premium": True})
        cliente.write({"suplein_premium_desde": "2020-01-01", "suplein_premium_hasta": "2020-12-31"})
        cliente.suplein_es_premium = True
        stats = self.env["suplein.medusa.customer.snapshot"]._cron_premium_y_clientes()
        self.assertFalse(stats["omitido"])
        self.assertFalse(cliente.suplein_es_premium)
