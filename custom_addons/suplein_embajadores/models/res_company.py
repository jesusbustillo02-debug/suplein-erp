# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class ResCompany(models.Model):
    _inherit = "res.company"

    suplein_embajador_cooldown_dias = fields.Integer(
        string="Días entre cambios de usuario", default=7,
        help="Días que un embajador debe esperar para volver a cambiar su usuario desde su cuenta "
             "web. 0 = sin espera. Los cambios hechos en Odoo no esperan.")

    @api.constrains("suplein_embajador_cooldown_dias")
    def _check_suplein_embajador_cooldown_dias(self):
        for company in self:
            if not 0 <= company.suplein_embajador_cooldown_dias <= 365:
                raise ValidationError(_("Los días entre cambios de usuario deben estar entre 0 y 365."))
