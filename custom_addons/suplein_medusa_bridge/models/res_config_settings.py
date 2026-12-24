# -*- coding: utf-8 -*-
"""Ajustes → Ventas → «Puntos SUPLEIN: misiones y referidos» (`suplein.mission.*`)."""
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from .suplein_puntos_mision_log import PARAMETRO, VALORES_DEFECTO, normalizar_codigo

CAMPOS_PUNTOS = ("suplein_mission_profile_points", "suplein_mission_wa_channel_points",
                 "suplein_mission_ig_follow_points", "suplein_mission_google_review_points",
                 "suplein_mission_referral_points", "suplein_mission_birthday_points")
CAMPOS_URL = ("suplein_mission_wa_channel_url", "suplein_mission_ig_url", "suplein_mission_google_review_url")


def _parametro(nombre):
    return {"config_parameter": PARAMETRO + nombre, "default": VALORES_DEFECTO[nombre]}


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    suplein_mission_profile_points = fields.Integer(string="Perfil completo", **_parametro("profile_points"))
    suplein_mission_wa_channel_points = fields.Integer(string="Canal de WhatsApp", **_parametro("wa_channel_points"))
    suplein_mission_wa_channel_url = fields.Char(string="Enlace del canal", **_parametro("wa_channel_url"))
    suplein_mission_wa_channel_code = fields.Char(
        string="Código del canal", help="Lo publicas en el canal; el cliente lo escribe en la tienda. "
        "No distingue mayúsculas ni espacios.", **_parametro("wa_channel_code"))
    suplein_mission_ig_follow_points = fields.Integer(string="Instagram", **_parametro("ig_follow_points"))
    suplein_mission_ig_url = fields.Char(string="Enlace de Instagram", **_parametro("ig_url"))
    suplein_mission_google_review_points = fields.Integer(string="Reseña en Google",
                                                          **_parametro("google_review_points"))
    suplein_mission_google_review_url = fields.Char(string="Enlace de la reseña", **_parametro("google_review_url"))
    suplein_mission_referral_points = fields.Integer(string="Amigo referido", **_parametro("referral_points"))
    suplein_mission_birthday_points = fields.Integer(string="Cumpleaños", **_parametro("birthday_points"))

    @api.constrains(*CAMPOS_PUNTOS, *CAMPOS_URL, "suplein_mission_wa_channel_code")
    def _check_suplein_misiones(self):
        for ajustes in self:
            if any(ajustes[campo] < 0 for campo in CAMPOS_PUNTOS):
                raise ValidationError(_("Los puntos de una misión no pueden ser negativos (0 la desactiva)."))
            if any(not (ajustes[campo] or "").strip().startswith("https://") for campo in CAMPOS_URL):
                raise ValidationError(_("Los enlaces de las misiones deben empezar por https://."))
            if not normalizar_codigo(ajustes.suplein_mission_wa_channel_code):
                raise ValidationError(_("Escribe el código del canal de WhatsApp."))
