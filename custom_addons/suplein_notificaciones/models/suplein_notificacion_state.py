# -*- coding: utf-8 -*-
"""Tabla aislada de estado/baseline para monitorear transiciones de promociones y stock crítico
sin modificar registros históricos de product.product ni stock.quant."""
from odoo import fields, models


class SupleinNotificacionState(models.Model):
    _name = "suplein.notificacion.state"
    _description = "Estado de seguimiento de notificaciones (promos y stock)"
    _order = "scope, product_id"

    scope = fields.Selection(
        [
            ("stock", "Stock crítico BQ"),
            ("promo", "Estado de promoción"),
        ],
        string="Ámbito",
        required=True,
        readonly=True,
        index=True,
    )
    product_id = fields.Many2one(
        "product.product",
        string="Variante",
        required=True,
        readonly=True,
        index=True,
        ondelete="cascade",
    )
    last_state = fields.Char(string="Último estado", required=True, readonly=True)
    last_promo_price = fields.Float(string="Último precio promo", readonly=True)
    last_promo_end = fields.Datetime(string="Último fin promo", readonly=True)

    _sql_constraints = [
        (
            "scope_product_unique",
            "UNIQUE(scope, product_id)",
            "Solo puede existir un registro de estado por ámbito y variante.",
        ),
    ]
