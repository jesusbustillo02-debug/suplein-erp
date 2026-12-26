# -*- coding: utf-8 -*-
"""Delegación de ofertas en `product.template` para productos simples (`product_variant_count == 1`).

La fuente de verdad vive en `product.product`. En productos de una sola variante la ficha de
plantilla expone los mismos campos (`suplein_promo_price`, `suplein_promo_start_date`,
`suplein_promo_end_date`, `suplein_promo_state`, `suplein_promo_activa`) delegando de forma
transparente a `product_variant_id` mediante `compute` + un `inverse` atómico compartido.
"""
from odoo import api, fields, models

from .product_product import PROMO_STATE_SELECTION

PROMO_FIELDS = frozenset({
    "suplein_promo_price",
    "suplein_promo_start_date",
    "suplein_promo_end_date",
})


class ProductTemplate(models.Model):
    _inherit = "product.template"

    suplein_promo_price = fields.Monetary(
        string="Precio en promoción", currency_field="currency_id",
        compute="_compute_suplein_promo", inverse="_inverse_suplein_promo", store=False,
        help="Precio promocional al público en COP (IVA incluido si aplica). En productos simples "
             "se guarda directamente en su única variante; en productos con varias variantes se "
             "gestiona en la pestaña «Precios y Costos por Variante».")
    suplein_promo_start_date = fields.Datetime(
        string="Inicio promoción",
        compute="_compute_suplein_promo", inverse="_inverse_suplein_promo", store=False,
        help="Fecha y hora (UTC) de inicio de la promoción. Vacía = activa desde ya.")
    suplein_promo_end_date = fields.Datetime(
        string="Fin promoción",
        compute="_compute_suplein_promo", inverse="_inverse_suplein_promo", store=False,
        help="Fecha y hora (UTC) límite de la promoción. Vacía = promoción indefinida.")
    suplein_promo_state = fields.Selection(
        selection=PROMO_STATE_SELECTION,
        string="Estado promo",
        compute="_compute_suplein_promo_state", store=False)
    suplein_promo_activa = fields.Boolean(
        string="Promoción vigente",
        compute="_compute_suplein_promo_state", store=False)

    @api.depends("product_variant_ids", "product_variant_ids.suplein_promo_price",
                 "product_variant_ids.suplein_promo_start_date",
                 "product_variant_ids.suplein_promo_end_date")
    def _compute_suplein_promo(self):
        for tmpl in self:
            if len(tmpl.product_variant_ids) == 1:
                variant = tmpl.product_variant_ids[0]
                tmpl.suplein_promo_price = variant.suplein_promo_price
                tmpl.suplein_promo_start_date = variant.suplein_promo_start_date
                tmpl.suplein_promo_end_date = variant.suplein_promo_end_date
            else:
                tmpl.suplein_promo_price = 0.0
                tmpl.suplein_promo_start_date = False
                tmpl.suplein_promo_end_date = False

    def _inverse_suplein_promo(self):
        for tmpl in self:
            if len(tmpl.product_variant_ids) == 1:
                tmpl.product_variant_ids.write({
                    "suplein_promo_price": tmpl.suplein_promo_price,
                    "suplein_promo_start_date": tmpl.suplein_promo_start_date,
                    "suplein_promo_end_date": tmpl.suplein_promo_end_date,
                })

    @api.depends("product_variant_ids", "product_variant_ids.suplein_promo_price",
                 "product_variant_ids.suplein_promo_start_date",
                 "product_variant_ids.suplein_promo_end_date",
                 "product_variant_ids.suplein_variant_price", "list_price")
    def _compute_suplein_promo_state(self):
        now = fields.Datetime.now()
        for tmpl in self:
            variantes = tmpl.product_variant_ids
            if len(variantes) == 1:
                estado = variantes[0]._suplein_promo_estado(now)
            else:
                estados = {v._suplein_promo_estado(now) for v in variantes}
                if "active" in estados:
                    estado = "active"
                elif "scheduled" in estados:
                    estado = "scheduled"
                elif "expired" in estados:
                    estado = "expired"
                else:
                    estado = "none"
            tmpl.suplein_promo_state = estado
            tmpl.suplein_promo_activa = (estado == "active")

    def _suplein_promo_vigente(self, now=None):
        """Compatibilidad: True si alguna variante activa de la plantilla tiene oferta vigente."""
        self.ensure_one()
        now = now or fields.Datetime.now()
        return any(v._suplein_promo_vigente(now) for v in self.product_variant_ids)

    @api.constrains("list_price")
    def _check_suplein_promo_list_price(self):
        variantes = self.mapped("product_variant_ids").filtered(lambda v: (v.suplein_promo_price or 0) > 0)
        if variantes:
            variantes.invalidate_recordset(["lst_price", "price_extra"])
            variantes._check_suplein_promo()

    @api.model_create_multi
    def create(self, vals_list):
        templates = super().create(vals_list)
        for tmpl, vals in zip(templates, vals_list):
            if len(tmpl.product_variant_ids) == 1 and (PROMO_FIELDS & set(vals)):
                promo_vals = {k: vals[k] for k in PROMO_FIELDS if k in vals}
                tmpl.product_variant_ids.write(promo_vals)
        return templates
