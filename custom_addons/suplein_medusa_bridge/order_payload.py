# -*- coding: utf-8 -*-
"""Validación estricta del pedido web que envía Medusa (`POST /suplein/medusa/v1/orders/create`).

    {"event_id": "...", "event_type": "order.created",
     "order": {"id": "order_...", "display_id": 1001, "currency_code": "cop",
               "customer": {... igual que en customers/upsert ...},
               "items": [{"sku": "PRO-WHE-5LB", "quantity": 1, "unit_price": 189000}],
               "shipping_total": 12000, "total": 201000,
               "coupon_code": "BIENVENIDO10", "payment_ref": "BOLD-...",
               "payment_status": "captured",
               "ambassador_slug": "soyjessb", "ambassador_visitor_hash": "..."}}

- `payment_status` (opcional): `"captured"` (defecto) crea y confirma la orden; `"pending"` la deja en
  cotización (borrador) marcada «Pendiente por confirmar pago». Para confirmarla, Medusa reenvía el
  mismo pedido con **otro** `event_id` y `"captured"` (o el equipo la confirma en Ventas).
- `ambassador_slug` / `ambassador_visitor_hash` (opcionales): usuario y visitante guardados en la cookie
  al entrar por `/e/<slug>`. El código de un embajador llega en `coupon_code` y manda sobre el enlace.
  Un valor inválido se ignora: nunca rechaza un pedido pagado.
- `unit_price` es el **precio final cobrado por unidad** (cupón ya aplicado, IVA incluido si aplica).
- `total` debe coincidir con Σ(cantidad × precio) + envío (tolerancia de 1 COP por redondeo).
- Los mensajes de error nunca incluyen datos personales.
"""
import math
import re

from .ambassador_payload import VISITOR_HASH_RE
from .customer_payload import MEDUSA_CUSTOMER_ID_RE, normalizar_datos_cliente


EVENT_TYPE_ORDER_CREATED = "order.created"
# Mismo formato que product_product.SKU_RE (se define aquí para no importar modelos; un test
# verifica que coincidan).
SKU_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{0,63}$")
MEDUSA_ORDER_ID_RE = MEDUSA_CUSTOMER_ID_RE
TOLERANCIA_COP = 1.0
MAX_ITEMS = 100
MAX_CANTIDAD = 1000
MAX_MONTO = 1_000_000_000
MAX_PUNTOS = 100_000_000
CART_ID_RE = MEDUSA_CUSTOMER_ID_RE
PAGO_PENDIENTE = "pending"
PAGO_CAPTURADO = "captured"
ESTADOS_PAGO = (PAGO_PENDIENTE, PAGO_CAPTURADO)


def _monto(valor, campo):
    if isinstance(valor, bool) or not isinstance(valor, (int, float)) or not math.isfinite(valor):
        raise ValueError("%s debe ser numérico" % campo)
    if valor < 0 or valor > MAX_MONTO:
        raise ValueError("%s fuera de rango" % campo)
    return round(float(valor), 2)


def _texto_opcional(valor, campo, limite):
    if valor is None or valor == "":
        return ""
    if isinstance(valor, int) and not isinstance(valor, bool):
        valor = str(valor)
    if not isinstance(valor, str):
        raise ValueError("%s debe ser texto" % campo)
    valor = valor.strip()
    if len(valor) > limite or not re.match(r"^[\w .:#/-]*$", valor):
        raise ValueError("%s inválido" % campo)
    return valor


def _texto_o_vacio(valor, limite=64):
    return valor if isinstance(valor, str) and len(valor) <= limite else ""


def total_productos(pedido):
    """Lo que debe sumar la orden de Odoo: lo cobrado en Medusa menos el domicilio, que no se
    registra como línea de venta. Ya incluye cupones y el descuento por puntos."""
    return pedido["total"] - pedido["shipping_total"]


def normalizar_pedido(data):
    """Valida el cuerpo completo del webhook y devuelve el pedido normalizado."""
    if not isinstance(data, dict) or data.get("event_type") != EVENT_TYPE_ORDER_CREATED:
        raise ValueError("event_type inválido")
    pedido = data.get("order")
    if not isinstance(pedido, dict):
        raise ValueError("order debe ser un objeto")
    medusa_id = pedido.get("id")
    if not isinstance(medusa_id, str) or not MEDUSA_ORDER_ID_RE.match(medusa_id):
        raise ValueError("order.id inválido")
    moneda = pedido.get("currency_code")
    if moneda is not None and (not isinstance(moneda, str) or moneda.lower() != "cop"):
        raise ValueError("solo se aceptan pedidos en COP")

    lineas = normalizar_items(pedido.get("items"))
    envio = _monto(pedido.get("shipping_total", 0) or 0, "order.shipping_total")
    total = _monto(pedido.get("total"), "order.total")

    # Canje de puntos (Fase 6), opcional: ambos en cero o ambos positivos.
    puntos = pedido.get("points_redeemed", 0) or 0
    if isinstance(puntos, bool) or not isinstance(puntos, int) or not 0 <= puntos <= MAX_PUNTOS:
        raise ValueError("order.points_redeemed inválido")
    descuento = _monto(pedido.get("points_discount_cop", 0) or 0, "order.points_discount_cop")
    if bool(puntos) != bool(descuento):
        raise ValueError("points_redeemed y points_discount_cop van juntos")
    cart_id = pedido.get("cart_id")
    if cart_id is not None and (not isinstance(cart_id, str) or not CART_ID_RE.match(cart_id)):
        raise ValueError("order.cart_id inválido")
    # Estado del pago (opcional): `pending` crea la orden en borrador; `captured` (defecto) la confirma.
    estado_pago = pedido.get("payment_status")
    if estado_pago is None:
        estado_pago = PAGO_CAPTURADO
    if estado_pago not in ESTADOS_PAGO:
        raise ValueError("order.payment_status inválido")

    visitante = _texto_o_vacio(pedido.get("ambassador_visitor_hash"), 128)

    calculado = sum(l["quantity"] * l["unit_price"] for l in lineas) + envio - descuento
    if abs(calculado - total) > TOLERANCIA_COP:
        raise ValueError("order.total no coincide con las líneas, el envío y el descuento por puntos")

    return {
        "medusa_order_id": medusa_id,
        "display_id": _texto_opcional(pedido.get("display_id"), "order.display_id", 32),
        "coupon_code": _texto_opcional(pedido.get("coupon_code"), "order.coupon_code", 64).upper(),
        "payment_ref": _texto_opcional(pedido.get("payment_ref"), "order.payment_ref", 128),
        "customer": normalizar_datos_cliente(pedido.get("customer")),
        "items": lineas,
        "shipping_total": envio,
        "total": total,
        "points_redeemed": puntos,
        "points_discount_cop": descuento,
        "cart_id": cart_id or "",
        "payment_status": estado_pago,
        "ambassador_slug": _texto_o_vacio(pedido.get("ambassador_slug")),
        "ambassador_visitor_hash": visitante if VISITOR_HASH_RE.fullmatch(visitante) else "",
    }


def normalizar_items(items):
    """Líneas del carrito o pedido: `sku`, `quantity` (o `qty`) y `unit_price` neto cobrado."""
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise ValueError("items inválido")
    lineas = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("item inválido")
        sku = item.get("sku")
        if not isinstance(sku, str) or not SKU_RE.match(sku):
            raise ValueError("item.sku inválido")
        cantidad = item.get("quantity", item.get("qty"))
        if isinstance(cantidad, bool) or not isinstance(cantidad, int) or not 1 <= cantidad <= MAX_CANTIDAD:
            raise ValueError("item.quantity inválido")
        lineas.append({"sku": sku, "quantity": cantidad,
                       "unit_price": _monto(item.get("unit_price"), "item.unit_price")})
    return lineas
