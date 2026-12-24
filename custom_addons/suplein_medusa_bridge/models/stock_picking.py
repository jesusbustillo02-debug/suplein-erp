# -*- coding: utf-8 -*-
"""Entregas: stock web tras validar (Fase 2) y despacho / confirmación de entrega (Fase 5).

Los campos de despacho (transportadora, guía, entregado) solo describen la entrega: nunca tocan
cantidades, movimientos ni `stock.quant`. Cualquier cambio que afecte el estado de seguimiento de
un pedido web se informa a Medusa mediante `sale.order._suplein_medusa_sincronizar_estado()`, que
descarta los pedidos manuales con el helper único `_suplein_es_pedido_medusa()`.
"""
import re

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

CAMPOS_DESPACHO = ("suplein_transportadora", "suplein_numero_guia", "suplein_entregado", "suplein_entregado_at")
_TEXTO_DESPACHO_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,64}$")


class StockPicking(models.Model):
    _inherit = "stock.picking"

    suplein_transportadora = fields.Char(
        string="Transportadora", tracking=True,
        help="Ej.: Servientrega, Coordinadora, Interrapidísimo, Domicilio Barranquilla.")
    suplein_numero_guia = fields.Char(string="Número de guía", tracking=True,
                                      help="Número de guía o de seguimiento de la transportadora.")
    suplein_entregado = fields.Boolean(string="Entregado al cliente", copy=False, readonly=True, tracking=True)
    suplein_entregado_at = fields.Datetime(string="Entregado el", copy=False, readonly=True)

    @api.constrains("suplein_transportadora", "suplein_numero_guia")
    def _check_suplein_despacho(self):
        for picking in self:
            for valor in (picking.suplein_transportadora, picking.suplein_numero_guia):
                if valor and not _TEXTO_DESPACHO_RE.match(valor):
                    raise ValidationError(_("Transportadora y guía: máximo 64 caracteres, sin saltos de línea."))

    @api.model
    def _suplein_limpiar_despacho(self, vals):
        for campo in ("suplein_transportadora", "suplein_numero_guia"):
            if campo in vals:
                vals[campo] = " ".join((vals[campo] or "").split()) or False
        return vals

    @api.model_create_multi
    def create(self, vals_list):
        return super().create([self._suplein_limpiar_despacho(dict(vals)) for vals in vals_list])

    def write(self, vals):
        vals = self._suplein_limpiar_despacho(dict(vals))
        res = super().write(vals)
        if any(campo in vals for campo in CAMPOS_DESPACHO):
            self.sale_id._suplein_medusa_sincronizar_estado()
            self.sale_id._suplein_embajador_al_entregar()
            self.sale_id._suplein_referidos_al_entregar()
        return res

    def action_suplein_marcar_entregado(self):
        """Botón «Marcar entregado»: solo despachos ya validados. No toca cantidades ni quants."""
        for picking in self:
            if picking.picking_type_code != "outgoing" or picking.state != "done":
                raise UserError(_("Solo se puede marcar como entregado un despacho ya validado (%s).",
                                  picking.name))
        pendientes = self.filtered(lambda p: not p.suplein_entregado)
        if pendientes:
            pendientes.write({"suplein_entregado": True, "suplein_entregado_at": fields.Datetime.now()})
        return True

    # ------------------------------------------------------------------
    # Validación (Fase 2: stock web; Fase 5: estado de seguimiento)
    # ------------------------------------------------------------------
    def button_validate(self):
        pendientes = self.filtered(lambda p: p.state != "done")
        res = super().button_validate()
        validados = pendientes.filtered(lambda p: p.state == "done")
        if validados:
            validados._suplein_encolar_catalogo_medusa()
        return res

    def _suplein_encolar_catalogo_medusa(self):
        """Encola los SKUs publicables cuyos movimientos entraron o salieron de alguna ubicación
        interna de una bodega activa (el disponible web suma todas las bodegas).

        Solo lee: no toca cantidades ni movimientos. Los fallos nunca bloquean la validación.
        """
        Snapshot = self.env["suplein.medusa.catalog.snapshot"]
        product_ids = set()
        for company in self.company_id:
            ubicaciones = Snapshot._ubicaciones_stock_web(company)
            if not ubicaciones:
                continue
            for move in self.filtered(lambda p: p.company_id == company).move_ids:
                if move.state != "done" or not move.product_id.product_tmpl_id.suplein_publicar_web:
                    continue
                if move.location_id in ubicaciones or move.location_dest_id in ubicaciones:
                    product_ids.add(move.product_id.id)
        if product_ids:
            Snapshot._sincronizar_desde_inventario(sorted(product_ids))
        return bool(product_ids)

    def _action_done(self):
        res = super()._action_done()
        self.sale_id._suplein_medusa_sincronizar_estado()
        return res

    def do_unreserve(self):
        res = super().do_unreserve()
        self.sale_id._suplein_medusa_sincronizar_estado()
        return res


class StockMove(models.Model):
    _inherit = "stock.move"

    def _action_assign(self, force_qty=False):
        # Reservar (al confirmar, con «Comprobar disponibilidad» o por el planificador) puede pasar
        # un pedido web de «confirmado» a «preparando».
        res = super()._action_assign(force_qty=force_qty)
        self.picking_id.sale_id._suplein_medusa_sincronizar_estado()
        return res
