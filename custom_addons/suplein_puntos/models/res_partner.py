# -*- coding: utf-8 -*-
from odoo import api, fields, models
from odoo.tools.sql import column_exists, create_column


class ResPartner(models.Model):
    _inherit = "res.partner"

    suplein_es_premium = fields.Boolean(
        string="Suplein Premium", default=False, tracking=True,
        help="Cliente con nivel Suplein Premium: gana puntos con el multiplicador Premium (1.5x por defecto).")
    suplein_puntos_movimiento_ids = fields.One2many(
        "suplein.puntos.movimiento", "partner_id", string="Movimientos de puntos")
    suplein_puntos_saldo = fields.Integer(
        string="Saldo de puntos", compute="_compute_puntos_saldo", store=True,
        help="Suma de los puntos de todos los movimientos del cliente.")

    def _auto_init(self):
        # Al instalar no hay movimientos: se crea la columna en 0 directamente para no
        # recalcular/reescribir los res.partner existentes (huella histórica intacta).
        # SQL estático, sin datos de usuario.
        if not column_exists(self.env.cr, "res_partner", "suplein_puntos_saldo"):
            create_column(self.env.cr, "res_partner", "suplein_puntos_saldo", "int4")
            self.env.cr.execute("UPDATE res_partner SET suplein_puntos_saldo = 0")
        return super()._auto_init()

    @api.model
    def _commercial_fields(self):
        # El nivel Premium se gestiona en la entidad comercial y se replica a sus contactos.
        return super()._commercial_fields() + ["suplein_es_premium"]

    @api.depends("suplein_puntos_movimiento_ids.puntos")
    def _compute_puntos_saldo(self):
        partners = self.filtered("id")
        saldos = {}
        if partners:
            grupos = self.env["suplein.puntos.movimiento"]._read_group(
                [("partner_id", "in", partners.ids)], ["partner_id"], ["puntos:sum"])
            saldos = {partner.id: total for partner, total in grupos}
        for partner in self:
            partner.suplein_puntos_saldo = saldos.get(partner._origin.id, 0)
