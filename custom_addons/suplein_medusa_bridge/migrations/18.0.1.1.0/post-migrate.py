# -*- coding: utf-8 -*-
"""Fase 2: estado inicial de `suplein_publicar_web` en bases ya instaladas.

Solo escribe el flag booleano (idempotente): nunca precios, stock, ventas ni puntos. El índice único
parcial de SKU lo crea `product.product.init()` durante la actualización.
"""
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    stats = env["product.template"]._suplein_inicializar_publicar_web()
    _logger.info("suplein_medusa_bridge 18.0.1.1.0: publicar_web inicial %s", stats)
