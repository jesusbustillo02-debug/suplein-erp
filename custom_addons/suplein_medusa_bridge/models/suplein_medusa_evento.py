# -*- coding: utf-8 -*-
"""Bandeja de entrada idempotente de eventos enviados por Medusa v2.

Cada evento se identifica por `event_id` (UNIQUE en PostgreSQL). Un reintento de Medusa con el
mismo `event_id` nunca se procesa dos veces: solo incrementa `attempts`. Las excepciones son un
evento que quedó en `error` o en `revision` (requiere revisión manual), que se vuelven a intentar
con el reintento (Medusa reenvía el cuerpo completo).

No se guarda el payload (puede traer datos personales): solo su SHA-256 para auditoría. El
resumen de error y el resultado nunca incluyen correos, teléfonos, nombres ni direcciones.
"""
import logging
import re

import psycopg2

from odoo import api, fields, models

from ..ambassador_payload import normalizar_solicitud
from ..bridge_security import sanitize_error
from ..customer_payload import normalizar_cliente
from ..order_payload import normalizar_pedido

_logger = logging.getLogger(__name__)

EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
EVENT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_.]{0,63}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

STATUS_PROCESADO = "procesado"
STATUS_DUPLICADO = "duplicado"
STATUS_ERROR = "error"
STATUS_REVISION = "revision"
ESTADOS_REPROCESABLES = ("error", "revision")


class RevisionManual(Exception):
    """El evento no se puede aplicar sin intervención humana (p. ej. posible contacto duplicado).

    El mensaje no debe contener datos personales: solo motivos e ids internos."""


class SupleinMedusaEvento(models.Model):
    _name = "suplein.medusa.evento"
    _description = "Evento recibido de Medusa (bandeja de entrada idempotente)"
    _order = "received_at desc, id desc"
    _rec_name = "event_id"

    # Tipo de evento -> método que lo procesa. Lista blanca explícita (nunca getattr dinámico).
    _HANDLERS = {
        "ping": "_procesar_ping",
        "customer.upsert": "_procesar_customer_upsert",
        "order.created": "_procesar_order_created",
        "ambassador.applied": "_procesar_ambassador_applied",
    }

    event_id = fields.Char(string="ID de evento", required=True, readonly=True)
    event_type = fields.Char(string="Tipo de evento", required=True, readonly=True)
    state = fields.Selection(
        [("recibido", "Recibido"), ("procesado", "Procesado"), ("revision", "Requiere revisión"),
         ("error", "Error")],
        string="Estado", required=True, default="recibido", readonly=True, index=True,
    )
    attempts = fields.Integer(string="Entregas recibidas", default=1, readonly=True)
    received_at = fields.Datetime(string="Recibido", required=True, readonly=True,
                                  default=fields.Datetime.now)
    processed_at = fields.Datetime(string="Procesado el", readonly=True)
    payload_sha256 = fields.Char(string="SHA-256 del cuerpo", readonly=True)
    partner_id = fields.Many2one("res.partner", string="Contacto", readonly=True, index=True,
                                 ondelete="set null")
    sale_order_id = fields.Many2one("sale.order", string="Orden de venta", readonly=True, index=True,
                                    ondelete="set null")
    resultado = fields.Char(string="Resultado", readonly=True,
                            help="Qué hizo el evento (sin datos personales).")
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

    @staticmethod
    def _status(evento):
        return {"procesado": STATUS_PROCESADO, "revision": STATUS_REVISION}.get(evento.state, STATUS_ERROR)

    @api.model
    def _registrar_evento(self, event_id, event_type, payload_sha256=None, data=None):
        """Registra y procesa un evento una sola vez.

        :param data: cuerpo ya validado; se pasa al procesador y **no** se almacena.
        :returns: (registro o vacío, "procesado" | "duplicado" | "revision" | "error")
        """
        self._validar_identificadores(event_id, event_type, payload_sha256)
        existente = self.search([("event_id", "=", event_id)], limit=1)
        if existente:
            return existente._reentrega(data)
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
                return existente._reentrega(data)
            return self.browse(), STATUS_DUPLICADO
        evento._procesar(data)
        return evento, self._status(evento)

    def _reentrega(self, data=None):
        """Reintento de Medusa de un evento ya registrado."""
        self.ensure_one()
        self.write({"attempts": self.attempts + 1})
        if self.state not in ESTADOS_REPROCESABLES:
            return self, STATUS_DUPLICADO
        self._procesar(data)
        return self, self._status(self)

    def _procesar(self, data=None):
        self.ensure_one()
        metodo = self._HANDLERS.get(self.event_type)
        if not metodo:
            self.write({"state": "error",
                        "error_summary": sanitize_error("Tipo de evento no soportado: %s" % self.event_type)})
            return False
        try:
            with self.env.cr.savepoint():
                getattr(self, metodo)(data)
        except RevisionManual as exc:
            _logger.warning("Puente Medusa: evento id=%s (%s) requiere revisión manual.", self.id, self.event_type)
            self.write({"state": "revision", "error_summary": sanitize_error(str(exc))})
            return False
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
    def _procesar_ping(self, data=None):
        """Prueba de túnel de punta a punta: no toca ningún otro modelo."""
        return True

    def _procesar_customer_upsert(self, data=None):
        """Crea o enlaza un contacto desde Medusa sin fusionar ni sobrescribir duplicados."""
        cliente = normalizar_cliente(data)
        partner, resultado = self.env["res.partner"]._medusa_upsert_cliente(cliente)
        self.write({"partner_id": partner.id, "resultado": resultado})
        return True

    def _procesar_ambassador_applied(self, data=None):
        """Postulación de embajador desde la tienda: enlaza o crea el contacto y deja la solicitud
        pendiente de aprobar en Odoo."""
        datos = normalizar_solicitud(data)
        partner, _resultado = self.env["res.partner"]._medusa_upsert_cliente(datos["customer"])
        resultado = self.env["suplein.embajador"]._suplein_medusa_postular(partner, datos["application"])[1]
        self.write({"partner_id": partner.id, "resultado": resultado})
        return True

    def _procesar_order_created(self, data=None):
        """Crea la orden de un pedido web una sola vez (idempotente también por `medusa_order_id`).

        Contacto ambiguo -> RevisionManual (no se crea la orden); SKU inexistente, total distinto o
        cualquier otro fallo -> error. En ambos casos el savepoint del evento revierte todo."""
        pedido = normalizar_pedido(data)
        # El vendedor (Administrador) y el responsable de reventa no son el usuario técnico: sin
        # avisos de «te asignaron», que además exigirían un correo de remitente que el puente no tiene.
        Order = self.env["sale.order"].with_context(mail_auto_subscribe_no_notify=True)
        existente = Order.search([("medusa_order_id", "=", pedido["medusa_order_id"])], limit=1)
        if existente:
            resultado = existente._suplein_medusa_reentrega(pedido)
            self.write({"sale_order_id": existente.id, "partner_id": existente.partner_id.id,
                        "resultado": resultado})
            return True
        partner, resultado_cliente = self.env["res.partner"]._medusa_upsert_cliente(pedido["customer"])
        order = Order._suplein_medusa_crear_pedido(pedido, partner)
        if order.state == "sale":
            reventa = len(order._suplein_medusa_registrar_reventa())
            resultado = "Orden %s creada y confirmada (cliente: %s; reventa: %s)" % (
                order.name, resultado_cliente, reventa)
        else:
            resultado = "Orden %s creada en borrador: pendiente por confirmar pago (cliente: %s)" % (
                order.name, resultado_cliente)
        self.write({"sale_order_id": order.id, "partner_id": partner.id, "resultado": resultado})
        # Solo pedidos nuevos (los reenvíos salen arriba) y al final, cuando ya no queda nada que
        # pueda rechazar la orden. El helper no lanza; `suplein_sms` es opcional para el puente.
        if "suplein.sms.auto.rule" in self.env:
            self.env["suplein.sms.auto.rule"]._suplein_notify_internal_new_order(order, "internal_order_medusa")
        return True
