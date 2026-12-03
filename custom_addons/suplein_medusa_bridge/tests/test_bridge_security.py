# -*- coding: utf-8 -*-
import os
import time
from unittest.mock import patch

from odoo.tests import BaseCase, tagged

from odoo.addons.suplein_medusa_bridge import bridge_security as bs

SECRET = "test-secret-" + "x" * 40


@tagged("post_install", "-at_install")
class TestBridgeSecurity(BaseCase):

    def _headers(self, body, ts, secret=SECRET):
        return {bs.HEADER_TIMESTAMP: str(ts), bs.HEADER_SIGNATURE: bs.compute_signature(secret, ts, body)}

    def test_firma_valida(self):
        now = int(time.time())
        body = b'{"event_id":"evt-1","event_type":"ping"}'
        self.assertEqual(bs.verify_request(self._headers(body, now), body, SECRET, now=now), now)
        # sign_headers produce exactamente lo que verify_request acepta
        self.assertEqual(bs.verify_request(bs.sign_headers(SECRET, body, now=now), body, SECRET, now=now), now)

    def test_firma_invalida_401(self):
        now = int(time.time())
        body = b'{"a":1}'
        casos = [
            (self._headers(b'{"a":2}', now), "cuerpo alterado"),
            (self._headers(body, now, secret="otro-" + "y" * 40), "otro secreto"),
            ({bs.HEADER_TIMESTAMP: str(now)}, "sin firma"),
            ({bs.HEADER_TIMESTAMP: str(now),
              bs.HEADER_SIGNATURE: bs.compute_signature(SECRET, now, body).upper()}, "mayúsculas"),
            ({bs.HEADER_TIMESTAMP: str(now),
              bs.HEADER_SIGNATURE: bs.compute_signature(SECRET, now, body)[len("sha256="):]}, "sin prefijo"),
            # La firma cubre el timestamp: reutilizarla con otra hora falla.
            ({bs.HEADER_TIMESTAMP: str(now + 1),
              bs.HEADER_SIGNATURE: bs.compute_signature(SECRET, now, body)}, "timestamp cambiado"),
        ]
        for headers, caso in casos:
            with self.subTest(caso=caso), self.assertRaises(bs.BridgeAuthError) as ctx:
                bs.verify_request(headers, body, SECRET, now=now)
            self.assertEqual(ctx.exception.status, 401)

    def test_secreto_ausente_fail_closed(self):
        body = b"{}"
        now = int(time.time())
        for valor in (None, "", "   ", "corto"):
            env = {k: v for k, v in os.environ.items() if k != bs.ENV_WEBHOOK_SECRET}
            if valor is not None:
                env[bs.ENV_WEBHOOK_SECRET] = valor
            with self.subTest(valor=valor), patch.dict(os.environ, env, clear=True):
                secret = bs.get_secret(bs.ENV_WEBHOOK_SECRET)
                self.assertIsNone(secret)
                with self.assertRaises(bs.BridgeAuthError) as ctx:
                    bs.verify_request(self._headers(body, now), body, secret, now=now)
                self.assertEqual(ctx.exception.status, 503)
        with self.assertRaises(ValueError):
            bs.compute_signature("", now, body)

    def test_ventana_de_5_minutos(self):
        body = b'{"event_id":"evt-1"}'
        now = 1_800_000_000
        for delta in (-300, -299, 0, 299, 300):
            with self.subTest(delta=delta):
                bs.verify_request(self._headers(body, now + delta), body, SECRET, now=now)
        for delta in (-301, 301, -3600, 86400):
            with self.subTest(delta=delta), self.assertRaises(bs.BridgeAuthError) as ctx:
                bs.verify_request(self._headers(body, now + delta), body, SECRET, now=now)
            self.assertEqual((ctx.exception.status, ctx.exception.reason), (401, "stale_timestamp"))
        for ts in ("", "abc", "-5", "1.5", "9" * 13):
            with self.subTest(ts=ts), self.assertRaises(bs.BridgeAuthError) as ctx:
                bs.verify_request({bs.HEADER_TIMESTAMP: ts, bs.HEADER_SIGNATURE: "sha256=" + "0" * 64},
                                  body, SECRET, now=now)
            self.assertEqual(ctx.exception.status, 401)

    def test_url_de_salida_permitida(self):
        self.assertTrue(bs.outbox_url_allowed("https://api.suplein.com/hooks/odoo"))
        self.assertTrue(bs.outbox_url_allowed("http://localhost:9000/hooks/odoo"))
        self.assertTrue(bs.outbox_url_allowed("http://host.docker.internal:9000/hooks/odoo"))
        for url in ("", "http://api.suplein.com/hooks", "ftp://x.com/a", "https://user:pw@x.com/a",
                    "file:///etc/passwd", "https:///sin-host"):
            with self.subTest(url=url):
                self.assertFalse(bs.outbox_url_allowed(url))

    def test_sanitize_error_sin_pii_ni_secretos(self):
        with patch.dict(os.environ, {bs.ENV_OUTBOX_SECRET: SECRET}):
            texto = bs.sanitize_error(RuntimeError(
                "Cliente ana.perez@example.com tel +57 300 123 4567 cc 1.045.678.901 "
                "url https://medusa.local/x?token=abc secreto=%s" % SECRET))
        self.assertTrue(texto.startswith("RuntimeError:"))
        for prohibido in ("ana.perez", "example.com", "300 123", "4567", "045", "token=abc", SECRET):
            self.assertNotIn(prohibido, texto)
        self.assertIn("[email]", texto)
        self.assertIn("[secreto]", texto)
        largo = bs.sanitize_error("x" * 1000)
        self.assertEqual(len(largo), 240)
        self.assertNotIn("\n", bs.sanitize_error("linea1\nlinea2\r\nlinea3"))
