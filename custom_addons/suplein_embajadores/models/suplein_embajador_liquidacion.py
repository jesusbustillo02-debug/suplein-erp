# -*- coding: utf-8 -*-
"""Liquidaciones: pago (transferencia) o canje en suplementos de comisiones aprobadas.

Odoo solo **registra** el pago; no mueve dinero ni inventario. Confirmar pasa las comisiones de
`approved` a `paid`; una liquidación pagada ya no se edita ni se borra."""
from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

CAMPOS_EDITABLES_PAGADA = frozenset({"notes", "message_main_attachment_id"})


class SupleinEmbajadorLiquidacion(models.Model):
    _name = "suplein.embajador.liquidacion"
    _description = "Liquidación de embajador"
    _inherit = ["mail.thread"]
    _order = "date desc, id desc"

    name = fields.Char(string="Número", readonly=True, copy=False, default=lambda self: _("Nueva"))
    ambassador_id = fields.Many2one("suplein.embajador", string="Embajador", required=True, index=True,
                                    ondelete="restrict", tracking=True)
    company_id = fields.Many2one("res.company", string="Compañía", required=True,
                                 default=lambda self: self.env.company)
    currency_id = fields.Many2one(related="company_id.currency_id", string="Moneda")
    date = fields.Date(string="Fecha de pago", required=True, default=fields.Date.context_today, tracking=True)
    payout_method = fields.Selection(
        [("transferencia", "Transferencia (Nequi/Bancolombia)"), ("productos", "Canje en suplementos SUPLEIN")],
        string="Modalidad", required=True, default="transferencia", tracking=True)
    payout_details = fields.Char(related="ambassador_id.payout_details", string="Datos de pago")
    reference = fields.Char(string="Referencia / comprobante", copy=False, tracking=True,
                            help="Número de la transferencia o del pedido de Odoo con el que se entregó el canje.")
    notes = fields.Text(string="Notas")
    commission_ids = fields.Many2many(
        "suplein.embajador.comision", "suplein_embajador_liquidacion_comision_rel", "settlement_id",
        "commission_id", string="Comisiones", copy=False,
        domain="[('ambassador_id', '=', ambassador_id), ('state', '=', 'approved'), "
               "('company_id', '=', company_id)]")
    total_cop = fields.Monetary(string="Total", compute="_compute_total_cop", store=True)
    state = fields.Selection([("draft", "Borrador"), ("paid", "Pagada")], string="Estado", required=True,
                             default="draft", readonly=True, copy=False, index=True, tracking=True)

    @api.depends("commission_ids.commission_amount_cop")
    def _compute_total_cop(self):
        for rec in self:
            rec.total_cop = sum(rec.commission_ids.mapped("commission_amount_cop"))

    @api.onchange("ambassador_id")
    def _onchange_ambassador_id(self):
        """Propone todas las comisiones por pagar del embajador."""
        self.commission_ids = self.env["suplein.embajador.comision"].search([
            ("ambassador_id", "=", self.ambassador_id.id), ("state", "=", "approved"),
            ("company_id", "=", self.company_id.id)]) if self.ambassador_id else False
        if self.ambassador_id.payout_method:
            self.payout_method = self.ambassador_id.payout_method

    @api.constrains("ambassador_id", "commission_ids", "company_id")
    def _check_commission_ids(self):
        for rec in self:
            if rec.commission_ids.filtered(
                    lambda c: c.ambassador_id != rec.ambassador_id or c.company_id != rec.company_id):
                raise ValidationError(_("Todas las comisiones deben ser del embajador y la compañía de la "
                                        "liquidación."))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            # Siempre nace en borrador: a «Pagada» solo se llega con action_confirmar_pago.
            vals["state"] = "draft"
            vals["name"] = self.env["ir.sequence"].next_by_code(self._name) or _("Nueva")
        return super().create(vals_list)

    def write(self, vals):
        if "state" in vals and not self.env.su:
            raise UserError(_("Usa «Confirmar pago» para marcar la liquidación como pagada."))
        if set(vals) - CAMPOS_EDITABLES_PAGADA and any(rec.state == "paid" for rec in self):
            raise UserError(_("Una liquidación pagada ya no se modifica (solo sus notas)."))
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _unlink_solo_borrador(self):
        if any(rec.state == "paid" for rec in self):
            raise UserError(_("Una liquidación pagada no se puede borrar."))

    def action_confirmar_pago(self):
        """approved -> paid para todas las comisiones, o nada."""
        self.check_access("write")
        for rec in self:
            if rec.state != "draft":
                raise UserError(_("La liquidación %s ya está pagada.", rec.name))
            if not rec.commission_ids:
                raise UserError(_("Agrega al menos una comisión aprobada."))
            if rec.payout_method == "transferencia" and not (rec.reference or "").strip():
                raise UserError(_("Escribe la referencia o comprobante de la transferencia."))
            # Bloquea las comisiones: dos liquidaciones simultáneas no pagan la misma.
            self.env.cr.execute("SELECT id FROM suplein_embajador_comision WHERE id IN %s ORDER BY id FOR UPDATE",
                                (tuple(rec.commission_ids.ids),))
            rec.commission_ids.invalidate_recordset(["state"])
            no_aprobadas = rec.commission_ids.filtered(lambda c: c.state != "approved")
            if no_aprobadas:
                raise UserError(_("Quita las comisiones que ya no están aprobadas: %s.",
                                  ", ".join(no_aprobadas.sale_order_id.mapped("name"))))
            rec.commission_ids._suplein_interno().write(
                {"state": "paid", "paid_at": fields.Datetime.now(), "settlement_id": rec.id})
            # sudo acotado a `state`: `write` lo bloquea para que solo se pague por esta vía.
            rec.sudo().write({"state": "paid"})
        return True
