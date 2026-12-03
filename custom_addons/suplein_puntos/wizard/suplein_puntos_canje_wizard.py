# -*- coding: utf-8 -*-
from odoo import api, fields, models

from ..models.sale_order import fmt_cop


class SupleinPuntosCanjeWizard(models.TransientModel):
    _name = "suplein.puntos.canje.wizard"
    _description = "Canje de puntos SUPLEIN en una cotización"

    order_id = fields.Many2one("sale.order", string="Orden", required=True, readonly=True,
                               ondelete="cascade")
    partner_id = fields.Many2one(related="order_id.partner_id.commercial_partner_id", string="Cliente")
    currency_id = fields.Many2one(related="order_id.currency_id")
    saldo = fields.Integer(string="Saldo del cliente", compute="_compute_resumen")
    tope_cop = fields.Monetary(string="Tope de descuento por margen", compute="_compute_resumen",
                               currency_field="currency_id")
    max_puntos = fields.Integer(string="Máximo canjeable", compute="_compute_resumen",
                                help="min(saldo, puntos que caben en el tope por margen).")
    puntos = fields.Integer(string="Puntos a canjear", compute="_compute_puntos_default",
                            store=True, readonly=False,
                            help="Si superan el máximo canjeable, se recortan al máximo.")
    puntos_aplicados = fields.Integer(string="Puntos que se descontarán", compute="_compute_aplicados")
    valor_cop = fields.Monetary(string="Descuento", compute="_compute_aplicados",
                                currency_field="currency_id")
    recortado = fields.Boolean(compute="_compute_aplicados")
    resumen = fields.Text(string="Cálculo del tope", compute="_compute_resumen")

    @api.depends("order_id")
    def _compute_resumen(self):
        for wiz in self:
            if not wiz.order_id:
                wiz.saldo = wiz.max_puntos = 0
                wiz.tope_cop = 0
                wiz.resumen = False
                continue
            company = wiz.order_id.company_id
            info = wiz.order_id._suplein_puntos_resumen_canje()
            lineas = []
            for f in info["filas"]:
                margen = "sin costo" if f["margen"] is None else ("%.1f %%" % f["margen"]).replace(".", ",")
                lineas.append("- %s: valor %s | margen %s -> tope %s %% = %s" % (
                    f["producto"], fmt_cop(f["valor"]), margen, ("%g" % f["pct"]).replace(".", ","),
                    fmt_cop(f["tope"])))
            lineas += [
                "",
                "Regla: margen > %s %% -> %s %%; margen <= %s %% o sin costo -> %s %%." % (
                    ("%g" % company.suplein_canje_umbral_margen), ("%g" % company.suplein_canje_tope_alto),
                    ("%g" % company.suplein_canje_umbral_margen), ("%g" % company.suplein_canje_tope_bajo)),
                "Tope total del pedido: %s (= %s puntos a %s puntos por %s)." % (
                    fmt_cop(info["tope_cop"]), info["max_por_tope"], company.suplein_canje_puntos,
                    fmt_cop(company.suplein_canje_cop)),
                "Saldo del cliente: %s puntos. Máximo canjeable: %s puntos." % (info["saldo"], info["max_puntos"]),
            ]
            wiz.saldo = info["saldo"]
            wiz.tope_cop = info["tope_cop"]
            wiz.max_puntos = info["max_puntos"]
            wiz.resumen = "\n".join(lineas)

    @api.depends("max_puntos")
    def _compute_puntos_default(self):
        for wiz in self:
            wiz.puntos = wiz.max_puntos

    @api.depends("puntos", "max_puntos")
    def _compute_aplicados(self):
        Mov = self.env["suplein.puntos.movimiento"]
        for wiz in self:
            pedidos = max(0, wiz.puntos or 0)
            aplicados = wiz.order_id._suplein_puntos_normalizar(min(pedidos, wiz.max_puntos)) if wiz.order_id else 0
            wiz.puntos_aplicados = aplicados
            wiz.valor_cop = Mov._puntos_a_cop(aplicados, wiz.order_id.company_id) if wiz.order_id else 0
            wiz.recortado = pedidos > wiz.max_puntos

    def action_confirmar(self):
        self.ensure_one()
        mov, recortado = self.order_id._suplein_puntos_canjear(self.puntos)
        mensaje = "Canje de %s puntos = descuento de %s." % (-mov.puntos, fmt_cop(mov.monto_cop))
        if recortado:
            mensaje += " Se recortó al máximo permitido por saldo y tope de margen."
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": "Puntos canjeados", "message": mensaje,
                       "type": "warning" if recortado else "success",
                       "next": {"type": "ir.actions.act_window_close"}},
        }
