# -*- coding: utf-8 -*-
"""Texto de los SMS: placeholders fijos (sin eval, format ni QWeb) y estimación de segmentos."""
import math
import re

PLACEHOLDERS = ("nombre", "primer_nombre", "puntos", "premium")
# Solo las plantillas de reventa (mensajes automáticos de recompra) conocen estas variables.
PLACEHOLDERS_REVENTA = PLACEHOLDERS + ("producto", "dias", "servicios")
MUESTRA = {"nombre": "Maria Perez", "primer_nombre": "Maria", "puntos": "1500",
           "premium": "Suplein Premium"}
MUESTRA_REVENTA = dict(MUESTRA, producto="Whey Protein 2 lb", dias="7 dias", servicios="30")
_LLAVES_RE = re.compile(r"\{[^{}]*\}")

# Alfabeto GSM 03.38: los caracteres de la tabla extendida ocupan 2 posiciones.
_GSM_BASIC = set(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà")
_GSM_EXT = set("^{}\\[~]|€")


def placeholders_desconocidos(body, permitidos=PLACEHOLDERS):
    """Variables mal escritas ({Nombre}, {apellido}). "${...}" es texto literal."""
    return [m.group(0) for m in _LLAVES_RE.finditer(body or "")
            if m.group(0)[1:-1] not in permitidos and (body or "")[:m.start()][-1:] != "$"]


def limpiar_puntuacion(text):
    """Quita el espacio que deja una variable vacía antes de un signo ("Hola !" -> "Hola!")."""
    return re.sub(r"[ \t]+([!,.;:?])", r"\1", text or "")


def render(body, partner=None, extra=None):
    """Sustituye en una sola pasada: un nombre que contenga "{puntos}" no se vuelve a expandir.
    `extra` aporta o reemplaza variables; solo se sustituyen las que tienen valor definido."""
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
    valores.update(extra or {})
    patron = re.compile(r"\{(%s)\}" % "|".join(valores))
    return patron.sub(lambda m: str(valores[m.group(1)]), body or "")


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
