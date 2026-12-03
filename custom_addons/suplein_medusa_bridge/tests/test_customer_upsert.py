# -*- coding: utf-8 -*-
"""Fase 3: POST /suplein/medusa/v1/customers/upsert (HMAC, idempotencia y emparejamiento estricto).

Los datos son sintéticos (dominio example.com y teléfonos con prefijo 399) y todo se revierte.
"""
import json
import os
import time
from unittest.mock import patch

from odoo.tests import HttpCase, tagged

from odoo.addons.suplein_medusa_bridge import bridge_security as bs

SECRET = "upsert-secret-" + "q" * 40
URL = "/suplein/medusa/v1/customers/upsert"


@tagged("post_install", "-at_install")
class TestCustomerUpsertEndpoint(HttpCase):

    def setUp(self):
        super().setUp()
        env_patch = patch.dict(os.environ, {bs.ENV_WEBHOOK_SECRET: SECRET})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.Partner = self.env["res.partner"].with_context(active_test=False)
        self.Evento = self.env["suplein.medusa.evento"]
        self.Outbox = self.env["suplein.medusa.outbox"]
        self.bridge_user = self.env.ref("suplein_medusa_bridge.user_medusa_bridge")
        self.co = self.env.ref("base.co")

    def _post(self, event_id, customer, event_type="customer.upsert", secret=SECRET):
        body = json.dumps({"event_id": event_id, "event_type": event_type, "customer": customer}).encode()
        ts = int(time.time())
        return self.url_open(URL, data=body, headers={
            "Content-Type": "application/json", bs.HEADER_TIMESTAMP: str(ts),
            bs.HEADER_SIGNATURE: bs.compute_signature(secret, ts, body)})

    def _evento(self, event_id):
        return self.Evento.search([("event_id", "=", event_id)])

    def _por_medusa(self, medusa_id):
        return self.Partner.search([("medusa_customer_id", "=", medusa_id)])

    def _eventos_cliente(self, medusa_id):
        return self.Outbox.search([("event_type", "=", "customer.state.updated"),
                                   ("dedupe_key", "=like", "customer:%s:r%%" % medusa_id)], order="id asc")

    # ------------------------------------------------------------------
    def test_alta_de_cliente_nuevo_y_actualizacion_por_id_medusa(self):
        antes = self.Partner.search_count([])
        res = self._post("cus-evt-new-1", {
            "id": "cus_TEST_NEW_1", "email": "  Nuevo.Cliente@Example.COM ", "first_name": "Nuevo",
            "last_name": "Cliente Test", "phone": "+57 399 000 0101",
            "address": {"address_1": "Calle 72 # 50-10", "city": "Barranquilla",
                        "province": "Atlantico", "country_code": "co", "postal_code": "080001"}})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json(), {"ok": True, "event_id": "cus-evt-new-1", "status": "procesado"})
        partner = self._por_medusa("cus_TEST_NEW_1")
        self.assertEqual(len(partner), 1)
        self.assertEqual(self.Partner.search_count([]), antes + 1)
        self.assertEqual((partner.name, partner.email, partner.phone),
                         ("Nuevo Cliente Test", "nuevo.cliente@example.com", "+57 399 000 0101"))
        self.assertEqual((partner.street, partner.city, partner.zip, partner.country_id),
                         ("Calle 72 # 50-10", "Barranquilla", "080001", self.co))
        self.assertEqual(partner.state_id.name, "Atlántico")
        self.assertEqual(partner.create_uid, self.bridge_user, "Lo crea el usuario técnico, sin sudo")
        evento = self._evento("cus-evt-new-1")
        self.assertEqual((evento.state, evento.partner_id, evento.resultado),
                         ("procesado", partner, "Contacto nuevo creado"))
        # Al enlazarse se publica su estado inicial (sin Premium, 0 puntos).
        ev = self._eventos_cliente("cus_TEST_NEW_1")
        self.assertEqual(len(ev), 1)
        self.assertEqual(json.loads(ev.payload_json), {
            "medusa_customer_id": "cus_TEST_NEW_1", "is_premium": False, "premium_until": None,
            "points_balance": 0, "revision": 1})

        # Mismo cliente, otro evento: se actualiza por id de Medusa, nunca se duplica.
        res = self._post("cus-evt-new-2", {"id": "cus_TEST_NEW_1", "first_name": "Nuevo Nombre"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.Partner.search_count([]), antes + 1)
        self.assertEqual(partner.name, "Nuevo Nombre")
        self.assertEqual(partner.email, "nuevo.cliente@example.com", "Lo no enviado no se borra")
        self.assertIn("ya enlazado", self._evento("cus-evt-new-2").resultado)

        # Reintento del mismo event_id: no se reprocesa.
        res = self._post("cus-evt-new-2", {"id": "cus_TEST_NEW_1", "first_name": "Otro"})
        self.assertEqual(res.json()["status"], "duplicado")
        self.assertEqual(partner.name, "Nuevo Nombre")
        self.assertEqual(self._evento("cus-evt-new-2").attempts, 2)

    def test_empareja_por_correo_normalizado_sin_sobrescribir(self):
        existente = self.Partner.create({"name": "Cliente Mostrador Test", "email": "Mostrador.Test@Example.com",
                                         "street": "Cra 43 # 80-20"})
        antes = self.Partner.search_count([])
        res = self._post("cus-evt-mail-1", {"id": "cus_TEST_MAIL_1", "email": "mostrador.test@example.COM",
                                            "first_name": "Otro Nombre", "phone": "3990000202",
                                            "address": {"address_1": "Otra calle", "city": "Soledad"}})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self.Partner.search_count([]), antes)
        self.assertEqual(existente.medusa_customer_id, "cus_TEST_MAIL_1")
        self.assertEqual(existente.name, "Cliente Mostrador Test", "No se sobrescribe el nombre de Odoo")
        self.assertEqual(existente.street, "Cra 43 # 80-20", "No se sobrescribe la dirección")
        self.assertEqual(existente.phone, "3990000202", "Solo se completan campos vacíos")
        self.assertEqual(self._evento("cus-evt-mail-1").resultado, "Enlazado por correo")

    def test_empareja_por_ultimos_10_digitos_del_telefono(self):
        existente = self.Partner.create({"name": "Cliente WhatsApp Test", "mobile": "+57 (399) 000-0303"})
        res = self._post("cus-evt-tel-1", {"id": "cus_TEST_TEL_1", "first_name": "WA",
                                           "email": "wa.test.unico@example.com", "phone": "399 000 0303"})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(existente.medusa_customer_id, "cus_TEST_TEL_1")
        self.assertEqual(existente.email, "wa.test.unico@example.com")
        self.assertEqual(self._evento("cus-evt-tel-1").resultado, "Enlazado por teléfono")
        # Menos de 10 dígitos: no se empareja por teléfono, se crea un contacto nuevo.
        res = self._post("cus-evt-tel-2", {"id": "cus_TEST_TEL_2", "first_name": "Corto", "phone": "0303"})
        self.assertEqual(res.status_code, 200)
        self.assertNotEqual(self._por_medusa("cus_TEST_TEL_2"), existente)

    def test_duplicados_ambiguos_no_se_fusionan(self):
        a = self.Partner.create({"name": "Duplicado A Test", "email": "dup.test@example.com"})
        b = self.Partner.create({"name": "Duplicado B Test", "email": "DUP.test@example.com"})
        antes = self.Partner.search_count([])
        res = self._post("cus-evt-dup-1", {"id": "cus_TEST_DUP_1", "email": "dup.test@example.com",
                                           "first_name": "Dup"})
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json(), {"ok": False, "event_id": "cus-evt-dup-1", "status": "revision"})
        evento = self._evento("cus-evt-dup-1")
        self.assertEqual(evento.state, "revision")
        self.assertIn("Posible duplicado", evento.error_summary)
        self.assertIn(str(a.id), evento.error_summary)
        self.assertNotIn("dup.test", evento.error_summary.lower(), "Sin datos personales en el resumen")
        self.assertNotIn("example", evento.error_summary)
        self.assertEqual(self.Partner.search_count([]), antes, "No se crea ni fusiona nada")
        self.assertFalse(a.medusa_customer_id or b.medusa_customer_id)
        self.assertTrue(a.active and b.active)
        self.assertFalse(self._eventos_cliente("cus_TEST_DUP_1"))

        # Tras la revisión manual (se archiva el duplicado), el reintento de Medusa sí se procesa.
        b.active = False
        res = self._post("cus-evt-dup-1", {"id": "cus_TEST_DUP_1", "email": "dup.test@example.com",
                                           "first_name": "Dup"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual((evento.state, evento.attempts), ("procesado", 2))
        self.assertEqual(a.medusa_customer_id, "cus_TEST_DUP_1")

    def test_telefono_ambiguo_y_contacto_enlazado_a_otro_cliente(self):
        self.Partner.create({"name": "Tel A Test", "phone": "3990000404"})
        self.Partner.create({"name": "Tel B Test", "mobile": "+57 399 000 0404"})
        res = self._post("cus-evt-dup-tel", {"id": "cus_TEST_DUP_TEL", "phone": "399-000-0404",
                                             "first_name": "Tel"})
        self.assertEqual(res.status_code, 409)
        self.assertNotIn("0404", self._evento("cus-evt-dup-tel").error_summary)

        otro = self.Partner.create({"name": "Ya enlazado Test", "email": "enlazado.test@example.com",
                                    "medusa_customer_id": "cus_TEST_OTRO"})
        res = self._post("cus-evt-conf", {"id": "cus_TEST_CONF", "email": "enlazado.test@example.com"})
        self.assertEqual(res.status_code, 409)
        self.assertEqual(otro.medusa_customer_id, "cus_TEST_OTRO", "Nunca se re-enlaza en silencio")
        self.assertFalse(self._por_medusa("cus_TEST_CONF"))

    def test_payload_invalido_400_sin_registrar(self):
        casos = {
            "sin-id": {"email": "x.test@example.com"},
            "id-malo": {"id": "cus 1 con espacios", "email": "x.test@example.com"},
            "email-malo": {"id": "cus_TEST_BAD", "email": "no-es-correo"},
            "sin-nombre-ni-correo": {"id": "cus_TEST_BAD"},
            "tipo-malo": {"id": "cus_TEST_BAD", "first_name": 123},
            "pais-malo": {"id": "cus_TEST_BAD", "first_name": "x", "address": {"country_code": "COL"}},
        }
        for nombre, customer in casos.items():
            with self.subTest(caso=nombre):
                res = self._post("cus-evt-bad-%s" % nombre, customer)
                self.assertEqual(res.status_code, 400)
                self.assertEqual(res.json(), {"ok": False, "error": "invalid_payload"})
                self.assertFalse(self._evento("cus-evt-bad-%s" % nombre))
        res = self._post("cus-evt-bad-type", {"id": "cus_TEST_BAD", "first_name": "x"}, event_type="ping")
        self.assertEqual(res.status_code, 400)

    def test_firma_invalida_401(self):
        res = self._post("cus-evt-401", {"id": "cus_TEST_401", "first_name": "x"}, secret="otro-" + "x" * 40)
        self.assertEqual(res.status_code, 401)
        self.assertFalse(self._evento("cus-evt-401"))
        self.assertFalse(self._por_medusa("cus_TEST_401"))
