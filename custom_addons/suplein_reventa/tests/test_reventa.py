# -*- coding: utf-8 -*-
from datetime import datetime, time, timedelta

from odoo import fields
from odoo.exceptions import UserError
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
            "suplein_servings_per_unit": 60,
        })
        cls.service = cls.env["product.product"].create({
            "name": "Premium test", "default_code": "TEST-PREMIUM", "type": "service",
            "list_price": 30000,
        })

    def _seg(self, dias_atras=0, unidades=1.0):
        return self.Seg.create({"partner_id": self.partner.id, "product_id": self.product.id,
                                "fecha_compra": self.today - timedelta(days=dias_atras),
                                "unidades_compradas": unidades})

    def _order(self, lines, dias_atras=0, confirm=True):
        order = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "order_line": [(0, 0, {"product_id": p.id, "product_uom_qty": q, "price_unit": 1000})
                           for p, q in lines],
        })
        if confirm:
            order.action_confirm()
        if dias_atras:
            # Fecha local a mediodía para no cruzar de día por la zona horaria.
            order.date_order = datetime.combine(self.today - timedelta(days=dias_atras), time(17, 0))
        return order

    # --- 1. Número de servicios: 1 servicio = 1 día ---------------------------------
    def test_servings_defaults(self):
        fisico = self.env["product.product"].create({"name": "Físico", "type": "consu", "is_storable": True})
        self.assertEqual(fisico.suplein_servings_per_unit, 30)
        self.assertEqual(self.service.suplein_servings_per_unit, 0)
        self.assertEqual(self.service.suplein_servings_effective, 0)
        fisico.product_tmpl_id.type = "service"
        self.assertEqual(fisico.suplein_servings_per_unit, 0)

    def test_one_serving_one_day(self):
        seg = self._seg(unidades=2.0)
        # 2 unidades × 60 servicios = 120 servicios = 120 días
        self.assertEqual(seg.servicios_por_unidad, 60)
        self.assertEqual(seg.dias_consumo_estimados, 120)
        self.assertEqual(seg.fecha_fin_estimada, self.today + timedelta(days=120))
        self.assertEqual(seg.dias_restantes, 120)
        self.assertEqual(seg.alerta_reventa, "sin_alerta")

    def test_auto_register_on_confirm(self):
        order = self._order([(self.product, 1), (self.service, 1)], confirm=False)
        self.assertFalse(self.Seg.search([("sale_order_id", "=", order.id)]))
        snap_line = order.order_line.read(["product_uom_qty", "price_unit", "price_subtotal"])
        order.action_confirm()
        segs = self.Seg.search([("sale_order_id", "=", order.id)])
        self.assertEqual(segs.product_id, self.product)        # el servicio (0) no se registra
        self.assertEqual(segs.partner_id, self.partner)
        self.assertEqual(segs.dias_consumo_estimados, 60)
        self.assertEqual(snap_line, order.order_line.read(["product_uom_qty", "price_unit", "price_subtotal"]))
        # Idempotencia: ni la sincronización ni un nuevo registro duplican por línea.
        self.Seg._sync_from_sales()
        self.Seg._registrar_desde_ordenes(order)
        self.assertEqual(self.Seg.search_count([("sale_order_id", "=", order.id)]), 1)

    def test_auto_register_carryover(self):
        anterior = self._order([(self.product, 1)], dias_atras=10)   # 60 días, quedan 50
        seg_anterior = self.Seg.search([("sale_order_id", "=", anterior.id)])
        self.assertEqual(seg_anterior.fecha_compra, self.today - timedelta(days=10))
        nueva = self._order([(self.product, 1)])
        seg = self.Seg.search([("sale_order_id", "=", nueva.id)])
        self.assertEqual(seg.seguimiento_anterior_id, seg_anterior)
        self.assertEqual(seg.servicios_arrastrados, 50)
        self.assertEqual(seg.dias_consumo_estimados, 110)
        self.assertEqual(seg_anterior.estado, "recompra_realizada")

    def test_order_date_drives_dates_and_alerts(self):
        order = self._order([(self.product, 1)])
        seg = self.Seg.search([("sale_order_id", "=", order.id)])
        self.assertEqual(seg.fecha_compra, fields.Date.context_today(seg, order.date_order))
        # Pedido con fecha de hace 50 días: 60 servicios → quedan 10 → aviso de 15 días.
        order.date_order = datetime.combine(self.today - timedelta(days=50), time(17, 0))
        self.assertEqual(seg.fecha_compra, self.today - timedelta(days=50))
        self.assertEqual(seg.fecha_fin_estimada, self.today + timedelta(days=10))
        self.assertEqual(seg.fecha_aviso_7d, self.today + timedelta(days=3))
        self.assertEqual((seg.dias_restantes, seg.alerta_reventa, seg.estado), (10, "aviso_15d", "por_vencer"))
        self.assertEqual(order.state, "sale")

    def test_confirm_imports_unregistered_active_predecessor(self):
        # Compra vigente que no está en el panel (p. ej. tras reiniciarlo): al confirmar una
        # nueva venta se importa para conservar el arrastre.
        anterior = self._order([(self.product, 1)], dias_atras=20)
        self.Seg.search([("sale_order_id", "=", anterior.id)]).unlink()
        nueva = self._order([(self.product, 1)])
        seg = self.Seg.search([("sale_order_id", "=", nueva.id)])
        self.assertEqual(seg.servicios_arrastrados, 40)
        self.assertEqual(seg.dias_consumo_estimados, 100)

    # --- 2. Alertas 15 / 7 / 0 días y flags de envío -------------------------------
    def test_alert_milestones(self):
        casos = {          # días atrás (60 servicios) -> (días restantes, alerta, estado)
            0: (60, "sin_alerta", "pendiente"),
            45: (15, "aviso_15d", "por_vencer"),
            52: (8, "aviso_15d", "por_vencer"),
            53: (7, "aviso_7d", "por_vencer"),
            59: (1, "aviso_7d", "por_vencer"),
            60: (0, "aviso_0d", "por_vencer"),
            61: (-1, "agotado", "por_vencer"),
        }
        for atras, (dias, alerta, estado) in casos.items():
            seg = self._seg(dias_atras=atras)
            seg.seguimiento_anterior_id = False          # evaluar cada compra por separado
            seg._update_estados()
            self.assertEqual((seg.dias_restantes, seg.alerta_reventa, seg.estado), (dias, alerta, estado),
                             "compra hace %s días" % atras)
            fin = seg.fecha_fin_estimada
            self.assertEqual((seg.fecha_aviso_15d, seg.fecha_aviso_7d, seg.fecha_aviso_0d),
                             (fin - timedelta(days=15), fin - timedelta(days=7), fin))
            seg.unlink()

    def test_alert_cleared_when_closed_and_cron_refresh(self):
        seg = self._seg(dias_atras=50)                  # 10 días restantes
        self.assertEqual(seg.alerta_reventa, "aviso_15d")
        # Simula que pasaron días sin recálculo: el cron corrige los valores guardados.
        self.env.cr.execute("UPDATE suplein_reventa_seguimiento SET dias_restantes = 99, "
                            "alerta_reventa = 'sin_alerta' WHERE id = %s", (seg.id,))
        seg.invalidate_recordset()
        self.Seg._cron_actualizar_reventa()
        self.assertEqual((seg.dias_restantes, seg.alerta_reventa, seg.estado), (10, "aviso_15d", "por_vencer"))
        seg.action_marcar_contactado()
        self.assertFalse(seg.alerta_reventa)

    def test_sent_flags(self):
        seg = self._seg(dias_atras=50)
        self.assertEqual(self.Seg.search_count([("id", "=", seg.id), ("alerta_reventa", "=", "aviso_15d"),
                                                ("aviso_15d_enviado", "=", False)]), 1)
        seg.action_marcar_aviso_enviado("15d")
        self.assertTrue(seg.aviso_15d_enviado)
        self.assertFalse(seg.aviso_7d_enviado or seg.aviso_0d_enviado)
        seg.action_marcar_aviso_7d_enviado()
        seg.action_marcar_aviso_0d_enviado()
        self.assertTrue(seg.aviso_7d_enviado and seg.aviso_0d_enviado)
        with self.assertRaises(UserError):
            seg.action_marcar_aviso_enviado("30d")

    def test_states(self):
        lejos = self._seg(dias_atras=0)       # 60 días restantes
        cerca = self._seg(dias_atras=55)      # 5 días restantes
        cerca.seguimiento_anterior_id = lejos.seguimiento_anterior_id = False
        (lejos | cerca)._update_estados()
        self.assertEqual(lejos.estado, "pendiente")
        self.assertEqual(cerca.estado, "por_vencer")
        cerca.action_marcar_contactado()
        self.assertEqual(cerca.estado, "contactado")
        cerca.action_marcar_recompra()
        self.assertEqual(cerca.estado, "recompra_realizada")
        lejos.action_descartar()
        self.assertEqual(lejos.estado, "descartado")

    # --- 3. Exclusiones: 0 servicios y compras ya agotadas al sincronizar -----------
    def test_zero_servings_excluded(self):
        self.product.suplein_servings_per_unit = 0
        order = self._order([(self.product, 2), (self.service, 1)])
        self.Seg._sync_from_sales()
        self.assertFalse(self.Seg.search([("sale_order_id", "=", order.id)]))

    def test_sync_ignores_finished_purchases(self):
        vieja = self._order([(self.product, 1)], dias_atras=90)       # se acabó hace 30 días
        vigente = self._order([(self.product, 1)], dias_atras=30)     # quedan 30 días
        self.Seg.search([("sale_order_id", "in", (vieja | vigente).ids)]).unlink()
        action = self.Seg.action_sync_from_sales()      # el botón devuelve una acción válida
        self.assertEqual((action["type"], action["tag"]), ("ir.actions.client", "display_notification"))
        self.assertFalse(self.Seg.search([("sale_order_id", "=", vieja.id)]))
        seg = self.Seg.search([("sale_order_id", "=", vigente.id)])
        self.assertEqual(seg.dias_restantes, 30)
        count = self.Seg.search_count([])
        self.assertEqual(self.Seg._sync_from_sales()["creados"], 0)
        self.assertEqual(self.Seg.search_count([]), count)

    def test_sync_keeps_finished_purchase_that_feeds_active_one(self):
        # La primera ya se acabó, pero sus servicios restantes alimentan a la vigente.
        primera = self._order([(self.product, 1)], dias_atras=70)    # fin hace 10 días
        segunda = self._order([(self.product, 1)], dias_atras=40)    # arrastra 30 → fin en 50 días
        self.Seg.search([("sale_order_id", "in", (primera | segunda).ids)]).unlink()
        self.Seg._sync_from_sales()
        seg1 = self.Seg.search([("sale_order_id", "=", primera.id)])
        seg2 = self.Seg.search([("sale_order_id", "=", segunda.id)])
        self.assertTrue(seg1)
        self.assertEqual(seg2.servicios_arrastrados, 30)
        self.assertEqual(seg2.dias_restantes, 50)
        self.assertEqual(seg1.estado, "recompra_realizada")

    # --- Arrastre de servicios y variantes -----------------------------------------
    def test_carryover_chain_and_out_of_order(self):
        tercera = self._seg(dias_atras=0)
        primera = self._seg(dias_atras=20, unidades=2.0)   # 120 servicios; se registra después
        segunda = self._seg(dias_atras=10)
        self.assertEqual(tercera.seguimiento_anterior_id, segunda)
        self.assertEqual(segunda.seguimiento_anterior_id, primera)
        # segunda: 60 + (120 − 10) = 170; tercera: 60 + (170 − 10) = 220 días
        self.assertEqual(segunda.servicios_totales, 170)
        self.assertEqual(tercera.dias_consumo_estimados, 220)
        segunda.unlink()                                  # se reenlaza y recalcula
        self.assertEqual(tercera.seguimiento_anterior_id, primera)
        self.assertEqual(tercera.servicios_arrastrados, 100)   # 120 − 20

    def test_no_carryover_when_finished(self):
        self._seg(dias_atras=70)                          # se acabó hace 10 días
        nueva = self._seg(dias_atras=0)
        self.assertEqual(nueva.servicios_arrastrados, 0)
        self.assertEqual(nueva.dias_consumo_estimados, 60)

    def test_other_product_or_partner_not_chained(self):
        otro = self.env["res.partner"].create({"name": "Otro cliente reventa"})
        self._seg(dias_atras=5)
        ajeno = self.Seg.create({"partner_id": otro.id, "product_id": self.product.id,
                                 "fecha_compra": self.today})
        self.assertFalse(ajeno.seguimiento_anterior_id)
        self.assertEqual(ajeno.servicios_arrastrados, 0)

    def test_variant_servings_override(self):
        seg = self._seg()
        self.assertEqual(seg.dias_consumo_estimados, 60)
        self.product.suplein_servings_per_unit_variant = 120
        self.assertEqual(self.product.suplein_servings_effective, 120)
        self.assertEqual(seg.dias_consumo_estimados, 120)          # se recalcula al cambiar la variante
        self.product.suplein_servings_per_unit_variant = 0
        self.assertEqual(seg.dias_consumo_estimados, 60)           # vuelve al valor del producto

    def test_suggest_servings_multivariant(self):
        attr = self.env["product.attribute"].create({"name": "Presentación test", "create_variant": "always"})
        v1, v2 = self.env["product.attribute.value"].create([
            {"attribute_id": attr.id, "name": "150 g"}, {"attribute_id": attr.id, "name": "300 g"}])
        tmpl = self.env["product.template"].create({
            "name": "Creatina multi test", "type": "consu", "is_storable": True,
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
                                                    "type": "consu", "is_storable": True})
        tmpl.action_suplein_suggest_servings()
        self.assertEqual(tmpl.suplein_servings_per_unit, 45)

    def test_suggest_servings_patterns(self):
        guess = self.env["product.template"]._suplein_guess_servings
        P = self.env["product.product"]
        self.assertEqual(guess(P.new({"name": "X", "default_code": "CRE-IMN-50S"})), 50)
        self.assertEqual(guess(P.new({"name": "Sachet", "default_code": "PRO-HEA-BAR-1S"})), 1)
        self.assertEqual(guess(P.new({"name": "Glutamina 60 servicios", "default_code": "AMI-GLU"})), 60)
        self.assertEqual(guess(P.new({"name": "Whey 5 lb", "default_code": "PRO-WHE-5LB"})), 0)
        premium = self.service.product_tmpl_id
        premium.action_suplein_suggest_servings()
        self.assertEqual(premium.suplein_servings_per_unit, 0)    # membresías siguen en 0
