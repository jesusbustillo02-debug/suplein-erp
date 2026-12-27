# -*- coding: utf-8 -*-
"""Inicialización idempotente del Centro Unificado de Notificaciones SUPLEIN."""
import logging

_logger = logging.getLogger(__name__)


def post_init_hook(env):
    """Configura el canal # SUPLEIN Notificaciones, baseline de stock/promos y limpia stock_sms IAP."""
    service = env["suplein.notificacion.service"].sudo()
    channel = service._ensure_channel()
    _logger.info("suplein_notificaciones: canal #%s listo (id=%s).", channel.name, channel.id)

    stock_count = service._init_stock_baseline()
    promo_count = service._init_promo_baseline()
    _logger.info(
        "suplein_notificaciones: baseline inicializado sin alertas (%s productos stock, %s promos).",
        stock_count,
        promo_count,
    )

    # Desactivar SMS nativo de Odoo IAP en entregas (evita «Error de SMS: Transferir» sin tocar suplein_sms).
    Company = env["res.company"].sudo()
    if "stock_move_sms_validation" in Company._fields:
        companies = Company.search([("stock_move_sms_validation", "=", True)])
        if companies:
            companies.write({"stock_move_sms_validation": False})
            _logger.info(
                "suplein_notificaciones: stock_move_sms_validation desactivado en %s compañía(s).",
                len(companies),
            )
