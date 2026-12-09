# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from . import sms_text
from .reventa_defaults import REVENTA_DEFAULTS, REVENTA_STAGES

MANAGER_GROUP = "sales_team.group_sale_manager"


class SupleinSmsTemplate(models.Model):
    _name = "suplein.sms.template"
    _description = "Plantilla de SMS"
    _order = "name"

    name = fields.Char(string="Nombre", required=True)
    code = fields.Char(string="Código", required=True, copy=False)
    body = fields.Text(string="Mensaje", required=True)
    active = fields.Boolean(string="Activo", default=True)
    reventa_stage = fields.Selection(
        REVENTA_STAGES, string="Aviso de reventa", copy=False, index=True,
        help="Plantilla de sistema que usa el aviso automático de recompra de ese hito. "
             "No se puede borrar; si se archiva, el aviso usa el texto por defecto de reventa.")
    char_count = fields.Integer(string="Caracteres", compute="_compute_segments")
    segment_count = fields.Integer(string="Segmentos estimados", compute="_compute_segments")
    preview = fields.Text(string="Así se enviará", compute="_compute_preview")
    preview_length = fields.Integer(string="Longitud real", compute="_compute_preview")
    preview_too_long = fields.Boolean(compute="_compute_preview")
    variables_help = fields.Char(string="Variables", compute="_compute_variables_help")

    _sql_constraints = [
        ("code_unique", "UNIQUE(code)", "El código de la plantilla debe ser único."),
        ("reventa_stage_unique", "UNIQUE(reventa_stage)",
         "Solo puede haber una plantilla por cada aviso de reventa."),
    ]

    # ------------------------------------------------------------------
    # Variables y vista previa
    # ------------------------------------------------------------------
    def _variables_permitidas(self):
        self.ensure_one()
        return sms_text.PLACEHOLDERS_REVENTA if self.reventa_stage else sms_text.PLACEHOLDERS

    @api.depends("reventa_stage")
    def _compute_variables_help(self):
        for rec in self:
            rec.variables_help = ", ".join("{%s}" % v for v in rec._variables_permitidas())

    @api.depends("body")
    def _compute_segments(self):
        for rec in self:
            rec.char_count, rec.segment_count = sms_text.segmentos(rec.body)

    @api.depends("body", "reventa_stage")
    def _compute_preview(self):
        """Texto con datos de ejemplo, pasado por el mismo sanitizador que usa LabsMobile."""
        svc = self.env["suplein.labsmobile.service"]
        limite = len(svc.sanitize_gsm("x" * 1000))
        for rec in self:
            if rec.reventa_stage:
                texto = sms_text.limpiar_puntuacion(sms_text.render(rec.body, None, sms_text.MUESTRA_REVENTA))
            else:
                texto = sms_text.render(rec.body, None, sms_text.MUESTRA)
            completo = svc.sanitize_gsm(texto, 10000)
            rec.preview = svc.sanitize_gsm(completo)
            rec.preview_length = len(completo)
            rec.preview_too_long = len(completo) > limite

    @api.constrains("body", "reventa_stage")
    def _check_body(self):
        for rec in self:
            malos = sms_text.placeholders_desconocidos(rec.body, rec._variables_permitidas())
            if malos:
                raise ValidationError(_("Variables no reconocidas: %(malas)s. Use: %(validas)s.",
                                        malas=", ".join(malos),
                                        validas=", ".join("{%s}" % p for p in rec._variables_permitidas())))

    # ------------------------------------------------------------------
    # Plantillas de sistema de reventa
    # ------------------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        if any(vals.get("reventa_stage") for vals in vals_list) and not self.env.su:
            raise AccessError(_("Las plantillas de reventa las crea el sistema."))
        return super().create(vals_list)

    def write(self, vals):
        if {"reventa_stage", "code"} & set(vals) and not self.env.su \
                and any(rec.reventa_stage for rec in self):
            raise AccessError(_("No se puede cambiar el código ni el hito de una plantilla de reventa."))
        if vals.get("reventa_stage") and not self.env.su:
            raise AccessError(_("Las plantillas de reventa las crea el sistema."))
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _unlink_no_reventa(self):
        if any(rec.reventa_stage for rec in self):
            raise UserError(_("Las plantillas de reventa no se pueden borrar. Archívela para volver "
                              "al texto por defecto, o use \"Restaurar texto por defecto\"."))

    def action_restore_default(self):
        if not (self.env.su or self.env.user.has_group(MANAGER_GROUP)):
            raise AccessError(_("Solo un gerente de ventas puede restaurar los textos."))
        for rec in self:
            if not rec.reventa_stage:
                raise UserError(_("Solo las plantillas de reventa tienen texto por defecto."))
            rec.body = REVENTA_DEFAULTS[rec.reventa_stage]
        return True
