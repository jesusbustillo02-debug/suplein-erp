# -*- coding: utf-8 -*-
"""Migración 18.0.1.1.1: inicializa `product_product.suplein_woo_last_promo` desde `product_template`."""
import logging

from odoo.tools.sql import column_exists

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    if not (column_exists(cr, "product_template", "suplein_woo_last_promo")
            and column_exists(cr, "product_product", "suplein_woo_last_promo")):
        return
    cr.execute("""
        UPDATE product_product pp
           SET suplein_woo_last_promo = COALESCE(pt.suplein_woo_last_promo, FALSE)
          FROM product_template pt
         WHERE pp.product_tmpl_id = pt.id
           AND COALESCE(pp.suplein_woo_last_promo, FALSE) IS DISTINCT FROM COALESCE(pt.suplein_woo_last_promo, FALSE)
    """)
    _logger.info("suplein_woo_bridge 18.0.1.1.1: %s variantes inicializadas con suplein_woo_last_promo.",
                 cr.rowcount)
