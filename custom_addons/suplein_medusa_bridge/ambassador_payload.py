# -*- coding: utf-8 -*-
"""Validación de los cuerpos de /ambassadors/* (sin dependencias del ORM).

    apply:    {"event_id": "...", "event_type": "ambassador.applied",
               "customer": {... igual que en customers/upsert ...},
               "application": {"desired_slug", "display_name", "instagram_handle", "tiktok_handle",
                               "city", "whatsapp_phone", "notes"}}          (todos opcionales)
    visit:    {"slug": "soyjessb", "visitor_hash": "<hash diario>", "landing_path": "/producto/x"}
    username: {"medusa_customer_id": "cus_...", "slug": "nuevo-usuario"}
    summary:  {"medusa_customer_id": "cus_..."}   o   {"email": "...", "email_verified": true}

Tipos o longitudes inválidos -> ValueError (400), sin repetir los valores recibidos.
"""
import re
from urllib.parse import urlsplit

from odoo.tools import email_normalize

from .customer_payload import MEDUSA_CUSTOMER_ID_RE, _texto, normalizar_datos_cliente

EVENT_TYPE_AMBASSADOR_APPLIED = "ambassador.applied"
# Hash hexadecimal o base64url. El formato descarta una IP, un correo o un teléfono en claro.
VISITOR_HASH_RE = re.compile(r"[A-Za-z0-9_-]{32,128}")
MAX_LANDING_PATH = 255
_LIMITES_SOLICITUD = {"desired_slug": 64, "display_name": 40, "instagram_handle": 64, "tiktok_handle": 64,
                      "city": 64, "whatsapp_phone": 32, "notes": 1000}


def normalizar_solicitud(data):
    if not isinstance(data, dict) or data.get("event_type") != EVENT_TYPE_AMBASSADOR_APPLIED:
        raise ValueError("event_type inválido")
    solicitud = data.get("application") or {}
    if not isinstance(solicitud, dict):
        raise ValueError("application debe ser un objeto")
    res = {campo: _texto(solicitud.get(campo), "application.%s" % campo, limite)
           for campo, limite in _LIMITES_SOLICITUD.items()}
    if re.search(r"[<>\x00-\x1f\x7f]", res["display_name"]):
        raise ValueError("application.display_name inválido")
    return {"customer": normalizar_datos_cliente(data.get("customer")), "application": res}


def _slug(data):
    slug = data.get("slug")
    if not isinstance(slug, str) or not 1 <= len(slug) <= 64:
        raise ValueError("slug inválido")
    return slug


def normalizar_visita(data):
    if not isinstance(data, dict):
        raise ValueError("cuerpo inválido")
    visitante = data.get("visitor_hash")
    if not isinstance(visitante, str) or not VISITOR_HASH_RE.fullmatch(visitante):
        raise ValueError("visitor_hash inválido")
    ruta = data.get("landing_path") or "/"
    if not isinstance(ruta, str) or not ruta.startswith("/") or ruta.startswith("//") or len(ruta) > 2048:
        raise ValueError("landing_path inválido")
    # Solo la ruta: la consulta puede traer datos personales o identificadores de campaña.
    return {"slug": _slug(data), "visitor_hash": visitante,
            "landing_path": urlsplit(ruta).path[:MAX_LANDING_PATH] or "/"}


def _cliente(data):
    cliente = data.get("medusa_customer_id")
    if not isinstance(cliente, str) or not MEDUSA_CUSTOMER_ID_RE.match(cliente):
        raise ValueError("medusa_customer_id inválido")
    return cliente


def normalizar_cambio_usuario(data):
    if not isinstance(data, dict):
        raise ValueError("cuerpo inválido")
    return {"medusa_customer_id": _cliente(data), "slug": _slug(data)}


def normalizar_resumen(data):
    """El id manda: si viene, el correo se ignora. El correo solo sirve verificado (SEC-03)."""
    if not isinstance(data, dict):
        raise ValueError("cuerpo inválido")
    if data.get("medusa_customer_id") is not None:
        return {"medusa_customer_id": _cliente(data), "email": ""}
    email = email_normalize(_texto(data.get("email"), "email", 254), strict=True)
    if not email or data.get("email_verified") is not True:
        raise ValueError("se requiere medusa_customer_id, o email con email_verified")
    return {"medusa_customer_id": "", "email": email}
