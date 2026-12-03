# -*- coding: utf-8 -*-
from odoo import api, fields, models
from odoo.exceptions import ValidationError


class ResCompany(models.Model):
    _inherit = "res.company"

    # Reglas de puntos por compañía (sin ir.config_parameter para no requerir sudo).
    # Cambiarlas solo afecta movimientos nuevos: los existentes guardan sus puntos.
    suplein_puntos_cop_por_bloque = fields.Integer(
        string="COP por bloque de compra", default=10000,
        help="Tamaño del bloque de compra que da puntos (solo cuentan bloques completos).")
    suplein_puntos_por_bloque = fields.Integer(
        string="Puntos por bloque", default=500,
        help="Puntos base por cada bloque completo de compra (antes del multiplicador).")
    suplein_puntos_mult_premium = fields.Float(
        string="Multiplicador Suplein Premium", default=1.5, digits=(16, 2),
        help="Multiplicador de puntos para clientes Suplein Premium (los demás usan 1.0).")
    suplein_puntos_auto = fields.Boolean(
        string="Otorgar puntos al confirmar ventas", default=True,
        help="Si está activo, al confirmar una orden de venta se registra su movimiento de compra.")

    suplein_canje_puntos = fields.Integer(
        string="Puntos por unidad de canje", default=100,
        help="Cuántos puntos equivalen al valor de canje en COP.")
    suplein_canje_cop = fields.Integer(
        string="COP por unidad de canje", default=60,
        help="Descuento en COP que dan esos puntos (100 puntos = 60 COP por defecto).")
    suplein_canje_umbral_margen = fields.Float(
        string="Umbral de margen (%)", default=30.0, digits=(16, 2),
        help="Margen a partir del cual (estrictamente mayor) aplica el tope alto.")
    suplein_canje_tope_alto = fields.Float(
        string="Tope de canje margen alto (%)", default=15.0, digits=(16, 2),
        help="Descuento máximo por puntos en líneas con margen mayor al umbral.")
    suplein_canje_tope_bajo = fields.Float(
        string="Tope de canje margen bajo (%)", default=10.0, digits=(16, 2),
        help="Descuento máximo por puntos en líneas con margen igual o menor al umbral o sin costo.")

    @api.constrains("suplein_puntos_cop_por_bloque", "suplein_puntos_por_bloque",
                    "suplein_puntos_mult_premium", "suplein_canje_puntos", "suplein_canje_cop",
                    "suplein_canje_tope_alto", "suplein_canje_tope_bajo", "suplein_canje_umbral_margen")
    def _check_suplein_puntos_regla(self):
        for company in self:
            if company.suplein_puntos_cop_por_bloque <= 0 or company.suplein_puntos_por_bloque < 0:
                raise ValidationError("El bloque de compra debe ser mayor que cero y los puntos no negativos.")
            if company.suplein_puntos_mult_premium < 1.0:
                raise ValidationError("El multiplicador Premium no puede ser menor que 1.0.")
            if company.suplein_canje_puntos <= 0 or company.suplein_canje_cop < 0:
                raise ValidationError("La equivalencia de canje debe tener puntos > 0 y COP >= 0.")
            for pct in (company.suplein_canje_tope_alto, company.suplein_canje_tope_bajo,
                        company.suplein_canje_umbral_margen):
                if not 0 <= pct <= 100:
                    raise ValidationError("Los porcentajes de canje deben estar entre 0 y 100.")
