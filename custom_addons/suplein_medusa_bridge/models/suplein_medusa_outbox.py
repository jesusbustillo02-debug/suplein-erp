# -*- coding: utf-8 -*-
"""Cola de salida de eventos Odoo -> Medusa v2 (stock, precios, estados de pedidos web).

- `dedupe_key` es UNIQUE: encolar dos veces el mismo evento lógico devuelve el registro existente.
- El cron envía lotes vencidos como el usuario técnico del puente (sin sudo), firma cada petición
  con HMAC-SHA256 y, ante un fallo, reprograma con backoff exponencial sin perder el registro.
- Sin `SUPLEIN_MEDUSA_OUTBOX_URL` / `SUPLEIN_MEDUSA_OUTBOX_SECRET` válidos, el cron no falla ni
  marca nada como enviado: omite el envío (modo seguro).
- `last_error` solo guarda un resumen saneado (nunca el cuerpo de la respuesta ni la URL).
"""
import json
import logging
import os
import re
import threading
from datetime import timedelta

import psycopg2
import requests

from odoo import api, fields, models

from ..bridge_security import (
    ENV_OUTBOX_SECRET,
    ENV_OUTBOX_URL,
    HEADER_EVENT_ID,
    get_secret,
    outbox_url_allowed,
    sanitize_error,
    sign_headers,
)
from .suplein_medusa_evento import EVENT_TYPE_RE

_logger = logging.getLogger(__name__)

DEDUPE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,190}$")

BACKOFF_BASE_SECONDS = 60
BACKOFF_MAX_SECONDS = 6 * 3600
MAX_ATTEMPTS = 12
BATCH_SIZE = 50
HTTP_TIMEOUT = 10
MAX_PAYLOAD_BYTES = 256 * 1024


def _dumps(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class SupleinMedusaOutbox(models.Model):
    _name = "suplein.medusa.outbox"
    _description = "Cola de salida hacia Medusa (reintentos con backoff)"
    _order = "id desc"
    _rec_name = "dedupe_key"

    event_type = fields.Char(string="Tipo de evento", required=True, readonly=True)
    dedupe_key = fields.Char(string="Clave de deduplicación", required=True, readonly=True)
    payload_json = fields.Text(string="Payload (JSON)", required=True, readonly=True)
    state = fields.Selection(
        [("pendiente", "Pendiente"), ("enviado", "Enviado"), ("error", "Error (reintentará)"),
         ("descartado", "Descartado")],
        string="Estado", required=True, default="pendiente", readonly=True, index=True,
    )
    attempts = fields.Integer(string="Intentos", default=0, readonly=True)
    next_retry_at = fields.Datetime(string="Próximo intento", readonly=True, index=True,
                                    default=fields.Datetime.now)
    sent_at = fields.Datetime(string="Enviado el", readonly=True)
    last_http_status = fields.Integer(string="Último código HTTP", readonly=True)
    last_error = fields.Char(string="Último error", readonly=True,
                             help="Resumen saneado: sin datos personales, URLs ni secretos.")

    _sql_constraints = [
        ("dedupe_key_unique", "UNIQUE(dedupe_key)",
         "Ya existe un evento en la cola con esta clave de deduplicación."),
    ]

    # ------------------------------------------------------------------
    # Encolado
    # ------------------------------------------------------------------
    @api.model
    def _encolar(self, event_type, dedupe_key, payload):
        """Encola un evento para Medusa. Idempotente por `dedupe_key`."""
        if not isinstance(event_type, str) or not EVENT_TYPE_RE.match(event_type):
            raise ValueError("event_type inválido")
        if not isinstance(dedupe_key, str) or not DEDUPE_KEY_RE.match(dedupe_key):
            raise ValueError("dedupe_key inválida")
        if not isinstance(payload, dict):
            raise ValueError("el payload debe ser un objeto JSON")
        if event_type.startswith("order.") and not payload.get("medusa_order_id"):
            # Regla de oro: un evento de pedido sin id de Medusa sería un pedido manual de Odoo.
            raise ValueError("los eventos de pedido requieren medusa_order_id")
        payload_json = _dumps(payload)
        if len(payload_json.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise ValueError("payload demasiado grande")

        existente = self.search([("dedupe_key", "=", dedupe_key)], limit=1)
        if existente:
            return existente
        try:
            with self.env.cr.savepoint():
                return self.create({
                    "event_type": event_type,
                    "dedupe_key": dedupe_key,
                    "payload_json": payload_json,
                })
        except psycopg2.IntegrityError:
            return self.search([("dedupe_key", "=", dedupe_key)], limit=1)

    # ------------------------------------------------------------------
    # Envío
    # ------------------------------------------------------------------
    @api.model
    def _backoff_seconds(self, attempts):
        """60 s, 120 s, 240 s... con tope de 6 h."""
        return min(BACKOFF_BASE_SECONDS * (2 ** max(attempts - 1, 0)), BACKOFF_MAX_SECONDS)

    @api.model
    def _get_outbox_config(self):
        url = (os.environ.get(ENV_OUTBOX_URL) or "").strip()
        secret = get_secret(ENV_OUTBOX_SECRET)
        if not url or not secret or not outbox_url_allowed(url):
            return None
        return {"url": url, "secret": secret}

    @api.model
    def _cron_procesar_outbox(self):
        """Punto de entrada del cron: baja privilegios al usuario técnico del puente."""
        bridge_user = self.env.ref("suplein_medusa_bridge.user_medusa_bridge", raise_if_not_found=False)
        if not bridge_user:
            _logger.warning("Puente Medusa: falta el usuario técnico; la cola de salida no se procesa.")
            return {"omitido": True, "enviados": 0, "fallidos": 0}
        auto_commit = not getattr(threading.current_thread(), "testing", False)
        return self.with_user(bridge_user)._procesar_lote(auto_commit=auto_commit)

    @api.model
    def _procesar_lote(self, limit=BATCH_SIZE, auto_commit=False):
        config = self._get_outbox_config()
        if not config:
            _logger.info("Puente Medusa: %s / %s ausentes o inválidos; envío omitido (modo seguro).",
                         ENV_OUTBOX_URL, ENV_OUTBOX_SECRET)
            return {"omitido": True, "enviados": 0, "fallidos": 0}
        ahora = fields.Datetime.now()
        lote = self.search([
            ("state", "in", ("pendiente", "error")),
            "|", ("next_retry_at", "=", False), ("next_retry_at", "<=", ahora),
        ], order="next_retry_at asc, id asc", limit=limit)
        enviados = fallidos = 0
        for registro in lote:
            if registro._enviar(config):
                enviados += 1
            else:
                fallidos += 1
            if auto_commit:
                # Confirma cada envío al momento: un fallo posterior no debe reenviar lo ya aceptado.
                self.env.cr.commit()
        if lote:
            _logger.info("Puente Medusa: cola de salida, %s enviados, %s fallidos.", enviados, fallidos)
        return {"omitido": False, "enviados": enviados, "fallidos": fallidos}

    def _enviar(self, config):
        self.ensure_one()
        body = _dumps({
            "id": self.dedupe_key,
            "type": self.event_type,
            "data": json.loads(self.payload_json),
        }).encode("utf-8")
        headers = {"Content-Type": "application/json", HEADER_EVENT_ID: self.dedupe_key}
        headers.update(sign_headers(config["secret"], body))
        intentos = self.attempts + 1
        try:
            response = requests.post(config["url"], data=body, headers=headers,
                                     timeout=HTTP_TIMEOUT, allow_redirects=False)
        except requests.RequestException as exc:
            return self._registrar_fallo(intentos, "Error de red: %s" % type(exc).__name__, False)
        status = response.status_code
        if 200 <= status < 300:
            self.write({
                "state": "enviado",
                "attempts": intentos,
                "sent_at": fields.Datetime.now(),
                "next_retry_at": False,
                "last_http_status": status,
                "last_error": False,
            })
            return True
        return self._registrar_fallo(intentos, "HTTP %s" % status, status)

    def _registrar_fallo(self, intentos, mensaje, status):
        self.ensure_one()
        vals = {"attempts": intentos, "last_http_status": status or False}
        if intentos >= MAX_ATTEMPTS:
            vals.update({"state": "descartado", "next_retry_at": False,
                         "last_error": sanitize_error("%s (máximo de %s intentos)" % (mensaje, MAX_ATTEMPTS))})
        else:
            espera = self._backoff_seconds(intentos)
            vals.update({"state": "error",
                         "next_retry_at": fields.Datetime.now() + timedelta(seconds=espera),
                         "last_error": sanitize_error(mensaje)})
        self.write(vals)
        _logger.warning("Puente Medusa: envío id=%s falló (%s), intento %s.", self.id, vals["last_error"], intentos)
        return False
