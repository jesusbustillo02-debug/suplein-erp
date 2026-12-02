# -*- coding: utf-8 -*-
"""Libro de movimientos de puntos SUPLEIN.

Regla (transparente y configurable por compañía):
    puntos_compra = redondeo_mitad_arriba(monto_cop / cop_por_punto × multiplicador)
    con cop_por_punto = 1.000 y multiplicador 1.0 (estándar) o 1.5 (Suplein Premium) por defecto.

- El multiplicador y los puntos se fijan al crear el movimiento: cambiar después el nivel del
  cliente o la regla de la compañía no reescribe movimientos existentes.
- Los movimientos no se editan (salvo el motivo): las correcciones se hacen con un ajuste.
- Redención = puntos negativos (se normaliza el signo) y nunca deja el saldo en negativo.
- Una sola compra por orden de venta (índice único parcial + verificación en Python).
"""
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools import float_round

CAMPOS_LIBRO = ("partner_id", "sale_order_id", "company_id", "tipo", "monto_cop",
                "multiplicador", "puntos", "fecha")


class SupleinPuntosMovimiento(models.Model):
    _name = "suplein.puntos.movimiento"
    _description = "Movimiento de puntos SUPLEIN"
    _order = "fecha desc, id desc"
    _check_company_auto = True

    partner_id = fields.Many2one("res.partner", string="Cliente", required=True, index=True,
                                 ondelete="restrict")
    sale_order_id = fields.Many2one("sale.order", string="Orden de venta", index=True,
                                    ondelete="restrict", copy=False, check_company=True)
    company_id = fields.Many2one("res.company", string="Compañía", required=True, index=True,
                                 default=lambda self: self.env.company)
    currency_id = fields.Many2one(related="company_id.currency_id", string="Moneda")
    user_id = fields.Many2one("res.users", string="Registrado por", readonly=True,
                              default=lambda self: self.env.user)
    tipo = fields.Selection([
        ("compra", "Compra"),
        ("redencion", "Redención"),
        ("ajuste", "Ajuste manual"),
    ], string="Tipo", required=True, default="compra", index=True)
    monto_cop = fields.Monetary(string="Monto (COP)", currency_field="currency_id",
                                help="Valor de la compra que genera los puntos.")
    multiplicador = fields.Float(
        string="Multiplicador", digits=(16, 2), compute="_compute_multiplicador",
        store=True, readonly=False, precompute=True,
        help="1.0 estándar; multiplicador Premium de la compañía si el cliente es Suplein Premium.")
    puntos = fields.Integer(
        string="Puntos", compute="_compute_puntos", store=True, readonly=False, precompute=True,
        help="Positivo al ganar (compra / ajuste positivo), negativo al redimir o ajustar a la baja.")
    motivo = fields.Char(string="Motivo")
    fecha = fields.Date(string="Fecha", required=True, default=fields.Date.context_today, index=True)

    @api.depends("partner_id", "tipo", "puntos")
    def _compute_display_name(self):
        tipos = dict(self._fields["tipo"].selection)
        for rec in self:
            rec.display_name = "%s · %s · %+d" % (rec.partner_id.display_name or "",
                                                  tipos.get(rec.tipo, ""), rec.puntos)

    # Dependencias solo de campos propios: así cambios posteriores del cliente o de la regla
    # no recalculan movimientos ya registrados.
    @api.depends("partner_id", "tipo", "company_id")
    def _compute_multiplicador(self):
        for rec in self:
            company = rec.company_id or self.env.company
            premium = rec.partner_id.commercial_partner_id.suplein_es_premium
            rec.multiplicador = (company.suplein_puntos_mult_premium or 1.0) if (
                rec.tipo == "compra" and premium) else 1.0

    @api.depends("tipo", "monto_cop", "multiplicador", "company_id")
    def _compute_puntos(self):
        for rec in self:
            if rec.tipo == "compra":
                rec.puntos = rec._calcular_puntos(rec.monto_cop, rec.multiplicador, rec.company_id)
            else:
                rec.puntos = rec.puntos or 0

    @api.model
    def _calcular_puntos(self, monto_cop, multiplicador, company=None):
        company = company or self.env.company
        cop_por_punto = company.suplein_puntos_cop_por_punto or 1000
        bruto = (monto_cop or 0.0) / cop_por_punto * (multiplicador or 0.0)
        return int(float_round(bruto, precision_digits=0, rounding_method="HALF-UP"))

    # ------------------------------------------------------------------
    # Integridad del libro
    # ------------------------------------------------------------------
    def init(self):
        # Idempotencia a nivel de base de datos: una compra por orden. SQL estático.
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS suplein_puntos_movimiento_compra_orden_uniq
                ON suplein_puntos_movimiento (sale_order_id)
             WHERE tipo = 'compra' AND sale_order_id IS NOT NULL
        """)

    @api.model_create_multi
    def create(self, vals_list):
        es_gerente = self.env.su or self.env.user.has_group("sales_team.group_sale_manager")
        for vals in vals_list:
            if vals.get("tipo") == "ajuste" and not es_gerente:
                raise AccessError("Solo un gerente de Ventas puede registrar ajustes manuales de puntos.")
            if vals.get("partner_id"):
                vals["partner_id"] = self.env["res.partner"].browse(
                    vals["partner_id"]).commercial_partner_id.id
            if vals.get("tipo") == "redencion" and (vals.get("puntos") or 0) > 0:
                vals["puntos"] = -vals["puntos"]
        return super().create(vals_list)

    def write(self, vals):
        if any(campo in vals for campo in CAMPOS_LIBRO):
            raise UserError("Los movimientos de puntos no se modifican: registra un ajuste manual.")
        return super().write(vals)

    @api.constrains("tipo", "puntos", "monto_cop", "motivo")
    def _check_movimiento(self):
        for rec in self:
            if rec.tipo == "compra" and (rec.puntos < 0 or rec.monto_cop < 0):
                raise ValidationError("Una compra no puede tener monto ni puntos negativos.")
            if rec.tipo == "redencion" and rec.puntos >= 0:
                raise ValidationError("Indica cuántos puntos se redimen (mayor que cero).")
            if rec.tipo == "ajuste" and (rec.puntos == 0 or not (rec.motivo or "").strip()):
                raise ValidationError("Un ajuste manual necesita puntos distintos de cero y un motivo.")
        for partner in self.filtered(lambda r: r.puntos < 0).partner_id:
            if partner.suplein_puntos_saldo < 0:
                raise ValidationError(
                    "Saldo insuficiente: %s quedaría con %s puntos." % (
                        partner.display_name, partner.suplein_puntos_saldo))

    # ------------------------------------------------------------------
    # Registro desde ventas (solo lectura de sale.order)
    # ------------------------------------------------------------------
    @api.model
    def _registrar_compras(self, orders):
        """Crea el movimiento de compra de cada orden confirmada que aún no lo tenga."""
        orders = orders.filtered(lambda o: o.state == "sale" and o.amount_total > 0)
        if not orders:
            return self.browse()
        ya = set(self.search([("tipo", "=", "compra"),
                              ("sale_order_id", "in", orders.ids)]).sale_order_id.ids)
        vals_list = []
        for order in orders.filtered(lambda o: o.id not in ya):
            company = order.company_id
            fecha = fields.Date.context_today(self, order.date_order)
            vals_list.append({
                "partner_id": order.partner_id.commercial_partner_id.id,
                "sale_order_id": order.id,
                "company_id": company.id,
                "tipo": "compra",
                "monto_cop": order.currency_id._convert(order.amount_total, company.currency_id,
                                                       company, fecha),
                "fecha": fecha,
                "motivo": "Compra %s" % order.name,
            })
        return self.create(vals_list)

    @api.model
    def _sync_from_sales(self):
        orders = self.env["sale.order"].search([("state", "=", "sale"),
                                                ("company_id", "=", self.env.company.id)])
        nuevos = self._registrar_compras(orders)
        return {"ordenes": len(orders), "creados": len(nuevos),
                "puntos": sum(nuevos.mapped("puntos"))}

    @api.model
    def action_sync_from_sales(self):
        res = self._sync_from_sales()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "Puntos sincronizados",
                "message": "%(creados)s movimientos nuevos (%(puntos)s puntos) de %(ordenes)s "
                           "órdenes confirmadas." % res,
                "type": "success",
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }
