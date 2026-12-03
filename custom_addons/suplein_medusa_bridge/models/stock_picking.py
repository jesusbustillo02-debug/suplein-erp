# -*- coding: utf-8 -*-
from odoo import models


class StockPicking(models.Model):
    _inherit = "stock.picking"

    def button_validate(self):
        pendientes = self.filtered(lambda p: p.state != "done")
        res = super().button_validate()
        validados = pendientes.filtered(lambda p: p.state == "done")
        if validados:
            validados._suplein_encolar_catalogo_medusa()
        return res

    def _suplein_encolar_catalogo_medusa(self):
        """Encola los SKUs publicables cuyos movimientos entraron o salieron de BQ/Existencias.

        Solo lee: no toca cantidades ni movimientos. Los fallos nunca bloquean la validación.
        """
        Snapshot = self.env["suplein.medusa.catalog.snapshot"]
        product_ids = set()
        for company in self.company_id:
            ubicacion = Snapshot._ubicacion_bq(company)
            if not ubicacion:
                continue
            for move in self.filtered(lambda p: p.company_id == company).move_ids:
                if move.state != "done" or not move.product_id.product_tmpl_id.suplein_publicar_web:
                    continue
                if move.location_id._child_of(ubicacion) or move.location_dest_id._child_of(ubicacion):
                    product_ids.add(move.product_id.id)
        if product_ids:
            Snapshot._sincronizar_desde_inventario(sorted(product_ids))
        return bool(product_ids)

    def _action_done(self):
        res = super()._action_done()
        # Pedidos web completamente entregados -> "shipped" (el helper descarta los manuales).
        pedidos = self.filtered(lambda p: p.state == "done" and p.picking_type_code == "outgoing").sale_id
        entregados = pedidos.filtered(lambda o: o.delivery_status == "full")
        if entregados:
            entregados._suplein_medusa_notificar_estado("shipped")
        return res
