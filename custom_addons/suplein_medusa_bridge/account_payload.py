# -*- coding: utf-8 -*-
"""Validación de los cuerpos de la cuenta del cliente (Fase 2A), sin dependencias del ORM.

    customers/phone-lookup:    {"phone", "medusa_customer_id"}
    customers/phone-link:      {"medusa_customer_id", "phone", "otp_verified": bool, "email"?, "name"?}
    customers/orders-history:  {"medusa_customer_id", "limit"?}
    missions/status:           {"medusa_customer_id"}
    missions/claim:            {"medusa_customer_id", "mission_id", "secret_code"?}
    customers/referral/apply:  {"medusa_customer_id", "referral_code"}

Un celular o un código mal escritos no son un cuerpo inválido: llegan vacíos al modelo, que
responde su propio error. Los mensajes nunca incluyen los valores recibidos.
"""
from odoo.tools import email_normalize

from .customer_payload import MEDUSA_CUSTOMER_ID_RE, _texto, celular_colombia

HISTORIAL_DEFECTO = 20
HISTORIAL_MAXIMO = 50


def _cuenta(data):
    if not isinstance(data, dict):
        raise ValueError("cuerpo inválido")
    medusa_id = data.get("medusa_customer_id")
    if not isinstance(medusa_id, str) or not MEDUSA_CUSTOMER_ID_RE.fullmatch(medusa_id):
        raise ValueError("medusa_customer_id inválido")
    return {"medusa_customer_id": medusa_id}


def normalizar_cuenta(data):
    return _cuenta(data)


def normalizar_telefono(data):
    return dict(_cuenta(data), phone=celular_colombia(data.get("phone")))


def normalizar_enlace_telefono(data):
    res = normalizar_telefono(data)
    if not isinstance(data.get("otp_verified"), bool):
        raise ValueError("otp_verified debe ser booleano")
    res["otp_verified"] = data["otp_verified"]
    res["name"] = _texto(data.get("name"), "name", 256)
    email = _texto(data.get("email"), "email", 254)
    res["email"] = email_normalize(email, strict=True) if email else ""
    if email and not res["email"]:
        raise ValueError("email inválido")
    return res


def normalizar_historial(data):
    res = _cuenta(data)
    limite = data.get("limit")
    if limite is None:
        limite = HISTORIAL_DEFECTO
    if isinstance(limite, bool) or not isinstance(limite, int) or limite < 1:
        raise ValueError("limit inválido")
    res["limit"] = min(limite, HISTORIAL_MAXIMO)
    return res


def normalizar_reclamo(data):
    return dict(_cuenta(data), mission_id=_texto(data.get("mission_id"), "mission_id", 64),
                secret_code=_texto(data.get("secret_code"), "secret_code", 64))


def normalizar_referido(data):
    return dict(_cuenta(data), referral_code=_texto(data.get("referral_code"), "referral_code", 64).upper())
