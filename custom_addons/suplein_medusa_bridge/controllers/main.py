# -*- coding: utf-8 -*-
"""Endpoints HTTP del puente Medusa v2 -> Odoo.

`auth="public"` solo sirve para enlazar la petición a la base de datos: la autenticación real es
la firma HMAC-SHA256 con anti-replay (bridge_security.verify_request). El usuario público no tiene
ningún acceso a los modelos del puente; todo se escribe como el usuario técnico del puente
(`with_user`, sin sudo). `csrf=False` porque es un webhook firmado. Las respuestas son genéricas:
nunca exponen secretos, motivos internos, datos personales ni tracebacks.

Códigos: 200 procesado/duplicado · 400 JSON o payload inválido · 401 firma · 403 falta OTP · 409 requiere revisión
manual (p. ej. posible contacto duplicado; Medusa puede reintentar más tarde) · 413 · 500 error
(reintentar) · 503 puente sin configurar.
"""
import hashlib
import json
import logging
import re
from datetime import datetime, timezone

from psycopg2 import OperationalError
from werkzeug.exceptions import RequestEntityTooLarge

from odoo import http
from odoo.exceptions import ValidationError
from odoo.http import request

from ..account_payload import (
    normalizar_cuenta, normalizar_enlace_telefono, normalizar_historial, normalizar_reclamo, normalizar_referido,
    normalizar_telefono)
from ..ambassador_payload import (
    EVENT_TYPE_AMBASSADOR_APPLIED, normalizar_cambio_usuario, normalizar_resumen, normalizar_solicitud,
    normalizar_visita)
from ..bridge_security import ENV_WEBHOOK_SECRET, BridgeAuthError, get_secret, verify_request
from ..customer_payload import EVENT_TYPE_CUSTOMER_UPSERT, normalizar_cliente
from ..order_payload import EVENT_TYPE_ORDER_CREATED, normalizar_pedido
from ..points_payload import normalizar_cotizacion, normalizar_liberacion, normalizar_reserva

_logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 64 * 1024
# Tope de lectura por ruta (SEC-08): un byte más que el máximo permitido, así un cuerpo chunked
# demasiado grande se detecta (len > MAX_BODY_BYTES -> 413) sin leer el resto a memoria.
MAX_LECTURA_BYTES = MAX_BODY_BYTES + 1
BRIDGE_USER_XMLID = "suplein_medusa_bridge.user_medusa_bridge"
HTTP_POR_STATUS = {"procesado": 200, "duplicado": 200, "revision": 409, "error": 500}
SKU_RE = re.compile(r"^[A-Z0-9][A-Z0-9._-]{0,63}$")
MAX_PRECIO_COP = 10 ** 9


def _parse_iso_utc(valor, campo):
    """Parsea una fecha ISO-8601 a datetime UTC naive (sin microsegundos), o None."""
    if valor is None:
        return None
    if not isinstance(valor, str) or len(valor) > 40:
        raise ValueError(campo)
    try:
        dt = datetime.fromisoformat(valor.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise ValueError(campo) from None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.replace(microsecond=0)


def _normalizar_promo(data):
    """Valida el cuerpo de `catalog/promo` -> (sku, precio entero o None, inicio UTC o None, fin UTC o None)."""
    if not isinstance(data, dict):
        raise ValueError("payload")
    sku = data.get("sku")
    if not isinstance(sku, str) or not SKU_RE.match(sku):
        raise ValueError("sku")
    if "promo_price_cop" not in data:
        raise ValueError("promo_price_cop")
    precio = data["promo_price_cop"]
    if isinstance(precio, bool) or not (precio is None or isinstance(precio, (int, float))):
        raise ValueError("promo_price_cop")
    if precio is not None:
        if isinstance(precio, float) and not precio.is_integer():
            raise ValueError("promo_price_cop")
        precio = int(precio)
        if precio < 0 or precio > MAX_PRECIO_COP:
            raise ValueError("promo_price_cop")
    inicio = _parse_iso_utc(data.get("promo_starts_at"), "promo_starts_at")
    fin = _parse_iso_utc(data.get("promo_ends_at"), "promo_ends_at")
    return sku, precio, inicio, fin


def _json(status, payload):
    return request.make_json_response(payload, status=status, headers=[("Cache-Control", "no-store")])


class SupleinMedusaBridgeController(http.Controller):

    def _leer_y_autenticar(self):
        """Devuelve (cuerpo_crudo, None) o (None, respuesta_de_error)."""
        httpreq = request.httprequest
        length = httpreq.content_length
        if length is not None and length > MAX_BODY_BYTES:
            return None, _json(413, {"ok": False, "error": "payload_too_large"})
        try:
            # La ruta fija max_content_length: con Transfer-Encoding chunked werkzeug no lee más de
            # MAX_LECTURA_BYTES (o lanza 413), sin cargar el resto del cuerpo en memoria (SEC-08).
            raw = httpreq.get_data(cache=True, as_text=False)
        except RequestEntityTooLarge:
            return None, _json(413, {"ok": False, "error": "payload_too_large"})
        if len(raw) > MAX_BODY_BYTES:
            return None, _json(413, {"ok": False, "error": "payload_too_large"})
        try:
            verify_request(httpreq.headers, raw, get_secret(ENV_WEBHOOK_SECRET))
        except BridgeAuthError as exc:
            _logger.warning("Puente Medusa: petición rechazada en %s (%s).", httpreq.path, exc.reason)
            error = "unavailable" if exc.status == 503 else "unauthorized"
            return None, _json(exc.status, {"ok": False, "error": error})
        return raw, None

    def _atender(self, event_type, validar):
        """Autentica, valida y registra el evento una sola vez como el usuario técnico."""
        raw, error = self._leer_y_autenticar()
        if error:
            return error
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return _json(400, {"ok": False, "error": "invalid_json"})
        if not isinstance(data, dict) or data.get("event_type") != event_type:
            return _json(400, {"ok": False, "error": "invalid_payload"})
        try:
            validar(data)
        except ValueError:
            return _json(400, {"ok": False, "error": "invalid_payload"})

        bridge_user = request.env.ref(BRIDGE_USER_XMLID, raise_if_not_found=False)
        if not bridge_user:
            _logger.error("Puente Medusa: falta el usuario técnico %s.", BRIDGE_USER_XMLID)
            return _json(503, {"ok": False, "error": "unavailable"})
        Evento = request.env["suplein.medusa.evento"].with_user(bridge_user)
        # La compañía se lee ya como el usuario técnico (el usuario público no puede leer usuarios).
        Evento = Evento.with_context(allowed_company_ids=[Evento.env.user.company_id.id])
        try:
            with request.env.cr.savepoint():
                evento, status = Evento._registrar_evento(
                    data.get("event_id"), event_type,
                    payload_sha256=hashlib.sha256(raw).hexdigest(), data=data)
        except ValueError:
            return _json(400, {"ok": False, "error": "invalid_payload"})
        except Exception as exc:  # noqa: BLE001 - respuesta genérica, detalle solo en el log interno
            _logger.error("Puente Medusa: error interno en %s (%s).", event_type, type(exc).__name__)
            return _json(500, {"ok": False, "error": "internal_error"})
        _logger.info("Puente Medusa: %s %s -> %s.", event_type, evento.id or "-", status)
        # error -> 500 para que Medusa reintente (el reintento sí se reprocesa);
        # revision -> 409: no se aplicó; se reprocesa cuando Medusa lo reintente tras la revisión.
        return _json(HTTP_POR_STATUS.get(status, 500),
                     {"ok": status in ("procesado", "duplicado"), "event_id": data.get("event_id"),
                      "status": status})

    @http.route("/suplein/medusa/v1/ping", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def ping(self, **kwargs):
        return self._atender("ping", lambda data: None)

    @http.route("/suplein/medusa/v1/customers/upsert", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def customers_upsert(self, **kwargs):
        return self._atender(EVENT_TYPE_CUSTOMER_UPSERT, normalizar_cliente)

    @http.route("/suplein/medusa/v1/orders/create", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def orders_create(self, **kwargs):
        return self._atender(EVENT_TYPE_ORDER_CREATED, normalizar_pedido)

    # ------------------------------------------------------------------
    # Puntos en el checkout (Fase 6): consultas firmadas sin bandeja de entrada.
    # ------------------------------------------------------------------
    def _atender_directo(self, validar, metodo, modelo="suplein.medusa.points.reservation"):
        """Firma HMAC + validación + ejecución como usuario técnico. Sin evento: la cotización es de
        solo lectura y las demás operaciones son idempotentes (por `cart_id`, por visitante y día, o
        por el usuario pedido)."""
        raw, error = self._leer_y_autenticar()
        if error:
            return error
        try:
            datos = validar(json.loads(raw.decode("utf-8")))
        except (UnicodeDecodeError, ValueError):
            return _json(400, {"ok": False, "error": "invalid_payload"})
        bridge_user = request.env.ref(BRIDGE_USER_XMLID, raise_if_not_found=False)
        if not bridge_user:
            _logger.error("Puente Medusa: falta el usuario técnico %s.", BRIDGE_USER_XMLID)
            return _json(503, {"ok": False, "error": "unavailable"})
        Modelo = request.env[modelo].with_user(bridge_user)
        Modelo = Modelo.with_context(allowed_company_ids=[Modelo.env.user.company_id.id])
        try:
            with request.env.cr.savepoint():
                status, cuerpo = getattr(Modelo, metodo)(datos)
        except Exception as exc:  # noqa: BLE001 - respuesta genérica, detalle solo en el log interno
            if isinstance(exc, OperationalError):
                raise  # conflictos de concurrencia: Odoo reintenta la petición completa
            _logger.error("Puente Medusa: error interno en %s (%s).", metodo, type(exc).__name__)
            return _json(500, {"ok": False, "error": "internal_error"})
        return _json(status, cuerpo)

    @http.route("/suplein/medusa/v1/points/quote", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def points_quote(self, **kwargs):
        return self._atender_directo(normalizar_cotizacion, "_api_cotizar")

    @http.route("/suplein/medusa/v1/points/reserve", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def points_reserve(self, **kwargs):
        return self._atender_directo(normalizar_reserva, "_api_reservar")

    @http.route("/suplein/medusa/v1/points/release", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def points_release(self, **kwargs):
        return self._atender_directo(normalizar_liberacion, "_api_liberar")

    # ------------------------------------------------------------------
    # Embajadores
    # ------------------------------------------------------------------
    @http.route("/suplein/medusa/v1/ambassadors/apply", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def ambassadors_apply(self, **kwargs):
        return self._atender(EVENT_TYPE_AMBASSADOR_APPLIED, normalizar_solicitud)

    @http.route("/suplein/medusa/v1/ambassadors/visit", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def ambassadors_visit(self, **kwargs):
        return self._atender_directo(normalizar_visita, "_api_registrar_visita", "suplein.embajador")

    @http.route("/suplein/medusa/v1/ambassadors/username", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def ambassadors_username(self, **kwargs):
        return self._atender_directo(normalizar_cambio_usuario, "_api_cambiar_usuario", "suplein.embajador")

    @http.route("/suplein/medusa/v1/ambassadors/summary", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def ambassadors_summary(self, **kwargs):
        return self._atender_directo(normalizar_resumen, "_api_resumen", "suplein.embajador")

    # ------------------------------------------------------------------
    # Cuenta del cliente: teléfono con OTP, historial, misiones y referidos (Fase 2A)
    # ------------------------------------------------------------------
    @http.route("/suplein/medusa/v1/customers/phone-lookup", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def customers_phone_lookup(self, **kwargs):
        return self._atender_directo(normalizar_telefono, "_api_telefono_consultar", "res.partner")

    @http.route("/suplein/medusa/v1/customers/phone-link", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def customers_phone_link(self, **kwargs):
        return self._atender_directo(normalizar_enlace_telefono, "_api_telefono_enlazar", "res.partner")

    @http.route("/suplein/medusa/v1/customers/orders-history", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def customers_orders_history(self, **kwargs):
        return self._atender_directo(normalizar_historial, "_api_historial", "res.partner")

    @http.route("/suplein/medusa/v1/customers/referral/apply", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def customers_referral_apply(self, **kwargs):
        return self._atender_directo(normalizar_referido, "_api_aplicar_referido", "suplein.puntos.mision.log")

    @http.route("/suplein/medusa/v1/missions/status", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def missions_status(self, **kwargs):
        return self._atender_directo(normalizar_cuenta, "_api_misiones", "suplein.puntos.mision.log")

    @http.route("/suplein/medusa/v1/missions/claim", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def missions_claim(self, **kwargs):
        return self._atender_directo(normalizar_reclamo, "_api_reclamar", "suplein.puntos.mision.log")

    # ------------------------------------------------------------------
    # Promoción editada en Medusa Admin: Medusa -> Odoo, sin bucle hacia la cola de salida.
    # ------------------------------------------------------------------
    @http.route("/suplein/medusa/v1/catalog/promo", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False, max_content_length=MAX_LECTURA_BYTES)
    def catalog_promo(self, **kwargs):
        raw, error = self._leer_y_autenticar()
        if error:
            return error
        try:
            sku, precio, inicio, fin = _normalizar_promo(json.loads(raw.decode("utf-8")))
        except (UnicodeDecodeError, ValueError):
            return _json(400, {"ok": False, "error": "invalid_payload"})
        if not precio and (inicio or fin):
            return _json(400, {"ok": False, "error": "invalid_payload",
                               "message": "promo_starts_at y promo_ends_at requieren promo_price_cop"})
        if inicio and fin and inicio >= fin:
            return _json(400, {"ok": False, "error": "invalid_payload",
                               "message": "promo_starts_at debe ser anterior a promo_ends_at"})
        bridge_user = request.env.ref(BRIDGE_USER_XMLID, raise_if_not_found=False)
        if not bridge_user:
            _logger.error("Puente Medusa: falta el usuario técnico %s.", BRIDGE_USER_XMLID)
            return _json(503, {"ok": False, "error": "unavailable"})
        Product = request.env["product.product"].with_user(bridge_user)
        Product = Product.with_context(allowed_company_ids=[Product.env.user.company_id.id])
        product = Product.search([("default_code", "=", sku)], limit=1)
        if not product:
            return _json(404, {"ok": False, "error": "sku_not_found"})
        if product.type == "service":
            return _json(400, {"ok": False, "error": "invalid_payload",
                               "message": "Los servicios no admiten precio en promoción"})
        try:
            with request.env.cr.savepoint():
                aplicado = product._suplein_aplicar_promo_medusa(precio, fin, inicio)
        except ValidationError as exc:
            return _json(400, {"ok": False, "error": "invalid_payload",
                               "message": str(exc.args[0])[:300]})
        except Exception as exc:  # noqa: BLE001 - respuesta genérica, detalle solo en el log interno
            if isinstance(exc, OperationalError):
                raise  # conflictos de concurrencia: Odoo reintenta la petición completa
            _logger.error("Puente Medusa: error interno en catalog/promo (%s).", type(exc).__name__)
            return _json(500, {"ok": False, "error": "internal_error"})
        _logger.info("Puente Medusa: promo aplicada a %s desde Medusa.", sku)
        return _json(200, dict(aplicado, ok=True, sku=sku))
