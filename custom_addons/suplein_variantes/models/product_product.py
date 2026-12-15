# -*- coding: utf-8 -*-
"""Precio de venta propio por variante.

`suplein_variant_price` > 0 fija el precio de venta real de la variante. Se implementa dentro del
cálculo de `price_extra` (extra = precio de la variante − `list_price` de la plantilla), de modo que
TODO el ecosistema que ya usa `list_price + price_extra` (`lst_price`, `_price_compute` de listas de
precios, líneas de venta, el puente Medusa) respeta el precio exacto sin tocar el núcleo. Con 0 el
comportamiento es el normal: `list_price` + extras de atributos.
"""
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class ProductProduct(models.Model):
    _inherit = "product.product"

    suplein_variant_price = fields.Monetary(
        string="Precio de venta de la variante", currency_field="currency_id", default=0.0,
        help="Precio de venta propio de esta variante (precio final al público). Si es mayor que 0 "
             "reemplaza a «precio de la plantilla + extras de atributos» solo para esta variante; "
             "las demás no cambian. 0 = comportamiento normal.")

    @api.constrains("suplein_variant_price")
    def _check_suplein_variant_price(self):
        for product in self:
            if product.suplein_variant_price < 0:
                raise ValidationError(_(
                    "El precio de venta de «%s» no puede ser negativo.", product.display_name))

    @api.depends("product_template_attribute_value_ids.price_extra", "suplein_variant_price",
                 "product_tmpl_id.list_price")
    def _compute_product_price_extra(self):
        super()._compute_product_price_extra()
        for product in self:
            if product.suplein_variant_price > 0:
                product.price_extra = product.suplein_variant_price - product.list_price

    @api.onchange("lst_price")
    def _set_product_lst_price(self):
        """Editar `lst_price` en una variante con precio propio actualiza ese precio propio
        (no la plantilla, que movería a las demás variantes)."""
        propios = self.filtered(lambda p: p.suplein_variant_price > 0 and not self.env.context.get("uom"))
        for product in propios:
            product.suplein_variant_price = product.lst_price
        super(ProductProduct, self - propios)._set_product_lst_price()
