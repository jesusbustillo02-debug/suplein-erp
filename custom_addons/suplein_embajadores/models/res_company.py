# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

METAS_CONSTANCIA = ("suplein_amb_stories_target", "suplein_amb_collabs_target", "suplein_amb_visits_target",
                    "suplein_amb_ondemand_target")
PESOS_CONSTANCIA = ("suplein_amb_stories_weight", "suplein_amb_collabs_weight", "suplein_amb_visits_weight",
                    "suplein_amb_ondemand_weight", "suplein_amb_order_points", "suplein_amb_orders_base_weight")


class ResCompany(models.Model):
    _inherit = "res.company"

    suplein_embajador_cooldown_dias = fields.Integer(
        string="Días entre cambios de usuario", default=7,
        help="Días que un embajador debe esperar para volver a cambiar su usuario desde su cuenta "
             "web. 0 = sin espera. Los cambios hechos en Odoo no esperan.")

    # Constancia mensual: puntaje = puntos ganados / suma de pesos. Ver suplein.embajador.mes.
    suplein_amb_redemption_threshold = fields.Float(
        string="Puntaje mínimo para canje (%)", default=80.0,
        help="Constancia del mes desde la que un embajador puede canjear producto.")
    suplein_amb_stories_target = fields.Integer(string="Meta de historias", default=6)
    suplein_amb_stories_weight = fields.Float(string="Peso de historias", default=30.0)
    suplein_amb_collabs_target = fields.Integer(string="Meta de collabs en Instagram", default=4)
    suplein_amb_collabs_weight = fields.Float(string="Peso de collabs", default=20.0)
    suplein_amb_visits_target = fields.Integer(string="Meta de visitas", default=150)
    suplein_amb_visits_weight = fields.Float(string="Peso de visitas", default=20.0)
    suplein_amb_ondemand_target = fields.Integer(string="Meta de contenido On-Demand", default=1)
    suplein_amb_ondemand_weight = fields.Float(
        string="Peso de On-Demand", default=10.0,
        help="Solo cuenta en los meses en que se le solicita contenido On-Demand al embajador.")
    suplein_amb_order_points = fields.Float(
        string="Puntos por compra", default=20.0,
        help="Puntos que suma cada compra web aprobada o pagada del mes, sin tope por criterio.")
    suplein_amb_orders_base_weight = fields.Float(
        string="Peso base de compras", default=20.0,
        help="Lo que pesan las compras en el total sobre el que se calcula el porcentaje.")

    @api.constrains("suplein_embajador_cooldown_dias")
    def _check_suplein_embajador_cooldown_dias(self):
        for company in self:
            if not 0 <= company.suplein_embajador_cooldown_dias <= 365:
                raise ValidationError(_("Los días entre cambios de usuario deben estar entre 0 y 365."))

    @api.constrains("suplein_amb_redemption_threshold", *METAS_CONSTANCIA, *PESOS_CONSTANCIA)
    def _check_suplein_amb_constancia(self):
        for company in self:
            if not 0 <= company.suplein_amb_redemption_threshold <= 100:
                raise ValidationError(_("El puntaje mínimo para canje debe estar entre 0 y 100 %."))
            if any(company[campo] < 0 for campo in METAS_CONSTANCIA + PESOS_CONSTANCIA):
                raise ValidationError(_("Las metas y los pesos de constancia no pueden ser negativos."))
