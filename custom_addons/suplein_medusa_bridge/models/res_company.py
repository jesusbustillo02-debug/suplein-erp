# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class ResCompany(models.Model):
    _inherit = "res.company"

    suplein_medusa_stock_seguridad = fields.Integer(
        string="Stock de seguridad web (unidades)", default=0,
        help="Unidades que se restan del disponible total (todas las bodegas) antes de publicarlo en la tienda "
             "web. Nunca se publica un número negativo.")
    suplein_medusa_excluir_vencidos = fields.Boolean(
        string="Excluir lotes vencidos del stock web", default=True,
        help="Resta del disponible web las unidades de lotes en estado «Vencido» (módulo de "
             "vencimientos). Los lotes sin fecha de vencimiento se publican con normalidad.")

    @api.constrains("suplein_medusa_stock_seguridad")
    def _check_suplein_medusa_stock_seguridad(self):
        for company in self:
            if company.suplein_medusa_stock_seguridad < 0:
                raise ValidationError(_("El stock de seguridad web no puede ser negativo."))
