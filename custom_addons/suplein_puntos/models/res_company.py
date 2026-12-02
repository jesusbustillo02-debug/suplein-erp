# -*- coding: utf-8 -*-
from odoo import api, fields, models
from odoo.exceptions import ValidationError


class ResCompany(models.Model):
    _inherit = "res.company"

    # Regla de puntos (por compañía, sin ir.config_parameter para no requerir sudo).
    # Cambiarla solo afecta movimientos nuevos: los existentes guardan sus puntos.
    suplein_puntos_cop_por_punto = fields.Integer(
        string="COP por punto", default=1000,
        help="Cada cuántos COP de compra se gana 1 punto (antes del multiplicador).")
    suplein_puntos_mult_premium = fields.Float(
        string="Multiplicador Suplein Premium", default=1.5, digits=(16, 2),
        help="Multiplicador de puntos para clientes Suplein Premium (los demás usan 1.0).")
    suplein_puntos_auto = fields.Boolean(
        string="Otorgar puntos al confirmar ventas", default=True,
        help="Si está activo, al confirmar una orden de venta se registra su movimiento de compra.")

    @api.constrains("suplein_puntos_cop_por_punto", "suplein_puntos_mult_premium")
    def _check_suplein_puntos_regla(self):
        for company in self:
            if company.suplein_puntos_cop_por_punto <= 0:
                raise ValidationError("Los COP por punto deben ser mayores que cero.")
            if company.suplein_puntos_mult_premium < 1.0:
                raise ValidationError("El multiplicador Premium no puede ser menor que 1.0.")
