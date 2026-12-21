# -*- coding: utf-8 -*-
"""Webhook de pedidos de WhatsApp (BuilderBot) -> cotización en borrador (sale.order).

Autenticación: token compartido en `X-Suplein-Token` (comparación en tiempo constante) contra la
variable de entorno SUPLEIN_WHATSAPP_WEBHOOK_TOKEN; vacío o ausente = todo se rechaza con 401.
`auth='none'` solo enlaza la base de datos: el trabajo se hace con un cursor propio y el usuario
técnico `user_whatsapp_orders` (sin sudo). Las respuestas de error son genéricas.
"""
import hmac
import json
import logging
import os

from markupsafe import Markup, escape
from werkzeug.exceptions import RequestEntityTooLarge

from odoo import SUPERUSER_ID, api, http
from odoo.http import request
from odoo.modules.registry import Registry

_logger = logging.getLogger(__name__)

ENV_TOKEN = "SUPLEIN_WHATSAPP_WEBHOOK_TOKEN"
HEADER_TOKEN = "X-Suplein-Token"
USER_XMLID = "suplein_whatsapp_orders.user_whatsapp_orders"
MAX_BODY_BYTES = 64 * 1024
DEFAULT_SOURCE = "WhatsApp - BuilderBot"
EXTERNAL_ID_GENERICO = "WPP"
MAX_ITEMS = 100
MAX_QTY = 100000


def _json(status, payload):
    return request.make_json_response(payload, status=status, headers=[("Cache-Control", "no-store")])


class PayloadError(ValueError):
    """Payload rechazado (400). `reason` es un código técnico corto, sin datos personales."""

    def __init__(self, reason, qty_type=None):
        super().__init__(reason)
        self.reason = reason
        self.qty_type = qty_type


def _text(data, key, limit):
    value = data.get(key)
    if value is None:
        return ""
    if isinstance(value, bool):
        raise PayloadError("invalid_field_type:%s" % key)
    if isinstance(value, (int, float)):
        # Algunos bots mandan el teléfono o el id como número.
        value = str(int(value)) if float(value).is_integer() else str(value)
    if not isinstance(value, str):
        raise PayloadError("invalid_field_type:%s" % key)
    return value.strip()[:limit]


def normalizar_telefono(phone):
    """Solo dígitos; quita el prefijo 57 de Colombia (números de 12 dígitos)."""
    digits = "".join(c for c in (phone or "") if c.isdigit())
    if len(digits) == 12 and digits.startswith("57"):
        digits = digits[2:]
    return digits


def _parse_qty(qty):
    """Número > 0 y <= MAX_QTY; acepta strings numéricos ("1", "2.0"). Si no, None."""
    if isinstance(qty, bool):
        return None
    if isinstance(qty, str):
        try:
            qty = float(qty.strip().replace(",", "."))
        except ValueError:
            return None
    if not isinstance(qty, (int, float)) or not 0 < qty <= MAX_QTY:
        return None
    return int(qty) if float(qty).is_integer() else qty


def _items_lista(items):
    if not isinstance(items, list):
        raise PayloadError("items_invalid_type")
    if not 1 <= len(items) <= MAX_ITEMS:
        raise PayloadError("items_empty_or_too_many")
    lineas = []
    for item in items:
        if not isinstance(item, dict):
            raise PayloadError("item_not_object")
        sku = item.get("sku")
        if not isinstance(sku, str) or not sku.strip() or len(sku) > 64:
            raise PayloadError("item_missing_sku")
        qty = _parse_qty(item.get("qty"))
        if qty is None:
            raise PayloadError("item_invalid_qty", qty_type=type(item.get("qty")).__name__)
        lineas.append((sku.strip(), qty))
    return lineas


def _items_planos(items, qty_raw):
    """Formato plano de BuilderBot: items="SKU1, SKU2" y qty="1, 2" (o un solo número)."""
    skus = [s.strip() for s in items.split(",") if s.strip()]
    if not skus:
        raise PayloadError("items_empty")
    if len(skus) > MAX_ITEMS:
        raise PayloadError("items_empty_or_too_many")
    if any(len(s) > 64 for s in skus):
        raise PayloadError("item_missing_sku")
    qty_type = type(qty_raw).__name__
    if isinstance(qty_raw, str):
        partes = [p.strip() for p in qty_raw.split(",") if p.strip()]
    elif qty_raw is None:
        partes = []
    else:
        partes = [qty_raw]
    cantidades = [_parse_qty(p) for p in partes]
    if not cantidades or any(q is None for q in cantidades):
        raise PayloadError("item_invalid_qty", qty_type=qty_type)
    if len(cantidades) == 1:
        cantidades = cantidades * len(skus)
    elif len(cantidades) != len(skus):
        raise PayloadError("items_qty_mismatch", qty_type=qty_type)
    return list(zip(skus, cantidades))


def _validar(data):
    if not isinstance(data, dict):
        raise PayloadError("body_not_object")
    if data.get("phone") in (None, ""):
        raise PayloadError("missing_field:phone")
    phone = normalizar_telefono(_text(data, "phone", 40))
    if not 7 <= len(phone) <= 15:
        raise PayloadError("phone_invalid_length")
    if "items" not in data:
        raise PayloadError("missing_field:items")
    items = data["items"]
    if isinstance(items, str) and not items.strip().startswith("["):
        lineas = _items_planos(items, data.get("qty"))
    else:
        if isinstance(items, str):
            # Algunos bots serializan la lista de objetos como string JSON.
            try:
                items = json.loads(items)
            except ValueError:
                raise PayloadError("items_invalid_type") from None
        lineas = _items_lista(items)
    external_id = _text(data, "external_id", 120)
    if external_id.upper() == EXTERNAL_ID_GENERICO:
        # Valor fijo del bot: no identifica un pedido; cada chat crea su propia cotización.
        external_id = ""
    return {
        "external_id": external_id,
        "source": _text(data, "source", 120) or DEFAULT_SOURCE,
        "customer_name": _text(data, "customer_name", 120),
        "phone": phone,
        "city": _text(data, "city", 80),
        "address": _text(data, "address", 200),
        "payment_method": _text(data, "payment_method", 120),
        "notes": _text(data, "notes", 1000),
        "items": lineas,
    }


def _rechazar(reason, data=None, qty_type=None):
    """Registra el motivo técnico del 400 (sin token ni datos personales) y arma la respuesta."""
    keys = sorted(str(k)[:40] for k in data)[:40] if isinstance(data, dict) else None
    items_type = type(data.get("items")).__name__ if isinstance(data, dict) else None
    _logger.warning("Pedidos WhatsApp: 400 invalid_payload reason=%s keys=%s items_type=%s qty_type=%s",
                    reason, keys, items_type, qty_type)
    return _json(400, {"ok": False, "error": "invalid_payload", "reason": reason})


def _buscar_partner(env, phone):
    Partner = env["res.partner"]
    formas = [phone, "57" + phone, "+57" + phone, "+57 " + phone,
              f"{phone[:3]} {phone[3:6]} {phone[6:]}"]
    partner = Partner.search(["|", ("phone", "in", formas), ("mobile", "in", formas)], limit=1)
    if partner:
        return partner
    # Formatos con espacios/guiones: candidatos por los últimos 4 dígitos, comparados normalizados.
    candidatos = Partner.search(["|", ("phone", "ilike", phone[-4:]), ("mobile", "ilike", phone[-4:])],
                                limit=200)
    for cand in candidatos:
        if phone in (normalizar_telefono(cand.phone), normalizar_telefono(cand.mobile)):
            return cand
    return Partner


def _partner_para(env, datos):
    partner = _buscar_partner(env, datos["phone"])
    if partner:
        faltantes = {}
        if datos["address"] and not partner.street:
            faltantes["street"] = datos["address"]
        if datos["city"] and not partner.city:
            faltantes["city"] = datos["city"]
        if faltantes:
            partner.write(faltantes)
        return partner
    colombia = env.ref("base.co")
    return env["res.partner"].create({
        "name": datos["customer_name"] or "Cliente WhatsApp %s" % datos["phone"],
        "phone": datos["phone"],
        "mobile": datos["phone"],
        "street": datos["address"] or False,
        "city": datos["city"] or False,
        "country_id": colombia.id,
    })


def _respuesta(order, source_name, missing):
    return {
        "ok": True,
        "quotation_id": order.id,
        "quotation_name": order.name,
        "partner_id": order.partner_id.id,
        "amount_total": order.amount_total,
        "source": source_name,
        "missing_skus": missing,
    }


def _crear_cotizacion(env, datos):
    Order = env["sale.order"]
    if datos["external_id"]:
        existente = Order.search([("client_order_ref", "=", datos["external_id"])], limit=1)
        if existente:
            missing = [l.name for l in existente.order_line
                       if l.display_type == "line_note" and l.name.startswith("[SKU no encontrado")]
            return _respuesta(existente, existente.source_id.name or datos["source"], missing), False

    partner = _partner_para(env, datos)
    Source = env["utm.source"]
    source = Source.search([("name", "=ilike", datos["source"])], limit=1) or \
        Source.create({"name": datos["source"]})

    lineas, missing = [], []
    for sku, qty in datos["items"]:
        producto = env["product.product"].search([("default_code", "=ilike", sku)], limit=1)
        if producto:
            lineas.append((0, 0, {"product_id": producto.id, "product_uom_qty": qty}))
        else:
            missing.append(sku)
            qty_txt = ("%g" % qty)
            lineas.append((0, 0, {"display_type": "line_note", "name": "[SKU no encontrado en Odoo: %s x %s]"
                                  % (sku, qty_txt)}))

    partes = []
    for etiqueta, clave in (("Método de pago", "payment_method"), ("Dirección de entrega", "address"),
                            ("Ciudad", "city"), ("Comentarios del bot", "notes")):
        if datos[clave]:
            partes.append(Markup("<p><b>%s:</b> %s</p>") % (etiqueta, escape(datos[clave])))
    nota = Markup("").join(partes)

    order = Order.create({
        "partner_id": partner.id,
        "client_order_ref": datos["external_id"] or False,
        "source_id": source.id,
        "origin": datos["source"],
        "user_id": False,
        "note": nota,
        "order_line": lineas,
    })
    return _respuesta(order, source.name, missing), True


def _avisar_pedido_nuevo(db, uid, order_id, datos):
    """Alerta interna por SMS, si `suplein_sms` está instalado. Corre en otra transacción, con la
    cotización ya guardada: nada de lo que falle aquí puede perderla ni cambiar la respuesta."""
    try:
        with Registry(db).cursor() as cr:
            env = api.Environment(cr, uid, {})
            if "suplein.sms.auto.rule" in env:
                env["suplein.sms.auto.rule"]._suplein_notify_internal_new_order(
                    env["sale.order"].browse(order_id), "internal_order_whatsapp",
                    payment_state_label="Cotizacion",
                    extra={"telefono": datos["phone"], "ciudad": datos["city"]})
    except Exception as exc:  # noqa: BLE001 - el pedido ya está guardado
        _logger.warning("Pedidos WhatsApp: alerta interna no enviada (%s).", type(exc).__name__)


class SupleinWhatsappOrdersController(http.Controller):

    @http.route("/suplein/whatsapp/v1/quotation", type="http", auth="none", methods=["POST"],
                csrf=False, save_session=False, readonly=False)
    def quotation(self, **kwargs):
        httpreq = request.httprequest
        token = os.environ.get(ENV_TOKEN) or ""
        recibido = httpreq.headers.get(HEADER_TOKEN) or ""
        if not token or not hmac.compare_digest(recibido.encode("utf-8"), token.encode("utf-8")):
            _logger.warning("Pedidos WhatsApp: petición rechazada (token).")
            return _json(401, {"ok": False, "error": "unauthorized"})

        length = httpreq.content_length
        if length is not None and length > MAX_BODY_BYTES:
            return _json(413, {"ok": False, "error": "payload_too_large"})
        try:
            raw = httpreq.get_data(cache=True, as_text=False)
        except RequestEntityTooLarge:
            return _json(413, {"ok": False, "error": "payload_too_large"})
        if len(raw) > MAX_BODY_BYTES:
            return _json(413, {"ok": False, "error": "payload_too_large"})

        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return _rechazar("json_decode_error")
        try:
            datos = _validar(body)
        except PayloadError as exc:
            return _rechazar(exc.reason, body, exc.qty_type)

        db = request.db
        if not db:
            return _json(503, {"ok": False, "error": "unavailable"})
        try:
            with Registry(db).cursor() as cr:
                # Solo para resolver el xmlid del usuario técnico; todo lo demás corre con ese usuario.
                uid = api.Environment(cr, SUPERUSER_ID, {})["ir.model.data"]._xmlid_to_res_id(
                    USER_XMLID, raise_if_not_found=False)
                if not uid:
                    return _json(503, {"ok": False, "error": "unavailable"})
                env = api.Environment(cr, uid, {})
                resultado, nueva = _crear_cotizacion(env, datos)
        except Exception:
            _logger.exception("Pedidos WhatsApp: error creando la cotización.")
            return _json(500, {"ok": False, "error": "internal_error"})
        if nueva:
            _avisar_pedido_nuevo(db, uid, resultado["quotation_id"], datos)
        return _json(200, resultado)
