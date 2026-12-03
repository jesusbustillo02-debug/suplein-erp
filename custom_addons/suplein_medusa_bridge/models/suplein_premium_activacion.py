# -*- coding: utf-8 -*-
"""Bitácora de activaciones de Suplein Premium por orden de venta.

Una activación por orden (UNIQUE en PostgreSQL): confirmar dos veces la misma orden (p. ej. tras
volverla a borrador) nunca extiende la membresía dos veces. Guarda la vigencia anterior y la nueva
para auditoría. La escribe el usuario técnico del puente; nadie la edita ni la borra.
"""
from dateutil.relativedelta import relativedelta

from odoo import api, fields, models

from .res_partner import hoy_colombia

SKU_PREMIUM = "SUPLEIN-PREMIUM-ANUAL"


class SupleinPremiumActivacion(models.Model):
    _name = "suplein.premium.activacion"
    _description = "Activación / extensión de Suplein Premium por orden de venta"
    _order = "id desc"
    _rec_name = "sale_order_id"

    partner_id = fields.Many2one("res.partner", string="Cliente", required=True, readonly=True,
                                 index=True, ondelete="restrict")
    sale_order_id = fields.Many2one("sale.order", string="Orden de venta", required=True, readonly=True,
                                    ondelete="restrict")
    anios = fields.Integer(string="Años", required=True, readonly=True, default=1)
    tipo = fields.Selection([("activacion", "Activación"), ("extension", "Extensión")],
                            string="Tipo", required=True, readonly=True)
    desde_anterior = fields.Date(string="Desde (anterior)", readonly=True)
    hasta_anterior = fields.Date(string="Hasta (anterior)", readonly=True)
    desde_nuevo = fields.Date(string="Desde (nuevo)", required=True, readonly=True)
    hasta_nuevo = fields.Date(string="Hasta (nuevo)", required=True, readonly=True)

    _sql_constraints = [
        ("sale_order_unique", "UNIQUE(sale_order_id)",
         "Esta orden ya activó o extendió Suplein Premium."),
        ("anios_positivos", "CHECK(anios > 0)", "Los años de membresía deben ser positivos."),
    ]

    @api.model
    def _registrar(self, order_id, partner_id, anios, hoy=None):
        """Activa o extiende la membresía del cliente comercial. Idempotente por orden.

        - Sin membresía vigente: desde = hoy, hasta = hoy + N años.
        - Vigente: hasta = hasta actual + N años (desde se conserva).
        """
        if self.search_count([("sale_order_id", "=", order_id)]):
            return self.browse()
        hoy = hoy or hoy_colombia()
        partner = self.env["res.partner"].browse(partner_id)
        desde, hasta = partner.suplein_premium_desde, partner.suplein_premium_hasta
        vigente = bool(hasta) and hasta >= hoy and (not desde or desde <= hoy)
        if vigente:
            nuevo_desde, nuevo_hasta, tipo = desde or hoy, hasta + relativedelta(years=anios), "extension"
        else:
            nuevo_desde, nuevo_hasta, tipo = hoy, hoy + relativedelta(years=anios), "activacion"
        registro = self.create({
            "partner_id": partner.id, "sale_order_id": order_id, "anios": anios, "tipo": tipo,
            "desde_anterior": desde, "hasta_anterior": hasta,
            "desde_nuevo": nuevo_desde, "hasta_nuevo": nuevo_hasta,
        })
        partner.write({"suplein_premium_desde": nuevo_desde, "suplein_premium_hasta": nuevo_hasta})
        return registro
