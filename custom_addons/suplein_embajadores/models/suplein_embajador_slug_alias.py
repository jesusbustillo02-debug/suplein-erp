# -*- coding: utf-8 -*-
"""Usuario y código anteriores de un embajador, reservados y válidos hasta `expires_at`."""
from odoo import fields, models


class SupleinEmbajadorSlugAlias(models.Model):
    _name = "suplein.embajador.slug.alias"
    _description = "Usuario anterior de un embajador"
    _order = "id desc"
    _rec_name = "old_slug"

    ambassador_id = fields.Many2one("suplein.embajador", string="Embajador", required=True, readonly=True,
                                    index=True, ondelete="cascade")
    old_slug = fields.Char(string="Usuario anterior", readonly=True, index="btree_not_null")
    old_coupon_code = fields.Char(string="Código anterior", readonly=True, index="btree_not_null")
    expires_at = fields.Datetime(string="Válido hasta", required=True, readonly=True)
