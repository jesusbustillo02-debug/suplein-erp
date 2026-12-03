# -*- coding: utf-8 -*-
"""Endpoints HTTP del puente Medusa v2 -> Odoo.

`auth="public"` solo sirve para enlazar la petición a la base de datos: la autenticación real es
la firma HMAC-SHA256 con anti-replay (bridge_security.verify_request). El usuario público no tiene
ningún acceso a los modelos del puente; todo se escribe como el usuario técnico del puente
(`with_user`, sin sudo). `csrf=False` porque es un webhook firmado. Las respuestas son genéricas:
nunca exponen secretos, motivos internos ni tracebacks.
"""
import hashlib
import json
import logging

from odoo import http
from odoo.http import request

from ..bridge_security import ENV_WEBHOOK_SECRET, BridgeAuthError, get_secret, verify_request

_logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 64 * 1024
BRIDGE_USER_XMLID = "suplein_medusa_bridge.user_medusa_bridge"


def _json(status, payload):
    return request.make_json_response(payload, status=status, headers=[("Cache-Control", "no-store")])


class SupleinMedusaBridgeController(http.Controller):

    def _leer_y_autenticar(self):
        """Devuelve (cuerpo_crudo, None) o (None, respuesta_de_error)."""
        httpreq = request.httprequest
        length = httpreq.content_length
        if length is not None and length > MAX_BODY_BYTES:
            return None, _json(413, {"ok": False, "error": "payload_too_large"})
        raw = httpreq.get_data(cache=True, as_text=False)
        if len(raw) > MAX_BODY_BYTES:
            return None, _json(413, {"ok": False, "error": "payload_too_large"})
        try:
            verify_request(httpreq.headers, raw, get_secret(ENV_WEBHOOK_SECRET))
        except BridgeAuthError as exc:
            _logger.warning("Puente Medusa: petición rechazada en %s (%s).", httpreq.path, exc.reason)
            error = "unavailable" if exc.status == 503 else "unauthorized"
            return None, _json(exc.status, {"ok": False, "error": error})
        return raw, None

    @http.route("/suplein/medusa/v1/ping", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False)
    def ping(self, **kwargs):
        raw, error = self._leer_y_autenticar()
        if error:
            return error
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return _json(400, {"ok": False, "error": "invalid_json"})
        if not isinstance(data, dict) or data.get("event_type") != "ping":
            return _json(400, {"ok": False, "error": "invalid_payload"})

        bridge_user = request.env.ref(BRIDGE_USER_XMLID, raise_if_not_found=False)
        if not bridge_user:
            _logger.error("Puente Medusa: falta el usuario técnico %s.", BRIDGE_USER_XMLID)
            return _json(503, {"ok": False, "error": "unavailable"})
        Evento = request.env["suplein.medusa.evento"].with_user(bridge_user)
        try:
            with request.env.cr.savepoint():
                evento, status = Evento._registrar_evento(
                    data.get("event_id"), "ping", payload_sha256=hashlib.sha256(raw).hexdigest())
        except ValueError:
            return _json(400, {"ok": False, "error": "invalid_payload"})
        except Exception as exc:  # noqa: BLE001 - respuesta genérica, detalle solo en el log interno
            _logger.error("Puente Medusa: error interno en ping (%s).", type(exc).__name__)
            return _json(500, {"ok": False, "error": "internal_error"})
        _logger.info("Puente Medusa: ping %s -> %s.", evento.id or "-", status)
        # Un evento en error responde 500 para que Medusa lo reintente (el reintento sí se reprocesa).
        return _json(500 if status == "error" else 200,
                     {"ok": status != "error", "event_id": data.get("event_id"), "status": status})
