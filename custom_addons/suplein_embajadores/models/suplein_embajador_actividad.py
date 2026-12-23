# -*- coding: utf-8 -*-
"""Historial de los botones rápidos de constancia. Nadie lo edita ni lo borra (ver ACL)."""
from odoo import api, fields, models


class SupleinEmbajadorActividad(models.Model):
    _name = "suplein.embajador.actividad"
    _description = "Actividad de embajador"
    _order = "logged_at desc, id desc"
    _rec_name = "activity_type"

    month_id = fields.Many2one("suplein.embajador.mes", string="Mes", required=True, readonly=True, index=True,
                               ondelete="restrict")
    ambassador_id = fields.Many2one(related="month_id.ambassador_id", string="Embajador", store=True, index=True)
    activity_type = fields.Selection(
        [("story", "Historia"), ("collab", "Collab IG"), ("ondemand", "On-Demand")], string="Tipo", required=True,
        readonly=True)
    note = fields.Char(string="Detalle", readonly=True)
    logged_at = fields.Datetime(string="Registrada el", required=True, readonly=True, default=fields.Datetime.now)
    logged_by = fields.Many2one("res.users", string="Registrada por", required=True, readonly=True,
                                default=lambda self: self.env.uid)

    @api.model_create_multi
    def create(self, vals_list):
        # Autor y fecha son siempre los reales, aunque la llamada traiga otros.
        return super().create([dict(vals, logged_at=fields.Datetime.now(), logged_by=self.env.uid)
                               for vals in vals_list])
