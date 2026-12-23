# -*- coding: utf-8 -*-
"""Libro de comisiones: como máximo una por pedido (índice único en la base).

    pending  -> approved   el pedido confirmado queda ENTREGADO
    pending/approved -> rejected   pedido cancelado, o rechazo de un gerente con motivo
    approved -> paid       al confirmar una liquidación (y no vuelve atrás)

- `commission_rate` se congela al crear la comisión. La base se actualiza solo mientras está
  pendiente (al confirmar y al entregar), por si el pedido se editó.
- Nadie edita el libro a mano: `write` rechaza los campos contables. Los cambios nacen de los
  flujos internos, que pasan por `_suplein_interno()`.
"""
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import float_round

from .suplein_embajador import GRUPO_GERENTE

MOTIVO_CANCELADO = "Pedido cancelado"
ESTADOS_COMISION = [("pending", "Pendiente de entrega"), ("approved", "Aprobada (lista para pago)"),
                    ("paid", "Pagada"), ("rejected", "Rechazada/Cancelada")]
CAMPOS_LIBRO = frozenset({
    "ambassador_id", "sale_order_id", "attribution_source", "commissionable_base_cop", "commission_rate",
    "commission_amount_cop", "state", "settlement_id", "approved_at", "paid_at", "company_id", "rejected_by",
})


class SupleinEmbajadorComision(models.Model):
    _name = "suplein.embajador.comision"
    _description = "Comisión de embajador"
    _inherit = ["mail.thread"]
    _order = "id desc"

    ambassador_id = fields.Many2one("suplein.embajador", string="Embajador", required=True, readonly=True,
                                    index=True, ondelete="restrict", tracking=True)
    sale_order_id = fields.Many2one("sale.order", string="Pedido", required=True, readonly=True,
                                    ondelete="restrict")
    company_id = fields.Many2one("res.company", string="Compañía", required=True, readonly=True,
                                 default=lambda self: self.env.company)
    currency_id = fields.Many2one(related="company_id.currency_id", string="Moneda")
    attribution_source = fields.Selection(
        [("link", "Enlace / Cookie"), ("coupon", "Código de descuento"), ("manual", "Manual Odoo")],
        string="Origen", required=True, readonly=True)
    commissionable_base_cop = fields.Monetary(
        string="Base comisionable", readonly=True, tracking=True,
        help="Suplementos físicos del pedido, sin IVA y después de descuentos y canjes. No incluye "
             "envío, Suplein Premium ni otros servicios.")
    commission_rate = fields.Float(string="Comisión (%)", digits=(5, 2), readonly=True,
                                   help="Porcentaje vigente cuando se creó la comisión.")
    commission_amount_cop = fields.Monetary(string="Comisión", compute="_compute_commission_amount_cop",
                                            store=True, readonly=True)
    state = fields.Selection(
        ESTADOS_COMISION, string="Estado", required=True, default="pending", readonly=True, index=True, tracking=True)
    settlement_id = fields.Many2one("suplein.embajador.liquidacion", string="Liquidación", readonly=True,
                                    index="btree_not_null", ondelete="restrict")
    approved_at = fields.Datetime(string="Aprobada el", readonly=True)
    paid_at = fields.Datetime(string="Pagada el", readonly=True)
    rejection_reason = fields.Char(string="Motivo de rechazo", tracking=True)
    rejected_by = fields.Many2one("res.users", string="Rechazada por", readonly=True,
                                  help="Solo en rechazos manuales: el sistema no los reabre.")

    _sql_constraints = [
        ("sale_order_unique", "UNIQUE(sale_order_id)", "Este pedido ya tiene una comisión de embajador."),
        ("rate_range", "CHECK(commission_rate >= 0 AND commission_rate <= 50)",
         "La comisión debe estar entre 0 % y 50 %."),
        ("base_positiva", "CHECK(commissionable_base_cop >= 0)", "La base comisionable no puede ser negativa."),
    ]

    @api.depends("sale_order_id", "ambassador_id")
    def _compute_display_name(self):
        for rec in self:
            rec.display_name = "%s · %s" % (rec.sale_order_id.name or "", rec.ambassador_id.display_name or "")

    @api.depends("commissionable_base_cop", "commission_rate")
    def _compute_commission_amount_cop(self):
        for rec in self:
            rec.commission_amount_cop = float_round(
                rec.commissionable_base_cop * rec.commission_rate / 100, precision_rounding=1.0)

    def write(self, vals):
        if CAMPOS_LIBRO & set(vals) and not (self.env.su or self._suplein_operador_tecnico()):
            raise UserError(_("Las comisiones no se editan a mano: cambian con la entrega, la cancelación "
                              "del pedido o una liquidación."))
        return super().write(vals)

    # ------------------------------------------------------------------
    # Escritura interna
    # ------------------------------------------------------------------
    @api.model
    def _suplein_operador_tecnico(self):
        """True si quien opera es un usuario técnico con permisos propios sobre el libro (lo define
        `suplein_medusa_bridge` para `medusa_bridge_integration`)."""
        return False

    def _suplein_interno(self):
        """Entorno con el que los flujos internos leen y escriben el libro.

        El usuario técnico usa sus propios permisos (ACL + ir.rule de pedidos web). Para las
        personas el sudo es indispensable y queda acotado a este modelo: un vendedor que confirma o
        cancela, o un bodeguero que marca «entregado», no tiene (ni debe tener) permiso para
        escribir comisiones. Solo lo llaman métodos privados, que no son invocables por RPC; sudo
        conserva el usuario, así el historial muestra quién operó."""
        return self if self.env.su or self._suplein_operador_tecnico() else self.sudo()

    @api.model
    def _suplein_de_pedidos(self, orders):
        return self._suplein_interno().search([("sale_order_id", "in", orders.ids)])

    def _suplein_aprobar(self):
        """pending -> approved. Quien llama ya verificó que el pedido está confirmado y entregado."""
        for rec in self.filtered(lambda c: c.state == "pending"):
            rec.write({"state": "approved", "approved_at": fields.Datetime.now(), "rejection_reason": False,
                       "commissionable_base_cop": rec.sale_order_id._suplein_embajador_base()})

    def _suplein_rechazar(self, motivo, usuario=None):
        """pending/approved -> rejected. `usuario`: solo si lo decide una persona."""
        self.filtered(lambda c: c.state in ("pending", "approved")).write({
            "state": "rejected", "rejection_reason": motivo, "approved_at": False,
            "rejected_by": usuario.id if usuario else False})

    # ------------------------------------------------------------------
    # Acciones (gerentes de Ventas)
    # ------------------------------------------------------------------
    def action_rechazar(self):
        """Rechazo manual (p. ej. devolución o fraude). Exige motivo."""
        if not self.env.user.has_group(GRUPO_GERENTE):
            raise AccessError(_("Solo un gerente de Ventas puede rechazar comisiones."))
        for rec in self:
            if rec.state not in ("pending", "approved"):
                raise UserError(_("Solo se rechazan comisiones pendientes o aprobadas (%s).", rec.display_name))
            if not (rec.rejection_reason or "").strip():
                raise UserError(_("Escribe el motivo de rechazo de %s.", rec.display_name))
            rec._suplein_interno()._suplein_rechazar(rec.rejection_reason.strip(), self.env.user)
        return True

    def action_crear_liquidacion(self):
        """Desde la lista: liquidación en borrador con las comisiones seleccionadas."""
        if len(self.ambassador_id) != 1 or any(c.state != "approved" for c in self):
            raise UserError(_("Selecciona comisiones aprobadas de un mismo embajador."))
        liquidacion = self.env["suplein.embajador.liquidacion"].create({
            "ambassador_id": self.ambassador_id.id,
            "payout_method": self.ambassador_id.payout_method or "transferencia",
            "company_id": self.company_id[:1].id,
            "commission_ids": [(6, 0, self.ids)],
        })
        return {"type": "ir.actions.act_window", "res_model": liquidacion._name, "res_id": liquidacion.id,
                "view_mode": "form"}

    # ------------------------------------------------------------------
    # Cuadre diario
    # ------------------------------------------------------------------
    @api.model
    def _cron_cuadrar(self):
        """Red de seguridad de los disparadores en línea: aprueba lo entregado y rechaza lo
        cancelado que haya quedado sin procesar. Idempotente."""
        abiertas = self.search([("state", "in", ("pending", "approved"))])
        abiertas.filtered(lambda c: c.sale_order_id.state == "cancel")._suplein_rechazar(MOTIVO_CANCELADO)
        abiertas.sale_order_id._suplein_embajador_aprobar_entregados()
        return True
