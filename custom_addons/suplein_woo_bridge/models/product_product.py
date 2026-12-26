# -*- coding: utf-8 -*-
from odoo import api, fields, models

from .product_template import CTX_SKIP


class ProductProduct(models.Model):
    _inherit = "product.product"

    suplein_woo_variation_id = fields.Integer(
        string="ID de variación en WooCommerce", readonly=True, copy=False,
        help="ID de la variación en suplein.com (solo productos con variantes).")
    suplein_woo_simple_product_id = fields.Integer(
        string="ID de producto simple en WooCommerce", readonly=True, copy=False,
        help="Variante que en suplein.com existe como producto SIMPLE independiente (no variación).")
    suplein_woo_last_qty = fields.Integer(
        string="Stock enviado a WooCommerce", readonly=True, copy=False, default=-1,
        help="Última cantidad sincronizada; -1 = aún sin línea base.")
    suplein_woo_last_promo = fields.Boolean(
        string="Promo vigente en la última sincronización Woo", readonly=True, copy=False)

    @api.model_create_multi
    def create(self, vals_list):
        products = super().create(vals_list)
        if not self.env.context.get(CTX_SKIP):
            products.with_context(active_test=False).product_tmpl_id._woo_enqueue("alta de variante")
        return products

    def write(self, vals):
        res = super().write(vals)
        if {"suplein_variant_price", "suplein_promo_price", "suplein_promo_start_date",
                "suplein_promo_end_date", "default_code", "active"} & set(vals) \
                and not self.env.context.get(CTX_SKIP):
            self.with_context(active_test=False).product_tmpl_id._woo_enqueue("cambio de variante")
        return res
