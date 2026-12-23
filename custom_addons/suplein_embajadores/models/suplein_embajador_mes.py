# -*- coding: utf-8 -*-
"""Constancia mensual del embajador: puntaje del mes (hora de Colombia) y canje de producto.

- El equipo valida historias, collabs y contenido On-Demand; visitas y compras web salen de sus
  propios registros. El puntaje se calcula al leerlo, nunca se guarda.
- Una compra cuenta una sola vez, en el mes en que se aprobó (o se creó, si no tiene fecha de
  aprobación). Pendientes, rechazadas y pedidos manuales no suman.
- El canje solo se registra con `_suplein_canjear`, que exige el puntaje mínimo. Odoo no mueve
  inventario ni toca las comisiones.
"""
from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.osv import expression

from .suplein_embajador_periodo import PERIODO_RE, nombre_periodo, periodo_colombia, rango_utc

CAMPOS_CANJE = frozenset({"redemption_state", "redeemed_at", "redeemed_by", "redeemed_product_note"})
CAMPOS_FIJOS = CAMPOS_CANJE | {"ambassador_id", "period_key"}


class SupleinEmbajadorMes(models.Model):
    _name = "suplein.embajador.mes"
    _description = "Constancia mensual de embajador"
    _inherit = ["mail.thread"]
    _order = "period_key desc, id desc"

    ambassador_id = fields.Many2one("suplein.embajador", string="Embajador", required=True, index=True,
                                    ondelete="restrict")
    period_key = fields.Char(string="Mes (AAAA-MM)", required=True, index=True, copy=False,
                             default=lambda self: periodo_colombia())
    period_label = fields.Char(string="Mes", compute="_compute_period_label")

    # Validados por el equipo.
    stories_count = fields.Integer(string="Historias", default=0, tracking=True)
    collabs_count = fields.Integer(string="Collabs IG", default=0, tracking=True)
    ondemand_requested = fields.Boolean(
        string="On-Demand solicitado", default=False, tracking=True,
        help="Si se solicita, el contenido On-Demand entra en el cálculo del puntaje de este mes.")
    ondemand_count = fields.Integer(string="On-Demand", default=0, tracking=True)

    # Calculados del mes.
    visits_count = fields.Integer(string="Visitas", compute="_compute_conteos",
                                  help="Visitantes únicos por día.")
    orders_count = fields.Integer(string="Compras web", compute="_compute_conteos",
                                  help="Pedidos web con comisión aprobada o pagada en el mes.")
    pending_orders_count = fields.Integer(string="Compras por entregar", compute="_compute_conteos",
                                          help="Pedidos web del mes aún sin entregar. No suman puntos.")
    score_percent = fields.Float(string="Puntaje (%)", compute="_compute_puntaje", digits=(5, 1))
    threshold_percent = fields.Float(string="Mínimo para canje (%)", compute="_compute_puntaje", digits=(5, 1))
    eligible_for_redemption = fields.Boolean(string="Puede canjear", compute="_compute_puntaje")

    redemption_state = fields.Selection([("none", "Sin canje"), ("redeemed", "Canje entregado")], string="Canje",
                                        required=True, default="none", readonly=True, copy=False, index=True,
                                        tracking=True)
    redeemed_at = fields.Datetime(string="Entregado el", readonly=True, copy=False)
    redeemed_by = fields.Many2one("res.users", string="Entregado por", readonly=True, copy=False)
    redeemed_product_note = fields.Char(string="Suplemento entregado", readonly=True, copy=False)

    activity_log_ids = fields.One2many("suplein.embajador.actividad", "month_id", string="Actividades",
                                       readonly=True)

    _sql_constraints = [
        ("embajador_mes_unique", "UNIQUE(ambassador_id, period_key)",
         "Este embajador ya tiene un registro de constancia para ese mes."),
        ("period_key_formato", "CHECK(period_key ~ '^[0-9]{4}-(0[1-9]|1[0-2])$')",
         "El mes debe tener el formato AAAA-MM, por ejemplo 2026-12."),
        ("conteos_positivos", "CHECK(stories_count >= 0 AND collabs_count >= 0 AND ondemand_count >= 0)",
         "Los conteos del mes no pueden ser negativos."),
    ]

    # ------------------------------------------------------------------
    # Cálculos
    # ------------------------------------------------------------------
    @api.depends("period_key")
    def _compute_period_label(self):
        for rec in self:
            rec.period_label = nombre_periodo(rec.period_key)

    @api.depends("ambassador_id", "period_key")
    def _compute_display_name(self):
        for rec in self:
            rec.display_name = "%s · %s" % (rec.ambassador_id.display_name or "", rec.period_label or "")

    @api.model
    def _suplein_dominio_comision_web(self):
        """Comisiones de pedidos web. `suplein_medusa_bridge` lo precisa con el id del pedido."""
        return [("attribution_source", "in", ("link", "coupon"))]

    @api.depends("ambassador_id.commission_ids.state", "ambassador_id.commission_ids.approved_at", "period_key")
    def _compute_conteos(self):
        Visita, Comision = self.env["suplein.embajador.visita"], self.env["suplein.embajador.comision"]
        for periodo, meses in self.grouped("period_key").items():
            visitas = compras = pendientes = {}
            embajadores = meses.ambassador_id._origin
            if embajadores and PERIODO_RE.fullmatch(periodo or ""):
                inicio, fin = rango_utc(periodo)

                def contar(Modelo, dominio):
                    return {e.id: n for e, n in Modelo._read_group(
                        expression.AND([[("ambassador_id", "in", embajadores.ids)], dominio]),
                        ["ambassador_id"], ["__count"])}

                def del_mes(campo):
                    return [(campo, ">=", inicio), (campo, "<", fin)]

                web = self._suplein_dominio_comision_web()
                visitas = contar(Visita, del_mes("visited_at"))
                compras = contar(Comision, expression.AND([
                    web, [("state", "in", ("approved", "paid"))],
                    expression.OR([del_mes("approved_at"),
                                   [("approved_at", "=", False)] + del_mes("create_date")])]))
                pendientes = contar(Comision, expression.AND([
                    web, [("state", "=", "pending")], del_mes("create_date")]))
            for rec in meses:
                embajador_id = rec.ambassador_id._origin.id
                rec.visits_count = visitas.get(embajador_id, 0)
                rec.orders_count = compras.get(embajador_id, 0)
                rec.pending_orders_count = pendientes.get(embajador_id, 0)

    def _suplein_criterios(self):
        """Avance y puntos por criterio, con las metas y pesos vigentes de la compañía."""
        self.ensure_one()
        cia = self.env.company

        def criterio(actual, meta, peso):
            return {"current": actual, "target": meta, "max_points": peso,
                    "points": min(actual, meta) / meta * peso if meta > 0 else 0.0}

        ondemand = criterio(self.ondemand_count, cia.suplein_amb_ondemand_target, cia.suplein_amb_ondemand_weight)
        if not self.ondemand_requested:
            ondemand["points"] = 0.0
        return {
            "stories": criterio(self.stories_count, cia.suplein_amb_stories_target,
                                cia.suplein_amb_stories_weight),
            "collabs": criterio(self.collabs_count, cia.suplein_amb_collabs_target,
                                cia.suplein_amb_collabs_weight),
            "visits": criterio(self.visits_count, cia.suplein_amb_visits_target, cia.suplein_amb_visits_weight),
            "orders": {"current": self.orders_count, "pending": self.pending_orders_count,
                       "points_per_order": cia.suplein_amb_order_points,
                       "points": self.orders_count * cia.suplein_amb_order_points,
                       "base_weight": cia.suplein_amb_orders_base_weight},
            "ondemand": dict(ondemand, required=self.ondemand_requested),
        }

    @api.depends("stories_count", "collabs_count", "ondemand_requested", "ondemand_count", "visits_count",
                 "orders_count", "redemption_state", "ambassador_id.state")
    @api.depends_context("company")
    def _compute_puntaje(self):
        minimo = self.env.company.suplein_amb_redemption_threshold
        for rec in self:
            criterios = rec._suplein_criterios()
            ganados = sum(c["points"] for c in criterios.values())
            total = (sum(criterios[c]["max_points"] for c in ("stories", "collabs", "visits"))
                     + criterios["orders"]["base_weight"]
                     + (criterios["ondemand"]["max_points"] if rec.ondemand_requested else 0.0))
            rec.score_percent = min(100.0, round(ganados / total * 100.0, 1)) if total > 0 else 0.0
            rec.threshold_percent = minimo
            rec.eligible_for_redemption = (rec.score_percent >= minimo and rec.redemption_state != "redeemed"
                                           and rec.ambassador_id.state == "active")

    # ------------------------------------------------------------------
    # Escritura
    # ------------------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        # Siempre nace sin canje: a «Canje entregado» solo se llega con _suplein_canjear.
        return super().create([{c: v for c, v in vals.items() if c not in CAMPOS_CANJE} for vals in vals_list])

    def write(self, vals):
        if CAMPOS_FIJOS & set(vals) and not self.env.su:
            raise UserError(_("El embajador, el mes y el canje no se editan a mano. Para registrar una entrega "
                              "usa «Marcar canje del mes entregado»."))
        return super().write(vals)

    def _suplein_registrar_actividad(self, tipo, nota, vals):
        """Aplica el cambio de un botón rápido y lo deja en el historial."""
        self.ensure_one()
        self.write(vals)
        return self.env["suplein.embajador.actividad"].create(
            {"month_id": self.id, "activity_type": tipo, "note": nota})

    def _suplein_check_canjeable(self):
        self.ensure_one()
        self.ambassador_id._suplein_check_gerente()
        if self.redemption_state == "redeemed":
            raise UserError(_("El canje de %s ya se entregó.", self.display_name))
        if not self.eligible_for_redemption:
            raise UserError(_("%(quien)s aún no puede canjear: necesita estar activo y llegar a %(minimo).1f %% "
                              "(va en %(puntaje).1f %%).", quien=self.display_name,
                              minimo=self.threshold_percent, puntaje=self.score_percent))

    def action_marcar_canje(self):
        """Pregunta qué suplemento se entregó antes de cerrar el canje del mes."""
        self._suplein_check_canjeable()
        return {"type": "ir.actions.act_window", "name": _("Marcar canje del mes entregado"),
                "res_model": "suplein.embajador.canje.wizard", "view_mode": "form", "target": "new",
                "context": {"default_month_id": self.id}}

    def _suplein_canjear(self, producto):
        """none -> redeemed, una sola vez por mes. No mueve inventario ni comisiones."""
        self._suplein_check_canjeable()
        producto = " ".join((producto or "").split())
        if not producto:
            raise UserError(_("Escribe qué suplemento se entregó."))
        puntaje, minimo = self.score_percent, self.threshold_percent
        # super(): salta el bloqueo de `write` de este modelo, no los permisos del usuario.
        super().write({"redemption_state": "redeemed", "redeemed_at": fields.Datetime.now(),
                       "redeemed_by": self.env.uid, "redeemed_product_note": producto})
        # El puntaje se recalcula siempre; aquí queda el que tenía al entregar.
        self._message_log(body=_("Canje entregado: %(producto)s. Puntaje: %(puntaje).1f %% (mínimo %(minimo).1f %%).",
                                 producto=producto, puntaje=puntaje, minimo=minimo))
        return True
