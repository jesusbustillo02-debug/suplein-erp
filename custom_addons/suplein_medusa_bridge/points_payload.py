# -*- coding: utf-8 -*-
"""Validación de los cuerpos de /points/quote, /points/reserve y /points/release (Fase 6).

    quote:   {"medusa_customer_id": "cus_...", "cart_id": "cart_..." (opcional),
              "items": [{"sku": "...", "qty": 1, "unit_price": 90000}]}
    reserve: {"medusa_customer_id": "cus_...", "cart_id": "cart_...", "points": 30000,
              "items": [...]}
    release: {"cart_id": "cart_...", "medusa_customer_id": "cus_..." (opcional)}

`unit_price` es el precio neto por unidad ya con cupón (lo que se cobraría sin puntos).
"""
from .customer_payload import MEDUSA_CUSTOMER_ID_RE
from .order_payload import CART_ID_RE, MAX_PUNTOS, normalizar_items


def _id(valor, campo, regex, requerido=True):
    if valor is None and not requerido:
        return ""
    if not isinstance(valor, str) or not regex.match(valor):
        raise ValueError("%s inválido" % campo)
    return valor


def normalizar_cotizacion(data):
    if not isinstance(data, dict):
        raise ValueError("cuerpo inválido")
    return {
        "medusa_customer_id": _id(data.get("medusa_customer_id"), "medusa_customer_id", MEDUSA_CUSTOMER_ID_RE),
        "cart_id": _id(data.get("cart_id"), "cart_id", CART_ID_RE, requerido=False),
        "items": normalizar_items(data.get("items")),
    }


def normalizar_reserva(data):
    res = normalizar_cotizacion(data)
    if not res["cart_id"]:
        raise ValueError("cart_id requerido")
    puntos = data.get("points")
    if isinstance(puntos, bool) or not isinstance(puntos, int) or not 1 <= puntos <= MAX_PUNTOS:
        raise ValueError("points inválido")
    res["points"] = puntos
    return res


def normalizar_liberacion(data):
    if not isinstance(data, dict):
        raise ValueError("cuerpo inválido")
    return {
        "cart_id": _id(data.get("cart_id"), "cart_id", CART_ID_RE),
        "medusa_customer_id": _id(data.get("medusa_customer_id"), "medusa_customer_id",
                                  MEDUSA_CUSTOMER_ID_RE, requerido=False),
    }
