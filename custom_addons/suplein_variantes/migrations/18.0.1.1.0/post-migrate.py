# -*- coding: utf-8 -*-
"""Migración 18.0.1.1.0: traslada promociones guardadas en `product_template` a `product_product`.

Idempotente: solo copia en variantes que todavía no tienen promoción propia y únicamente si el
precio resultante es válido (`0 < promo < lst_price`). Nunca altera `list_price` ni
`suplein_variant_price`.
"""
import logging

from odoo import SUPERUSER_ID, api
from odoo.tools.sql import column_exists

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    if not column_exists(cr, "product_template", "suplein_promo_price"):
        return
    tiene_fin = column_exists(cr, "product_template", "suplein_promo_end_date")
    if tiene_fin:
        cr.execute("""
            SELECT id, suplein_promo_price, suplein_promo_end_date
              FROM product_template
             WHERE COALESCE(suplein_promo_price, 0) > 0
        """)
    else:
        cr.execute("""
            SELECT id, suplein_promo_price, NULL
              FROM product_template
             WHERE COALESCE(suplein_promo_price, 0) > 0
        """)
    rows = cr.fetchall()
    if not rows:
        _logger.info("suplein_variantes 18.0.1.1.0: sin promociones previas en product_template.")
        return

    env = api.Environment(cr, SUPERUSER_ID, {})
    Template = env["product.template"].with_context(
        active_test=False, suplein_skip_medusa_outbox=True, suplein_woo_skip=True)
    migradas, omitidas = 0, 0
    for tmpl_id, tmpl_promo, tmpl_end in rows:
        tmpl = Template.browse(tmpl_id).exists()
        if not tmpl:
            continue
        for variant in tmpl.product_variant_ids:
            if (variant.suplein_promo_price or variant.suplein_promo_start_date
                    or variant.suplein_promo_end_date):
                omitidas += 1
                continue
            promo_var = round(float(tmpl_promo) + float(variant.price_extra or 0.0), 2)
            if 0 < promo_var < variant.lst_price:
                variant.write({
                    "suplein_promo_price": promo_var,
                    "suplein_promo_end_date": tmpl_end or False,
                })
                migradas += 1
            else:
                omitidas += 1
    _logger.info("suplein_variantes 18.0.1.1.0: migración de promos completada (%s variantes "
                 "migradas, %s omitidas).", migradas, omitidas)
