# -*- coding: utf-8 -*-
import json
import os
import time
from unittest.mock import patch

from odoo.tests import HttpCase, tagged

from odoo.addons.suplein_medusa_bridge import bridge_security as bs

SECRET = "ping-secret-" + "z" * 40
URL = "/suplein/medusa/v1/ping"


@tagged("post_install", "-at_install")
class TestPingEndpoint(HttpCase):

    def setUp(self):
        super().setUp()
        env_patch = patch.dict(os.environ, {bs.ENV_WEBHOOK_SECRET: SECRET})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.Evento = self.env["suplein.medusa.evento"]

    def _post(self, payload, ts=None, secret=SECRET, raw=None, headers=None):
        body = raw if raw is not None else json.dumps(payload).encode("utf-8")
        ts = int(time.time()) if ts is None else ts
        hdrs = {"Content-Type": "application/json", bs.HEADER_TIMESTAMP: str(ts),
                bs.HEADER_SIGNATURE: bs.compute_signature(secret, ts, body)}
        hdrs.update(headers or {})
        return self.url_open(URL, data=body, headers=hdrs)

    def _eventos(self, event_id):
        return self.Evento.search([("event_id", "=", event_id)])

    def test_ping_valido_y_reintento_idempotente(self):
        payload = {"event_id": "ping-e2e-0001", "event_type": "ping"}
        res = self._post(payload)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"ok": True, "event_id": "ping-e2e-0001", "status": "procesado"})
        self.assertNotIn("Set-Cookie", res.headers)
        evento = self._eventos("ping-e2e-0001")
        self.assertEqual(len(evento), 1)
        self.assertEqual((evento.state, evento.attempts), ("procesado", 1))
        bridge_user = self.env.ref("suplein_medusa_bridge.user_medusa_bridge")
        self.assertEqual(evento.create_uid, bridge_user, "Debe escribir el usuario técnico, no el público")

        # Reintento de Medusa (nueva firma y timestamp, mismo event_id): no se reprocesa.
        res2 = self._post(payload)
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.json()["status"], "duplicado")
        evento.invalidate_recordset()
        self.assertEqual(len(self._eventos("ping-e2e-0001")), 1)
        self.assertEqual((evento.state, evento.attempts), ("procesado", 2))

    def test_firma_invalida_401(self):
        payload = {"event_id": "ping-e2e-bad", "event_type": "ping"}
        res = self._post(payload, secret="otro-secreto-" + "q" * 40)
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.json(), {"ok": False, "error": "unauthorized"})
        res = self._post(payload, headers={bs.HEADER_SIGNATURE: "sha256=" + "0" * 64})
        self.assertEqual(res.status_code, 401)
        self.assertFalse(self._eventos("ping-e2e-bad"))

    def test_secreto_ausente_503(self):
        payload = {"event_id": "ping-e2e-nosecret", "event_type": "ping"}
        env = {k: v for k, v in os.environ.items() if k != bs.ENV_WEBHOOK_SECRET}
        for valor in (None, ""):
            if valor is not None:
                env[bs.ENV_WEBHOOK_SECRET] = valor
            with self.subTest(valor=valor), patch.dict(os.environ, env, clear=True):
                res = self._post(payload, secret="cualquier-" + "w" * 40)
                self.assertEqual(res.status_code, 503)
                self.assertEqual(res.json(), {"ok": False, "error": "unavailable"})
        self.assertFalse(self._eventos("ping-e2e-nosecret"))

    def test_timestamp_fuera_de_ventana_401(self):
        payload = {"event_id": "ping-e2e-stale", "event_type": "ping"}
        # Margen amplio sobre la ventana de 300 s: en una máquina lenta, ±301 s podía caer dentro.
        for delta in (-(bs.MAX_SKEW_SECONDS + 60), bs.MAX_SKEW_SECONDS + 60):
            with self.subTest(delta=delta):
                res = self._post(payload, ts=int(time.time()) + delta)
                self.assertEqual(res.status_code, 401)
        self.assertFalse(self._eventos("ping-e2e-stale"))

    def test_payload_invalido_400(self):
        self.assertEqual(self._post(None, raw=b"no-es-json").status_code, 400)
        self.assertEqual(self._post({"event_id": "ping-e2e-x", "event_type": "order.created"}).status_code, 400)
        self.assertEqual(self._post({"event_id": "con espacios", "event_type": "ping"}).status_code, 400)
        self.assertEqual(self._post({"event_type": "ping"}).status_code, 400)
        self.assertEqual(self._post([1, 2]).status_code, 400)

    def test_cuerpo_demasiado_grande_413(self):
        raw = json.dumps({"event_id": "ping-e2e-big", "event_type": "ping", "pad": "x" * 70000}).encode()
        self.assertEqual(self._post(None, raw=raw).status_code, 413)

    def test_solo_post(self):
        res = self.url_open(URL)
        self.assertIn(res.status_code, (404, 405))
