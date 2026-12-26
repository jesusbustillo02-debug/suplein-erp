# -*- coding: utf-8 -*-
"""Helpers privados de solo lectura para renderizar correos HTML de estado de pedido."""

PARAM_EMAIL_LOGO_URL = "suplein_sms.email_logo_url"
_UNSAFE_URL_CHARS = ('"', "'", "<", ">", " ", "\n", "\r", "\t")


def format_puntos(valor):
    """Formatea un entero de puntos con separador de miles estilo Colombia (ej. 1.500)."""
    return "{:,}".format(max(0, int(valor or 0))).replace(",", ".")


def get_email_logo_url(env):
    """Devuelve la URL HTTPS del logo oficial o '' si está vacía o no es una URL HTTPS segura."""
    # sudo acotado: lectura de parámetro propio de configuración de correos.
    raw = (env["ir.config_parameter"].sudo().get_param(PARAM_EMAIL_LOGO_URL) or "").strip()
    if not raw.startswith("https://"):
        return ""
    if any(ch in raw for ch in _UNSAFE_URL_CHARS):
        return ""
    return raw


def get_order_points_info(env, order, partner=None):
    """Devuelve (puntos_ganados, puntos_saldo) como enteros >= 0 para `order` y `partner`.
    Si `suplein_puntos` no está instalado o no existen registros, devuelve 0 sin fallar."""
    ganados = 0
    saldo = 0
    if order and order.id and "suplein.puntos.movimiento" in env:
        # sudo acotado: usuarios de bodega/despacho pueden no tener lectura del libro de puntos;
        # solo se consulta el movimiento de compra asociado a esta orden.
        mov = env["suplein.puntos.movimiento"].sudo().search([
            ("sale_order_id", "=", order.id),
            ("tipo", "=", "compra"),
            ("puntos", ">", 0),
        ], limit=1)
        ganados = max(0, int(mov.puntos or 0))
    target_partner = partner or (order.partner_id if order else None)
    if target_partner:
        commercial = target_partner.commercial_partner_id
        if "suplein_puntos_saldo" in commercial._fields:
            # sudo acotado: lectura del saldo de puntos del cliente para mostrar en el correo.
            saldo = max(0, int(commercial.sudo().suplein_puntos_saldo or 0))
    return ganados, saldo
