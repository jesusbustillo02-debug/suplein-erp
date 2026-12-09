# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from . import sms_text


class SupleinSmsTemplate(models.Model):
    _name = "suplein.sms.template"
    _description = "Plantilla de SMS"
    _order = "name"

    name = fields.Char(string="Nombre", required=True)
    code = fields.Char(string="Código", required=True, copy=False)
    body = fields.Text(string="Mensaje", required=True)
    active = fields.Boolean(string="Activo", default=True)
    char_count = fields.Integer(string="Caracteres", compute="_compute_segments")
    segment_count = fields.Integer(string="Segmentos estimados", compute="_compute_segments")

    _sql_constraints = [("code_unique", "UNIQUE(code)", "El código de la plantilla debe ser único.")]

    @api.depends("body")
    def _compute_segments(self):
        for rec in self:
            rec.char_count, rec.segment_count = sms_text.segmentos(rec.body)

    @api.constrains("body")
    def _check_body(self):
        for rec in self:
            malos = sms_text.placeholders_desconocidos(rec.body)
            if malos:
                raise ValidationError(_("Variables no reconocidas: %(malas)s. Use: %(validas)s.",
                                        malas=", ".join(malos),
                                        validas=", ".join("{%s}" % p for p in sms_text.PLACEHOLDERS)))
