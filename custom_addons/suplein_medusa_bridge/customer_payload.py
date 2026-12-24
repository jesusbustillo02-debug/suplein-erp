# -*- coding: utf-8 -*-
"""Validación estricta del payload de clientes que envía Medusa (sin dependencias del ORM).

Formato esperado (`POST /suplein/medusa/v1/customers/upsert`):
    {"event_id": "...", "event_type": "customer.upsert",
     "customer": {"id": "cus_...", "email": "...", "first_name": "...", "last_name": "...",
                  "phone": "...", "birthday": "YYYY-MM-DD" (opcional),
                  "address": {"address_1", "address_2", "city", "province",
                                              "postal_code", "country_code"}}}

Cualquier campo desconocido se ignora; tipos o longitudes inválidos -> ValueError (respuesta 400).
Los mensajes de error nunca incluyen los valores recibidos (pueden ser datos personales).
"""
import re
from datetime import date, datetime

import pytz

from odoo.tools import email_normalize

EVENT_TYPE_CUSTOMER_UPSERT = "customer.upsert"
MEDUSA_CUSTOMER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_LIMITES = {"first_name": 128, "last_name": 128, "name": 256, "phone": 32}
_LIMITES_DIRECCION = {"address_1": 128, "address_2": 128, "city": 64, "province": 64,
                      "postal_code": 16, "country_code": 2}
MIN_DIGITOS_TELEFONO = 10
_CELULAR_RE = re.compile(r"3[0-9]{9}")
_FECHA_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
EDAD_MAXIMA = 120


def digitos_telefono(valor):
    """Últimos 10 dígitos del teléfono, o '' si tiene menos de 10."""
    digitos = re.sub(r"\D", "", valor or "")
    return digitos[-MIN_DIGITOS_TELEFONO:] if len(digitos) >= MIN_DIGITOS_TELEFONO else ""


def celular_colombia(valor):
    """Celular colombiano como 10 dígitos (3XXXXXXXXX), con o sin +57; '' si no lo es.

    Más estricto que `digitos_telefono`: un número de otro país con los mismos 10 dígitos finales
    no es el mismo teléfono (importa porque un OTP a ese número da acceso al historial)."""
    if not isinstance(valor, str):
        return ""
    digitos = re.sub(r"[^0-9]", "", valor)
    if digitos.startswith("00"):
        digitos = digitos[2:]
    if len(digitos) == 12 and digitos.startswith("57"):
        digitos = digitos[2:]
    return digitos if _CELULAR_RE.fullmatch(digitos) else ""


def cumpleanos_razonable(fecha):
    """Fecha pasada (hora de Colombia) y de una persona de máximo 120 años."""
    hoy = datetime.now(pytz.timezone("America/Bogota")).date()
    return fecha < hoy and fecha.year >= hoy.year - EDAD_MAXIMA


def _cumpleanos(valor):
    if valor is None or valor == "":
        return None
    if not isinstance(valor, str) or not _FECHA_RE.fullmatch(valor):
        raise ValueError("customer.birthday debe ser YYYY-MM-DD")
    try:
        fecha = date.fromisoformat(valor)
    except ValueError:
        raise ValueError("customer.birthday inválido") from None
    if not cumpleanos_razonable(fecha):
        raise ValueError("customer.birthday fuera de rango")
    return fecha


def _texto(valor, campo, limite):
    if valor is None:
        return ""
    if not isinstance(valor, str):
        raise ValueError("%s debe ser texto" % campo)
    valor = " ".join(valor.split())
    if len(valor) > limite:
        raise ValueError("%s demasiado largo" % campo)
    return valor


def normalizar_cliente(data):
    """Valida el cuerpo completo del webhook y devuelve el cliente normalizado."""
    if not isinstance(data, dict) or data.get("event_type") != EVENT_TYPE_CUSTOMER_UPSERT:
        raise ValueError("event_type inválido")
    res = normalizar_datos_cliente(data.get("customer"))
    # Solo en el upsert: en un pedido, un cumpleaños mal escrito no puede rechazar una venta pagada.
    res["birthday"] = _cumpleanos(data["customer"].get("birthday"))
    return res


def normalizar_datos_cliente(cliente):
    """Valida el objeto `customer` (también el que viene dentro de un pedido)."""
    if not isinstance(cliente, dict):
        raise ValueError("customer debe ser un objeto")
    medusa_id = cliente.get("id")
    if not isinstance(medusa_id, str) or not MEDUSA_CUSTOMER_ID_RE.match(medusa_id):
        raise ValueError("customer.id inválido")

    res = {"medusa_customer_id": medusa_id}
    for campo, limite in _LIMITES.items():
        res[campo] = _texto(cliente.get(campo), "customer.%s" % campo, limite)

    email_raw = _texto(cliente.get("email"), "customer.email", 254)
    res["email"] = ""
    if email_raw:
        normalizado = email_normalize(email_raw, strict=True)
        if not normalizado:
            raise ValueError("customer.email inválido")
        res["email"] = normalizado

    nombre = " ".join(p for p in (res.pop("first_name"), res.pop("last_name")) if p) or res.pop("name", "")
    res.pop("name", None)
    if not nombre and not res["email"]:
        raise ValueError("se requiere nombre o correo")
    res["name"] = nombre or res["email"].split("@")[0]
    res["phone_digits"] = digitos_telefono(res["phone"])

    # Opcional (SEC-03): Medusa certifica que el cliente verificó su correo. Ausente = no verificado
    # (contrato actual de suplein-platform); solo se acepta un booleano real.
    verificado = cliente.get("email_verified")
    if verificado is not None and not isinstance(verificado, bool):
        raise ValueError("customer.email_verified inválido")
    res["email_verified"] = verificado is True and bool(res["email"])

    direccion = cliente.get("address")
    res["address"] = {}
    if direccion is not None:
        if not isinstance(direccion, dict):
            raise ValueError("customer.address debe ser un objeto")
        for campo, limite in _LIMITES_DIRECCION.items():
            valor = _texto(direccion.get(campo), "customer.address.%s" % campo, limite)
            if valor:
                res["address"][campo] = valor
        codigo = res["address"].get("country_code")
        if codigo:
            if not re.match(r"^[A-Za-z]{2}$", codigo):
                raise ValueError("customer.address.country_code inválido")
            res["address"]["country_code"] = codigo.upper()
    return res
