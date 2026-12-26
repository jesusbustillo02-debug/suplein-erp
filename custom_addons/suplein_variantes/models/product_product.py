# -*- coding: utf-8 -*-
"""Precio de venta propio y ofertas programables por variante.

- `suplein_variant_price` > 0 fija el precio de venta regular real de la variante. Se implementa dentro
  del cálculo de `price_extra` (extra = precio de la variante − `list_price` de la plantilla), de modo
  que TODO el ecosistema que ya usa `list_price + price_extra` (`lst_price`, `_price_compute` de listas
  de precios, líneas de venta, puentes de catálogo) respeta el precio exacto sin tocar el núcleo.
- `suplein_promo_price`, `suplein_promo_start_date`, `suplein_promo_end_date`: fuente de verdad de las
  ofertas por variante (`product.product`). Nunca altera `lst_price` ni `suplein_variant_price`.
"""
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

PROMO_STATE_SELECTION = [
    ("none", "Sin oferta"),
    ("scheduled", "Programada"),
    ("active", "Activa"),
    ("expired", "Vencida"),
]


class ProductProduct(models.Model):
    _inherit = "product.product"

    suplein_variant_price = fields.Monetary(
        string="Precio de venta de la variante", currency_field="currency_id", default=0.0,
        help="Precio de venta propio de esta variante (precio final al público). Si es mayor que 0 "
             "reemplaza a «precio de la plantilla + extras de atributos» solo para esta variante; "
             "las demás no cambian. 0 = comportamiento normal.")

    suplein_promo_price = fields.Monetary(
        string="Precio en promoción", currency_field="currency_id", default=0.0,
        help="Precio promocional al público en COP para esta variante (IVA incluido si aplica; nunca se "
             "suma IVA). Opcional: vacío o 0 = sin oferta. Debe ser estrictamente menor que el precio "
             "regular real de la variante (`lst_price`). El precio regular no cambia.")
    suplein_promo_start_date = fields.Datetime(
        string="Inicio promoción",
        help="Fecha y hora (UTC) a partir de la cual se activa la promoción. Vacía = activa de inmediato "
             "si hay precio en promoción. Una fecha futura programa la oferta.")
    suplein_promo_end_date = fields.Datetime(
        string="Fin promoción",
        help="Fecha y hora (UTC) límite de la promoción. Vacía = promoción indefinida hasta retirarla "
             "manualmente. Al llegar esta fecha la oferta pasa a vencida y se retira de la tienda web.")
    suplein_promo_state = fields.Selection(
        selection=PROMO_STATE_SELECTION,
        string="Estado promo",
        compute="_compute_suplein_promo_state",
        store=False,
        help="Estado actual de la oferta de esta variante según la hora UTC actual.")
    suplein_promo_activa = fields.Boolean(
        string="Promoción vigente",
        compute="_compute_suplein_promo_state",
        store=False,
        help="Verdadero solo cuando la oferta de esta variante está activa en este instante.")

    @api.constrains("suplein_variant_price")
    def _check_suplein_variant_price(self):
        for product in self:
            if product.suplein_variant_price < 0:
                raise ValidationError(_(
                    "El precio de venta de «%s» no puede ser negativo.", product.display_name))

    @api.constrains("suplein_promo_price", "suplein_promo_start_date", "suplein_promo_end_date",
                    "suplein_variant_price")
    def _check_suplein_promo(self):
        for product in self:
            promo = product.suplein_promo_price or 0.0
            if promo < 0:
                raise ValidationError(_(
                    "El precio en promoción de «%s» no puede ser negativo.", product.display_name))
            if (product.suplein_promo_start_date or product.suplein_promo_end_date) and promo <= 0:
                raise ValidationError(_(
                    "«%s» tiene fechas de promoción configuradas pero no precio en promoción: "
                    "defina el precio o borre las fechas.", product.display_name))
            if (product.suplein_promo_start_date and product.suplein_promo_end_date
                    and product.suplein_promo_start_date >= product.suplein_promo_end_date):
                raise ValidationError(_(
                    "La fecha de inicio de promoción de «%s» debe ser estrictamente anterior "
                    "a la fecha de fin.", product.display_name))
            if promo > 0 and promo >= product.lst_price:
                raise ValidationError(_(
                    "El precio en promoción de «%(name)s» (%(promo)s) debe ser estrictamente menor "
                    "que el precio de venta regular de la variante (%(price)s).",
                    name=product.display_name, promo=promo, price=product.lst_price))

    def _suplein_promo_estado(self, now=None):
        """Evalúa el estado de la oferta de la variante en `now` (UTC naive).

        Devuelve 'none', 'scheduled', 'active' o 'expired'.
        Una oferta está activa solo si `promo > 0`, `promo < lst_price`,
        `(not start or now >= start)` y `(not end or now < end)`.
        """
        self.ensure_one()
        promo = self.suplein_promo_price or 0.0
        if promo <= 0:
            return "none"
        now = now or fields.Datetime.now()
        if self.suplein_promo_end_date and now >= self.suplein_promo_end_date:
            return "expired"
        if self.suplein_promo_start_date and now < self.suplein_promo_start_date:
            return "scheduled"
        if promo >= self.lst_price:
            return "none"
        return "active"

    def _suplein_promo_vigente(self, now=None):
        """True solo si la oferta de esta variante está activa en `now` (UTC)."""
        self.ensure_one()
        return self._suplein_promo_estado(now) == "active"

    @api.depends("suplein_promo_price", "suplein_promo_start_date", "suplein_promo_end_date",
                 "suplein_variant_price", "product_tmpl_id.list_price")
    def _compute_suplein_promo_state(self):
        now = fields.Datetime.now()
        for product in self:
            estado = product._suplein_promo_estado(now)
            product.suplein_promo_state = estado
            product.suplein_promo_activa = (estado == "active")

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
