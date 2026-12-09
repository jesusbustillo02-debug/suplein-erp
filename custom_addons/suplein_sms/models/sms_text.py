# -*- coding: utf-8 -*-
"""Texto de los SMS: placeholders fijos (sin eval, format ni QWeb) y estimación de segmentos."""
import math
import re

PLACEHOLDERS = ("nombre", "primer_nombre", "puntos", "premium")
_PLACEHOLDER_RE = re.compile(r"\{(%s)\}" % "|".join(PLACEHOLDERS))
_LLAVES_RE = re.compile(r"\{[^{}]*\}")

# Alfabeto GSM 03.38: los caracteres de la tabla extendida ocupan 2 posiciones.
_GSM_BASIC = set(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà")
_GSM_EXT = set("^{}\\[~]|€")


def placeholders_desconocidos(body):
    """Variables mal escritas ({Nombre}, {apellido}). "${...}" es texto literal."""
    return [m.group(0) for m in _LLAVES_RE.finditer(body or "")
            if m.group(0)[1:-1] not in PLACEHOLDERS and (body or "")[:m.start()][-1:] != "$"]


def render(body, partner=None):
    """Sustituye en una sola pasada: un nombre que contenga "{puntos}" no se vuelve a expandir."""
    valores = dict.fromkeys(PLACEHOLDERS, "")
    if partner:
        comercial = partner.commercial_partner_id
        nombre = " ".join((partner.name or "").split())
        valores.update({
            "nombre": nombre,
            "primer_nombre": nombre.split(" ")[0] if nombre else "",
            "puntos": str(comercial.suplein_puntos_saldo or 0),
            "premium": "Suplein Premium" if comercial.suplein_es_premium else "",
        })
    return _PLACEHOLDER_RE.sub(lambda m: valores[m.group(1)], body or "")


def segmentos(text):
    """(caracteres, segmentos): 160/153 en GSM-7 y 70/67 en Unicode."""
    text = text or ""
    if all(c in _GSM_BASIC or c in _GSM_EXT for c in text):
        largo = len(text) + sum(c in _GSM_EXT for c in text)
        simple, parte = 160, 153
    else:
        largo = len(text.encode("utf-16-le")) // 2
        simple, parte = 70, 67
    if not largo:
        return 0, 0
    return len(text), 1 if largo <= simple else math.ceil(largo / parte)
