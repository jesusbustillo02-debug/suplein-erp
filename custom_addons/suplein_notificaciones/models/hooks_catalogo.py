# -*- coding: utf-8 -*-
"""Hooks de Catálogo/Promos (B) e Inventario BQ (D)."""
from odoo import api, models


class SupleinMedusaCatalogSnapshot(models.Model):
    _inherit = "suplein.medusa.catalog.snapshot"

    @api.model
    def _sincronizar_catalogo(self, product_ids=None, forzar=False):
        stats = super()._sincronizar_catalogo(product_ids=product_ids, forzar=forzar)
        # Evalúa transiciones de promociones cada vez que corre el cron/sync de catálogo.
        self.env["suplein.notificacion.service"]._check_promos(product_ids=product_ids)
        return stats


class StockPickingStockAlertHook(models.Model):
    _inherit = "stock.picking"

    def button_validate(self):
        pendientes = self.filtered(lambda p: p.state != "done")
        res = super().button_validate()
        validados = pendientes.filtered(lambda p: p.state == "done")
        if validados:
            product_ids = sorted(
                {
                    m.product_id.id
                    for m in validados.move_ids
                    if m.state == "done"
                    and m.product_id
                    and m.product_id.type == "consu"
                    and m.product_id.is_storable
                }
            )
            if product_ids:
                self.env["suplein.notificacion.service"]._check_stock_critical(
                    product_ids=product_ids
                )
        return res
