# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class ResCompany(models.Model):
    _inherit = "res.company"

    suplein_venc_umbral_60 = fields.Integer(
        string="Alerta preventiva (días)", default=60,
        help="Primer aviso: el lote vence dentro de este número de días o menos.")
    suplein_venc_umbral_30 = fields.Integer(
        string="Alerta media (días)", default=30,
        help="Segundo aviso: el lote vence dentro de este número de días o menos.")
    suplein_venc_umbral_15 = fields.Integer(
        string="Alerta crítica (días)", default=15,
        help="Último aviso: el lote vence dentro de este número de días o menos.")

    @api.constrains("suplein_venc_umbral_60", "suplein_venc_umbral_30", "suplein_venc_umbral_15")
    def _check_suplein_venc_umbrales(self):
        for company in self:
            u60, u30, u15 = (company.suplein_venc_umbral_60, company.suplein_venc_umbral_30,
                             company.suplein_venc_umbral_15)
            if not (u60 > u30 > u15 > 0):
                raise ValidationError(_(
                    "Los umbrales de vencimiento deben ser enteros positivos y decrecientes "
                    "(preventiva > media > crítica > 0)."))
