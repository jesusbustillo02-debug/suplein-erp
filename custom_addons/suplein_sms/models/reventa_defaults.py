# -*- coding: utf-8 -*-
"""Textos por defecto de los avisos de reventa (15, 7 y 0 días). Son los mismos de
`suplein_reventa`, con `{primer_nombre}` en lugar del antiguo `{nombre}` con espacio inicial.
Sirven para "Restaurar texto por defecto"; los datos iniciales (data/) los repiten y un test
comprueba que coinciden."""

REVENTA_STAGES = [("15d", "15 días antes"), ("7d", "7 días antes"), ("0d", "El día que se acaba")]

REVENTA_DEFAULTS = {
    "15d": "Hola {primer_nombre}! Tu {producto} ({servicios} servicios) se acaba en {dias}. "
           "Pide tu recompra a SUPLEIN y no pares tu progreso.",
    "7d": "Hola {primer_nombre}! Te quedan {dias} de {producto} ({servicios} servicios). "
          "Asegura hoy tu recompra con SUPLEIN.",
    "0d": "Hola {primer_nombre}! Hoy se acaba tu {producto} ({servicios} servicios). "
          "Escribenos y te lo reponemos con SUPLEIN.",
}
