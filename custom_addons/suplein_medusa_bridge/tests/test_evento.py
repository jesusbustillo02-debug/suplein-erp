# -*- coding: utf-8 -*-
from unittest.mock import patch

import psycopg2

from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger


@tagged("post_install", "-at_install")
class TestMedusaEvento(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.bridge_user = cls.env.ref("suplein_medusa_bridge.user_medusa_bridge")
        cls.Evento = cls.env["suplein.medusa.evento"].with_user(cls.bridge_user)
        cls.EventoClass = type(cls.env["suplein.medusa.evento"])

    def test_evento_repetido_no_se_procesa_dos_veces(self):
        with patch.object(self.EventoClass, "_procesar_ping", autospec=True, return_value=True) as handler:
            evento, status = self.Evento._registrar_evento("evt-idem-001", "ping")
            self.assertEqual(status, "procesado")
            self.assertEqual((evento.state, evento.attempts), ("procesado", 1))
            self.assertTrue(evento.processed_at)
            for intento in (2, 3):
                again, status = self.Evento._registrar_evento("evt-idem-001", "ping")
                self.assertEqual(status, "duplicado")
                self.assertEqual(again, evento)
                self.assertEqual(evento.attempts, intento)
        self.assertEqual(handler.call_count, 1)
        self.assertEqual(self.Evento.search_count([("event_id", "=", "evt-idem-001")]), 1)

    def test_indice_unico_en_base_de_datos(self):
        self.Evento.create({"event_id": "evt-unique-1", "event_type": "ping"})
        # create directo saltándose _registrar_evento: lo frena el UNIQUE de PostgreSQL
        with mute_logger("odoo.sql_db"), self.assertRaises(psycopg2.IntegrityError), self.env.cr.savepoint():
            self.Evento.create({"event_id": "evt-unique-1", "event_type": "ping"})
            self.env.flush_all()

    def test_error_saneado_y_reintento_reprocesa(self):
        with patch.object(self.EventoClass, "_procesar_ping", autospec=True,
                          side_effect=RuntimeError("falló cliente ana@example.com 3001234567")):
            evento, status = self.Evento._registrar_evento("evt-err-001", "ping")
        self.assertEqual(status, "error")
        self.assertEqual(evento.state, "error")
        self.assertFalse(evento.processed_at)
        self.assertNotIn("ana@example.com", evento.error_summary)
        self.assertNotIn("3001234567", evento.error_summary)
        self.assertIn("RuntimeError", evento.error_summary)
        # El reintento de un evento en error sí se procesa (antes nunca llegó a procesarse).
        evento2, status = self.Evento._registrar_evento("evt-err-001", "ping")
        self.assertEqual((evento2, status), (evento, "procesado"))
        self.assertEqual((evento.state, evento.attempts), ("procesado", 2))
        self.assertFalse(evento.error_summary)
        # Y ya procesado, otro reintento es duplicado.
        self.assertEqual(self.Evento._registrar_evento("evt-err-001", "ping")[1], "duplicado")

    def test_tipo_no_soportado_queda_en_error(self):
        evento, status = self.Evento._registrar_evento("evt-tipo-001", "order.unknown")
        self.assertEqual(status, "error")
        self.assertIn("no soportado", evento.error_summary)

    def test_identificadores_invalidos(self):
        for event_id, event_type in (("", "ping"), ("a b", "ping"), ("x" * 129, "ping"), (None, "ping"),
                                     ("evt-1", "Ping"), ("evt-1", ""), ("evt-1", "ping;drop")):
            with self.subTest(event_id=event_id, event_type=event_type), self.assertRaises(ValueError):
                self.Evento._registrar_evento(event_id, event_type)
        with self.assertRaises(ValueError):
            self.Evento._registrar_evento("evt-1", "ping", payload_sha256="no-hex")
