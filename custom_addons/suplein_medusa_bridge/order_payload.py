# -*- coding: utf-8 -*-
"""Validación estricta del pedido web que envía Medusa (`POST /suplein/medusa/v1/orders/create`).

    {"event_id": "...", "event_type": "order.created",
     "order": {"id": "order_...", "display_id": 1001, "currency_code": "cop",
               "customer": {... igual que en customers/upsert ...},
               "items": [{"sku": "PRO-WHE-5LB", "quantity": 1, "unit_price": 189000}],
               "shipping_total": 12000, "total": 201000,
               "coupon_code": "BIENVENIDO10", "payment_ref": "BOLD-..."}}

- `unit_price` es el **precio final cobrado por unidad** (cupón ya aplicado, IVA incluido si aplica).
- `total` debe coincidir con Σ(cantidad × precio) + envío (tolerancia de 1 COP por redondeo).
- Los mensajes de error nunca incluyen datos personales.
"""
import math
import re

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

    items = pedido.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise ValueError("order.items inválido")
    lineas = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("item inválido")
        sku = item.get("sku")
        if not isinstance(sku, str) or not SKU_RE.match(sku):
            raise ValueError("item.sku inválido")
        cantidad = item.get("quantity")
        if isinstance(cantidad, bool) or not isinstance(cantidad, int) or not 1 <= cantidad <= MAX_CANTIDAD:
            raise ValueError("item.quantity inválido")
        lineas.append({"sku": sku, "quantity": cantidad,
                       "unit_price": _monto(item.get("unit_price"), "item.unit_price")})

    envio = _monto(pedido.get("shipping_total", 0) or 0, "order.shipping_total")
    total = _monto(pedido.get("total"), "order.total")
    calculado = sum(l["quantity"] * l["unit_price"] for l in lineas) + envio
    if abs(calculado - total) > TOLERANCIA_COP:
        raise ValueError("order.total no coincide con las líneas y el envío")

    return {
        "medusa_order_id": medusa_id,
        "display_id": _texto_opcional(pedido.get("display_id"), "order.display_id", 32),
        "coupon_code": _texto_opcional(pedido.get("coupon_code"), "order.coupon_code", 64).upper(),
        "payment_ref": _texto_opcional(pedido.get("payment_ref"), "order.payment_ref", 128),
        "customer": normalizar_datos_cliente(pedido.get("customer")),
        "items": lineas,
        "shipping_total": envio,
        "total": total,
    }
