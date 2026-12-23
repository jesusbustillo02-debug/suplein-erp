# -*- coding: utf-8 -*-
"""Fechas del programa en hora de Colombia. Los meses se identifican como 'AAAA-MM'."""
import re
from datetime import datetime

import pytz

SUPLEIN_TZ = "America/Bogota"
PERIODO_RE = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")
MESES = ("Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto", "Septiembre", "Octubre",
         "Noviembre", "Diciembre")


def hoy_colombia():
    return datetime.now(pytz.timezone(SUPLEIN_TZ)).date()


def periodo_colombia():
    return hoy_colombia().strftime("%Y-%m")


def nombre_periodo(periodo):
    """'2026-12' -> 'Diciembre 2026' ('' si el formato no es válido)."""
    if not PERIODO_RE.fullmatch(periodo or ""):
        return ""
    return "%s %s" % (MESES[int(periodo[5:]) - 1], periodo[:4])


def rango_utc(periodo):
    """'2026-12' -> [inicio, fin) del mes calendario de Colombia, en UTC sin zona (como guarda Odoo)."""
    anio, mes = map(int, periodo.split("-"))
    tz = pytz.timezone(SUPLEIN_TZ)
    siguiente = (anio + 1, 1) if mes == 12 else (anio, mes + 1)
    return tuple(tz.localize(datetime(a, m, 1)).astimezone(pytz.utc).replace(tzinfo=None)
                 for a, m in ((anio, mes), siguiente))
