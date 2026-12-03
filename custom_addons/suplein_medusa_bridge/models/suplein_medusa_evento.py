# -*- coding: utf-8 -*-
"""Bandeja de entrada idempotente de eventos enviados por Medusa v2.

Cada evento se identifica por `event_id` (UNIQUE en PostgreSQL). Un reintento de Medusa con el
mismo `event_id` nunca se procesa dos veces: solo incrementa `attempts`. La única excepción es un
evento que quedó en `error`, que se vuelve a intentar con el reintento.

No se guarda el payload (puede traer datos personales): solo su SHA-256 para auditoría.
"""
import logging
import re

import psycopg2

from odoo import api, fields, models

from ..bridge_security import sanitize_error

_logger = logging.getLogger(__name__)

EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
EVENT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_.]{0,63}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

STATUS_PROCESADO = "procesado"
STATUS_DUPLICADO = "duplicado"
STATUS_ERROR = "error"


class SupleinMedusaEvento(models.Model):
    _name = "suplein.medusa.evento"
    _description = "Evento recibido de Medusa (bandeja de entrada idempotente)"
    _order = "received_at desc, id desc"
    _rec_name = "event_id"

    # Tipo de evento -> método que lo procesa. Lista blanca explícita (nunca getattr dinámico).
    _HANDLERS = {
        "ping": "_procesar_ping",
    }

    event_id = fields.Char(string="ID de evento", required=True, readonly=True)
    event_type = fields.Char(string="Tipo de evento", required=True, readonly=True)
    state = fields.Selection(
        [("recibido", "Recibido"), ("procesado", "Procesado"), ("error", "Error")],
        string="Estado", required=True, default="recibido", readonly=True, index=True,
    )
    attempts = fields.Integer(string="Entregas recibidas", default=1, readonly=True)
    received_at = fields.Datetime(string="Recibido", required=True, readonly=True,
                                  default=fields.Datetime.now)
    processed_at = fields.Datetime(string="Procesado el", readonly=True)
    payload_sha256 = fields.Char(string="SHA-256 del cuerpo", readonly=True)
    error_summary = fields.Char(string="Resumen del error", readonly=True,
                                help="Truncado y saneado: sin datos personales ni secretos.")

    _sql_constraints = [
        ("event_id_unique", "UNIQUE(event_id)",
         "Ya existe un evento de Medusa con este ID (idempotencia)."),
    ]

    # ------------------------------------------------------------------
    # API del puente
    # ------------------------------------------------------------------
    @api.model
    def _validar_identificadores(self, event_id, event_type, payload_sha256=None):
        if not isinstance(event_id, str) or not EVENT_ID_RE.match(event_id):
            raise ValueError("event_id inválido")
        if not isinstance(event_type, str) or not EVENT_TYPE_RE.match(event_type):
            raise ValueError("event_type inválido")
        if payload_sha256 is not None and not SHA256_RE.match(payload_sha256):
            raise ValueError("payload_sha256 inválido")

    @api.model
    def _registrar_evento(self, event_id, event_type, payload_sha256=None):
        """Registra y procesa un evento una sola vez.

        :returns: (registro o vacío, "procesado" | "duplicado" | "error")
        """
        self._validar_identificadores(event_id, event_type, payload_sha256)
        existente = self.search([("event_id", "=", event_id)], limit=1)
        if existente:
            return existente._reentrega()
        try:
            with self.env.cr.savepoint():
                evento = self.create({
                    "event_id": event_id,
                    "event_type": event_type,
                    "payload_sha256": payload_sha256,
                })
        except psycopg2.IntegrityError:
            # Carrera: otra petición insertó el mismo event_id y ya confirmó. Nunca se duplica.
            existente = self.search([("event_id", "=", event_id)], limit=1)
            if existente:
                return existente._reentrega()
            return self.browse(), STATUS_DUPLICADO
        evento._procesar()
        return evento, (STATUS_PROCESADO if evento.state == "procesado" else STATUS_ERROR)

    def _reentrega(self):
        """Reintento de Medusa de un evento ya registrado."""
        self.ensure_one()
        self.write({"attempts": self.attempts + 1})
        if self.state != "error":
            return self, STATUS_DUPLICADO
        self._procesar()
        return self, (STATUS_PROCESADO if self.state == "procesado" else STATUS_ERROR)

    def _procesar(self):
        self.ensure_one()
        metodo = self._HANDLERS.get(self.event_type)
        if not metodo:
            self.write({"state": "error",
                        "error_summary": sanitize_error("Tipo de evento no soportado: %s" % self.event_type)})
            return False
        try:
            with self.env.cr.savepoint():
                getattr(self, metodo)()
        except Exception as exc:  # noqa: BLE001 - se registra saneado, nunca el traceback con datos
            _logger.warning("Puente Medusa: evento id=%s (%s) falló: %s",
                            self.id, self.event_type, type(exc).__name__)
            self.write({"state": "error", "error_summary": sanitize_error(exc)})
            return False
        self.write({"state": "procesado", "processed_at": fields.Datetime.now(), "error_summary": False})
        return True

    # ------------------------------------------------------------------
    # Procesadores por tipo de evento
    # ------------------------------------------------------------------
    def _procesar_ping(self):
        """Prueba de túnel de punta a punta: no toca ningún otro modelo."""
        return True
