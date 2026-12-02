# -*- coding: utf-8 -*-
from datetime import timedelta

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestSupleinReventa(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Seg = cls.env["suplein.reventa.seguimiento"]
        cls.today = fields.Date.context_today(cls.Seg)
        cls.partner = cls.env["res.partner"].create({"name": "Cliente prueba reventa", "customer_rank": 1})
        cls.product = cls.env["product.product"].create({
            "name": "Creatina prueba 60 servicios", "default_code": "TEST-CRE-60S",
            "type": "consu", "is_storable": True, "list_price": 100000,
            "suplein_servings_per_unit": 60, "suplein_daily_servings": 2.0,
            "suplein_reorder_lead_days": 7,
        })

    def _seg(self, dias_atras=0, unidades=1.0):
        return self.Seg.create({"partner_id": self.partner.id, "product_id": self.product.id,
                                "fecha_compra": self.today - timedelta(days=dias_atras),
                                "unidades_compradas": unidades})

    def test_consumption_dates(self):
        seg = self._seg(unidades=2.0)
        # 2 unidades × 60 servicios / 2 tomas al día = 60 días
        self.assertEqual(seg.dias_consumo_estimados, 60)
        self.assertEqual(seg.fecha_fin_estimada, self.today + timedelta(days=60))
        self.assertEqual(seg.fecha_contacto_sugerida, self.today + timedelta(days=53))
        self.assertEqual(seg.dias_restantes, 60)

    def test_minimum_one_day_and_zero_daily(self):
        self.product.suplein_daily_servings = 0.0
        self.product.suplein_servings_per_unit = 0
        seg = self._seg()
        self.assertEqual(seg.dias_consumo_estimados, 1)

    def test_states(self):
        lejos = self._seg(dias_atras=0)       # 30 días restantes
        cerca = self._seg(dias_atras=25)      # 5 días restantes <= 7
        (lejos | cerca)._update_estados()
        self.assertEqual(lejos.estado, "pendiente")
        self.assertEqual(cerca.estado, "por_vencer")
        cerca.action_marcar_contactado()
        self.assertEqual(cerca.estado, "contactado")
        cerca.action_marcar_recompra()
        self.assertEqual(cerca.estado, "recompra_realizada")
        lejos.action_descartar()
        self.assertEqual(lejos.estado, "descartado")

    def test_sync_idempotent_and_read_only(self):
        order = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "order_line": [(0, 0, {"product_id": self.product.id, "product_uom_qty": 1,
                                   "price_unit": 100000})],
        })
        order.action_confirm()
        snap = (order.state, order.amount_total, order.order_line.product_uom_qty)
        first = self.Seg._sync_from_sales()
        count = self.Seg.search_count([])
        second = self.Seg._sync_from_sales()
        action = self.Seg.action_sync_from_sales()       # el botón devuelve una acción válida
        self.assertEqual((action["type"], action["tag"]), ("ir.actions.client", "display_notification"))
        self.assertGreaterEqual(first["creados"], 1)
        self.assertEqual(second["creados"], 0)
        self.assertEqual(self.Seg.search_count([]), count)
        self.assertEqual(snap, (order.state, order.amount_total, order.order_line.product_uom_qty))
        seg = self.Seg.search([("sale_order_line_id", "=", order.order_line.id)])
        self.assertEqual(seg.partner_id, self.partner)
        self.assertEqual(seg.dias_consumo_estimados, 30)

    def test_repurchase_detected(self):
        anterior = self._seg(dias_atras=40)
        self._seg(dias_atras=1)
        self.Seg._detect_recompras()
        self.assertEqual(anterior.estado, "recompra_realizada")

    def test_variant_servings_override(self):
        seg = self._seg()
        self.assertEqual(seg.dias_consumo_estimados, 30)          # 60 servicios / 2 tomas
        self.product.suplein_servings_per_unit_variant = 120
        self.assertEqual(self.product.suplein_servings_effective, 120)
        self.assertEqual(seg.servicios_por_unidad, 120)
        self.assertEqual(seg.dias_consumo_estimados, 60)          # se recalcula al cambiar la variante
        self.product.suplein_servings_per_unit_variant = 0
        self.assertEqual(seg.dias_consumo_estimados, 30)          # vuelve al valor del producto

    def test_suggest_servings_multivariant(self):
        attr = self.env["product.attribute"].create({"name": "Presentación test", "create_variant": "always"})
        v1, v2 = self.env["product.attribute.value"].create([
            {"attribute_id": attr.id, "name": "150 g"}, {"attribute_id": attr.id, "name": "300 g"}])
        tmpl = self.env["product.template"].create({
            "name": "Creatina multi test", "type": "consu",
            "attribute_line_ids": [(0, 0, {"attribute_id": attr.id, "value_ids": [(6, 0, [v1.id, v2.id])]})],
        })
        a, b = tmpl.product_variant_ids
        a.default_code, b.default_code = "TEST-CRE-50S", "TEST-CRE-100S"
        tmpl.action_suplein_suggest_servings()
        self.assertEqual(a.suplein_servings_effective, 50)
        self.assertEqual(b.suplein_servings_effective, 100)
        self.assertEqual(tmpl.suplein_servings_per_unit, 30)      # la plantilla no se toca

    def test_suggest_servings_from_sku(self):
        tmpl = self.env["product.template"].create({"name": "Pre 45 servicios", "default_code": "PRE-X-45S",
                                                    "type": "consu"})
        tmpl.action_suplein_suggest_servings()
        self.assertEqual(tmpl.suplein_servings_per_unit, 45)
