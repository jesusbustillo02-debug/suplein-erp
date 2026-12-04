# -*- coding: utf-8 -*-
"""Libro de movimientos de puntos SUPLEIN.

Reglas (configurables por compañía; valores por defecto):
    puntos_compra = floor( floor(monto_cop / 10.000) × 500 × multiplicador )
                    multiplicador = 1.0 estándar / 1.5 Suplein Premium
    canje:          100 puntos = 60 COP  ->  descuento_cop = floor(puntos × 60 / 100)
    tope de canje por pedido: suma por línea de 15 % (margen > 30 %) o 10 % (margen <= 30 % o
                    sin costo) del valor de la línea (ver sale.order._suplein_puntos_topes()).

- El multiplicador y los puntos se fijan al crear el movimiento: cambiar después el nivel del
  cliente o la regla de la compañía no reescribe movimientos existentes.
- Los movimientos no se editan (salvo el motivo): las correcciones se hacen con un ajuste.
- Redención = puntos negativos (se normaliza el signo) y nunca deja el saldo en negativo.
- Anulación de compra = devuelve exactamente los puntos ganados por una orden cancelada. Es la
  única salida de puntos que puede dejar el saldo bajo cero (si el cliente ya los gastó): una
  cancelación no puede bloquearse por falta de saldo y el saldo negativo impide nuevos canjes.
- Concurrencia: todo movimiento que descuenta puntos bloquea antes la fila del cliente
  (SELECT ... FOR UPDATE); dos canjes simultáneos se serializan y no gastan el mismo saldo.
- Idempotencia en base de datos: una compra, un canje, un reverso y una anulación por orden.
- Los productos tipo servicio (membresía, descuento por puntos, envío) no generan puntos.
- Origen controlado (SEC-02): ningún vendedor crea movimientos directamente (sin permiso de
  creación); compras, canjes, reversos y anulaciones nacen solo por los flujos internos
  (`_suplein_crear_interno`). Además, en todo movimiento nuevo:
    * `compra` debe ser de una orden confirmada, del cliente comercial de esa orden y por
      exactamente su base elegible, con el multiplicador y los puntos de la regla vigente;
    * `redencion` debe valer exactamente lo que dicta la tasa vigente (puntos -> COP).
  Los ajustes manuales siguen reservados a gerentes de Ventas.
"""
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools import float_compare, float_round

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
        ("reverso", "Reverso de canje"),
        ("anulacion", "Anulación de compra"),
        ("ajuste", "Ajuste manual"),
    ], string="Tipo", required=True, default="compra", index=True)
    monto_cop = fields.Monetary(string="Monto (COP)", currency_field="currency_id",
                                help="Compra: valor que genera los puntos. Canje: descuento en COP.")
    multiplicador = fields.Float(
        string="Multiplicador", digits=(16, 2), compute="_compute_multiplicador",
        store=True, readonly=False, precompute=True,
        help="1.0 estándar; multiplicador Premium de la compañía si el cliente es Suplein Premium.")
    puntos = fields.Integer(
        string="Puntos", compute="_compute_puntos", store=True, readonly=False, precompute=True,
        help="Positivo al ganar (compra / reverso / ajuste positivo), negativo al redimir o ajustar a la baja.")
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

    # ------------------------------------------------------------------
    # Reglas de cálculo (enteros, siempre hacia abajo)
    # ------------------------------------------------------------------
    @api.model
    def _calcular_puntos(self, monto_cop, multiplicador, company=None):
        """floor(monto / bloque) × puntos_por_bloque × multiplicador, hacia abajo."""
        company = company or self.env.company
        bloque = company.suplein_puntos_cop_por_bloque or 10000
        bloques = int(float_round(max(0.0, monto_cop or 0.0), precision_digits=2) // bloque)
        base = bloques * (company.suplein_puntos_por_bloque or 0)
        # El redondeo previo a 6 decimales evita que 0.1 × 3 = 0.30000000000000004 sume o reste un punto.
        return int(float_round(base * (multiplicador or 1.0), precision_digits=6) // 1)

    @api.model
    def _puntos_a_cop(self, puntos, company=None):
        """Valor del canje en COP enteros: floor(puntos × COP_canje / puntos_canje)."""
        company = company or self.env.company
        return max(0, int(puntos or 0)) * company.suplein_canje_cop // (company.suplein_canje_puntos or 100)

    @api.model
    def _cop_a_puntos_max(self, cop, company=None):
        """Máximo de puntos cuyo valor no supera `cop` COP."""
        company = company or self.env.company
        if not company.suplein_canje_cop:
            return 0
        return max(0, int(cop or 0)) * (company.suplein_canje_puntos or 100) // company.suplein_canje_cop

    # ------------------------------------------------------------------
    # Integridad del libro
    # ------------------------------------------------------------------
    def init(self):
        # Idempotencia a nivel de base de datos: una compra, un canje, un reverso y una
        # anulación por orden.
        # SQL estático, sin datos de usuario.
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS suplein_puntos_movimiento_compra_orden_uniq
                ON suplein_puntos_movimiento (sale_order_id)
             WHERE tipo = 'compra' AND sale_order_id IS NOT NULL
        """)
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS suplein_puntos_movimiento_redencion_orden_uniq
                ON suplein_puntos_movimiento (sale_order_id)
             WHERE tipo = 'redencion' AND sale_order_id IS NOT NULL
        """)
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS suplein_puntos_movimiento_reverso_orden_uniq
                ON suplein_puntos_movimiento (sale_order_id)
             WHERE tipo = 'reverso' AND sale_order_id IS NOT NULL
        """)
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS suplein_puntos_movimiento_anulacion_orden_uniq
                ON suplein_puntos_movimiento (sale_order_id)
             WHERE tipo = 'anulacion' AND sale_order_id IS NOT NULL
        """)

    @api.model
    def _suplein_bloquear_clientes(self, partner_ids):
        """Bloquea (FOR UPDATE) las filas res.partner de los clientes hasta el fin de la
        transacción, en orden de id para evitar interbloqueos. Con el aislamiento REPEATABLE
        READ de Odoo, una transacción que espera este bloqueo mientras otra cambia el saldo
        falla por serialización y Odoo la reintenta con el saldo ya actualizado."""
        ids = sorted({pid for pid in partner_ids if pid})
        for partner_id in ids:
            # Consulta parametrizada: el id viaja como parámetro, nunca interpolado.
            self.env.cr.execute("SELECT id FROM res_partner WHERE id = %s FOR UPDATE", (partner_id,))
        if ids:
            self.env["res.partner"].browse(ids).invalidate_recordset(["suplein_puntos_saldo"])

    @api.model
    def _suplein_crear_interno(self, vals_list):
        """Único camino de creación de compras, canjes, reversos y anulaciones desde ventas.

        sudo acotado a `create` del libro: los vendedores ya no tienen permiso de creación
        (SEC-02), pero confirmar, canjear o cancelar una orden que sí pueden gestionar debe
        registrar su movimiento. sudo conserva el usuario (`user_id` = quien opera) y las
        validaciones de `create` / `_check_movimiento` se aplican igual. Devuelve los
        movimientos en el entorno del llamador."""
        return self.sudo().create(vals_list).with_env(self.env)

    @api.model
    def _suplein_monto_compra(self, order, fecha):
        """Monto en la moneda de la compañía que genera los puntos de una orden."""
        company = order.company_id
        return order.currency_id._convert(order._suplein_puntos_base_compra(), company.currency_id,
                                          company, fecha)

    @api.model_create_multi
    def create(self, vals_list):
        es_gerente = self.env.su or self.env.user.has_group("sales_team.group_sale_manager")
        a_bloquear = []
        for vals in vals_list:
            if vals.get("tipo") == "ajuste" and not es_gerente:
                raise AccessError("Solo un gerente de Ventas puede registrar ajustes manuales de puntos.")
            if vals.get("partner_id"):
                vals["partner_id"] = self.env["res.partner"].browse(
                    vals["partner_id"]).commercial_partner_id.id
            if vals.get("tipo") in ("redencion", "anulacion") and (vals.get("puntos") or 0) > 0:
                vals["puntos"] = -vals["puntos"]
            if vals.get("tipo") == "redencion" and not vals.get("monto_cop"):
                # Valor del canje por la tasa vigente (si se informa otro, la validación lo rechaza).
                company = self.env["res.company"].browse(vals.get("company_id")) or self.env.company
                vals["monto_cop"] = self._puntos_a_cop(-(vals.get("puntos") or 0), company)
            if vals.get("tipo") in ("redencion", "anulacion") or (vals.get("puntos") or 0) < 0:
                a_bloquear.append(vals.get("partner_id"))
        # Antes de validar el saldo: bloquear a los clientes cuyos puntos se descuentan.
        self._suplein_bloquear_clientes(a_bloquear)
        movimientos = super().create(vals_list)
        movimientos._suplein_validar_origen()
        return movimientos

    def _suplein_validar_origen(self):
        """Validación de movimientos nuevos (no se re-evalúa sobre el histórico)."""
        for rec in self:
            moneda = rec.company_id.currency_id
            if rec.tipo == "compra":
                order = rec.sale_order_id
                if not order or order.state != "sale":
                    raise ValidationError("Una compra solo se registra desde una orden de venta confirmada.")
                if rec.partner_id != order.partner_id.commercial_partner_id or rec.company_id != order.company_id:
                    raise ValidationError("La compra debe ser del cliente y la compañía de su orden.")
                esperado = self._suplein_monto_compra(order, rec.fecha)
                if moneda.compare_amounts(rec.monto_cop, esperado) != 0:
                    raise ValidationError("El monto de la compra no coincide con la base elegible de su orden.")
                premium = rec.partner_id.commercial_partner_id.suplein_es_premium
                mult = (rec.company_id.suplein_puntos_mult_premium or 1.0) if premium else 1.0
                if float_compare(rec.multiplicador, mult, precision_digits=2) != 0 or \
                        rec.puntos != self._calcular_puntos(rec.monto_cop, mult, rec.company_id):
                    raise ValidationError("Los puntos de la compra no coinciden con la regla vigente.")
            elif rec.tipo == "redencion":
                if moneda.compare_amounts(rec.monto_cop, self._puntos_a_cop(-rec.puntos, rec.company_id)) != 0:
                    raise ValidationError("El valor del canje no coincide con la tasa vigente de puntos.")

    def write(self, vals):
        if any(campo in vals for campo in CAMPOS_LIBRO):
            raise UserError("Los movimientos de puntos no se modifican: registra un ajuste manual.")
        return super().write(vals)

    @api.constrains("tipo", "puntos", "monto_cop", "motivo", "sale_order_id")
    def _check_movimiento(self):
        for rec in self:
            if rec.tipo == "compra" and (rec.puntos < 0 or rec.monto_cop < 0):
                raise ValidationError("Una compra no puede tener monto ni puntos negativos.")
            if rec.tipo == "redencion" and rec.puntos >= 0:
                raise ValidationError("Indica cuántos puntos se redimen (mayor que cero).")
            if rec.tipo == "ajuste" and (rec.puntos == 0 or not (rec.motivo or "").strip()):
                raise ValidationError("Un ajuste manual necesita puntos distintos de cero y un motivo.")
            if rec.tipo == "reverso":
                # Solo devuelve exactamente lo canjeado en esa orden (no sirve para crear puntos).
                canje = self.search([("tipo", "=", "redencion"), ("sale_order_id", "=", rec.sale_order_id.id),
                                     ("sale_order_id", "!=", False)], limit=1)
                if not canje or canje.partner_id != rec.partner_id or rec.puntos != -canje.puntos:
                    raise ValidationError("Un reverso debe devolver exactamente los puntos canjeados en su orden.")
            if rec.tipo == "anulacion":
                # Solo descuenta exactamente lo ganado por la compra de esa orden.
                compra = self.search([("tipo", "=", "compra"), ("sale_order_id", "=", rec.sale_order_id.id),
                                      ("sale_order_id", "!=", False)], limit=1)
                if not compra or compra.partner_id != rec.partner_id or rec.puntos != -compra.puntos \
                        or rec.puntos >= 0:
                    raise ValidationError(
                        "Una anulación debe descontar exactamente los puntos ganados por la compra de su orden.")
        # La anulación de una compra cancelada puede dejar el saldo negativo (ver docstring).
        for partner in self.filtered(lambda r: r.puntos < 0 and r.tipo != "anulacion").partner_id:
            if partner.suplein_puntos_saldo < 0:
                raise ValidationError(
                    "Saldo insuficiente: %s quedaría con %s puntos." % (
                        partner.display_name, partner.suplein_puntos_saldo))

    # ------------------------------------------------------------------
    # Registro desde ventas (solo lectura de sale.order)
    # ------------------------------------------------------------------
    @api.model
    def _registrar_compras(self, orders):
        """Crea el movimiento de compra de cada orden confirmada que aún no lo tenga.
        El monto es la base elegible de la orden (sin líneas de servicio; ver
        sale.order._suplein_puntos_base_compra()); si es 0 no se registra compra."""
        orders = orders.filtered(lambda o: o.state == "sale" and o.amount_total > 0)
        if not orders:
            return self.browse()
        ya = set(self.search([("tipo", "=", "compra"),
                              ("sale_order_id", "in", orders.ids)]).sale_order_id.ids)
        vals_list = []
        for order in orders.filtered(lambda o: o.id not in ya):
            if order._suplein_puntos_base_compra() <= 0:
                continue
            fecha = fields.Date.context_today(self, order.date_order)
            vals_list.append({
                "partner_id": order.partner_id.commercial_partner_id.id,
                "sale_order_id": order.id,
                "company_id": order.company_id.id,
                "tipo": "compra",
                "monto_cop": self._suplein_monto_compra(order, fecha),
                "fecha": fecha,
                "motivo": "Compra %s" % order.name,
            })
        return self._suplein_crear_interno(vals_list)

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
