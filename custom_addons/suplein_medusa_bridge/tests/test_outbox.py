# -*- coding: utf-8 -*-
import json
import os
from datetime import timedelta
from unittest.mock import MagicMock, patch

import requests

from odoo import fields
from odoo.tests import TransactionCase, tagged

from odoo.addons.suplein_medusa_bridge import bridge_security as bs
from odoo.addons.suplein_medusa_bridge.models import suplein_medusa_outbox as outbox_mod

SECRET = "outbox-secret-" + "k" * 40
OUTBOX_URL = "https://medusa.test/hooks/odoo"
POST_PATH = "odoo.addons.suplein_medusa_bridge.models.suplein_medusa_outbox.requests.post"


def _response(status):
    res = MagicMock()
    res.status_code = status
    return res


@tagged("post_install", "-at_install")
class TestMedusaOutbox(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.bridge_user = cls.env.ref("suplein_medusa_bridge.user_medusa_bridge")
        cls.Outbox = cls.env["suplein.medusa.outbox"].with_user(cls.bridge_user)

    def setUp(self):
        super().setUp()
        env_patch = patch.dict(os.environ, {bs.ENV_OUTBOX_URL: OUTBOX_URL, bs.ENV_OUTBOX_SECRET: SECRET})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        # Aísla el test de los eventos reales ya encolados (p. ej. el catálogo): se pospone su
        # próximo intento solo dentro de la transacción del test, que se revierte al terminar.
        self.env["suplein.medusa.outbox"].search([("state", "in", ("pendiente", "error"))]).write(
            {"next_retry_at": fields.Datetime.now() + timedelta(days=3650)})

    def _encolar(self, key="stock:TEST-SKU-1:1", payload=None):
        return self.Outbox._encolar("stock.updated", key, payload or {"sku": "TEST-SKU-1", "available": 7})

    def _vencer(self, registro):
        registro.sudo().write({"next_retry_at": fields.Datetime.now() - timedelta(seconds=1)})

    # ------------------------------------------------------------------
    def test_encolado_idempotente(self):
        rec = self._encolar()
        self.assertEqual((rec.state, rec.attempts), ("pendiente", 0))
        self.assertEqual(json.loads(rec.payload_json), {"sku": "TEST-SKU-1", "available": 7})
        self.assertEqual(self._encolar(payload={"sku": "TEST-SKU-1", "available": 99}), rec)
        self.assertEqual(self.Outbox.search_count([("dedupe_key", "=", "stock:TEST-SKU-1:1")]), 1)
        self.assertEqual(json.loads(rec.payload_json)["available"], 7, "El duplicado no reescribe el registro")

    def test_encolado_valida_entrada(self):
        with self.assertRaises(ValueError):
            self.Outbox._encolar("stock.updated", "k1", ["no", "dict"])
        with self.assertRaises(ValueError):
            self.Outbox._encolar("stock.updated", "con espacio", {})
        with self.assertRaises(ValueError):
            self.Outbox._encolar("Stock Updated", "k1", {})
        with self.assertRaises(ValueError):
            self.Outbox._encolar("stock.updated", "k-big", {"x": "a" * (outbox_mod.MAX_PAYLOAD_BYTES + 1)})

    def test_envio_simulado_con_firma_saliente(self):
        rec = self._encolar()
        with patch(POST_PATH, return_value=_response(200)) as post:
            stats = self.Outbox._procesar_lote()
        self.assertEqual(stats, {"omitido": False, "enviados": 1, "fallidos": 0})
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args[0], OUTBOX_URL)
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["timeout"], outbox_mod.HTTP_TIMEOUT)
        body, headers = kwargs["data"], kwargs["headers"]
        self.assertIsInstance(body, bytes)
        self.assertEqual(json.loads(body), {"id": rec.dedupe_key, "type": "stock.updated",
                                            "data": {"sku": "TEST-SKU-1", "available": 7}})
        self.assertEqual(headers[bs.HEADER_EVENT_ID], rec.dedupe_key)
        # Medusa podría verificar la firma con el mismo secreto sobre el cuerpo crudo.
        self.assertEqual(headers[bs.HEADER_SIGNATURE],
                         bs.compute_signature(SECRET, headers[bs.HEADER_TIMESTAMP], body))
        bs.verify_request(headers, body, SECRET)
        self.assertNotIn(SECRET, json.dumps(headers))
        self.assertEqual((rec.state, rec.attempts, rec.last_http_status), ("enviado", 1, 200))
        self.assertTrue(rec.sent_at)
        self.assertFalse(rec.next_retry_at)
        # Ya enviado: el siguiente lote no lo reenvía.
        with patch(POST_PATH, return_value=_response(200)) as post:
            self.Outbox._procesar_lote()
        post.assert_not_called()

    def test_backoff_ante_fallo_sin_perder_registro(self):
        rec = self._encolar()
        antes = fields.Datetime.now()
        with patch(POST_PATH, return_value=_response(500)):
            stats = self.Outbox._procesar_lote()
        self.assertEqual(stats["fallidos"], 1)
        self.assertTrue(rec.exists())
        self.assertEqual((rec.state, rec.attempts, rec.last_error), ("error", 1, "HTTP 500"))
        self.assertGreaterEqual(rec.next_retry_at, antes + timedelta(seconds=60))
        self.assertLessEqual(rec.next_retry_at, fields.Datetime.now() + timedelta(seconds=60))

        # Aún no vence: el cron no lo reintenta.
        with patch(POST_PATH, return_value=_response(200)) as post:
            self.Outbox._procesar_lote()
        post.assert_not_called()
        self.assertEqual(rec.state, "error")

        # Vencido: segundo fallo (error de red) duplica la espera.
        self._vencer(rec)
        antes = fields.Datetime.now()
        with patch(POST_PATH, side_effect=requests.ConnectionError("conexión rechazada 10.0.0.5:9000")):
            self.Outbox._procesar_lote()
        self.assertEqual((rec.state, rec.attempts), ("error", 2))
        self.assertEqual(rec.last_error, "Error de red: ConnectionError")
        self.assertGreaterEqual(rec.next_retry_at, antes + timedelta(seconds=120))

        # Vencido otra vez: ahora Medusa responde 2xx y se marca enviado.
        self._vencer(rec)
        with patch(POST_PATH, return_value=_response(202)):
            self.Outbox._procesar_lote()
        self.assertEqual((rec.state, rec.attempts, rec.last_error), ("enviado", 3, False))

    def test_backoff_exponencial_con_tope(self):
        self.assertEqual([self.Outbox._backoff_seconds(n) for n in range(1, 6)], [60, 120, 240, 480, 960])
        self.assertEqual(self.Outbox._backoff_seconds(30), outbox_mod.BACKOFF_MAX_SECONDS)

    def test_maximo_de_intentos_descarta_sin_borrar(self):
        rec = self._encolar()
        rec.sudo().write({"attempts": outbox_mod.MAX_ATTEMPTS - 1, "state": "error"})
        self._vencer(rec)
        with patch(POST_PATH, return_value=_response(503)):
            self.Outbox._procesar_lote()
        self.assertTrue(rec.exists())
        self.assertEqual((rec.state, rec.attempts), ("descartado", outbox_mod.MAX_ATTEMPTS))
        self.assertFalse(rec.next_retry_at)
        self.assertIn("máximo", rec.last_error)

    def test_sin_configuracion_omite_en_modo_seguro(self):
        rec = self._encolar()
        sin_url = {k: v for k, v in os.environ.items() if k != bs.ENV_OUTBOX_URL}
        sin_secreto = {k: v for k, v in os.environ.items() if k != bs.ENV_OUTBOX_SECRET}
        for nombre, env in (("sin URL", sin_url), ("sin secreto", sin_secreto),
                            ("URL http externa", dict(os.environ, **{bs.ENV_OUTBOX_URL: "http://medusa.test/x"})),
                            ("secreto corto", dict(os.environ, **{bs.ENV_OUTBOX_SECRET: "corto"}))):
            with self.subTest(caso=nombre), patch.dict(os.environ, env, clear=True), \
                    patch(POST_PATH) as post:
                stats = self.Outbox._cron_procesar_outbox()
                self.assertTrue(stats["omitido"])
                post.assert_not_called()
            self.assertEqual((rec.state, rec.attempts), ("pendiente", 0))

    def test_cron_opera_como_usuario_tecnico(self):
        rec = self._encolar()
        with patch(POST_PATH, return_value=_response(200)):
            stats = self.env["suplein.medusa.outbox"]._cron_procesar_outbox()
        self.assertEqual(stats["enviados"], 1)
        self.assertEqual(rec.state, "enviado")
        self.assertEqual(rec.write_uid, self.bridge_user)
        cron = self.env.ref("suplein_medusa_bridge.ir_cron_suplein_medusa_outbox")
        self.assertTrue(cron.active)
        self.assertEqual(cron.code.strip(), "model._cron_procesar_outbox()")
