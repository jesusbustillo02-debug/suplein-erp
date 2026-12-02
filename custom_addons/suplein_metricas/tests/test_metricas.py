# -*- coding: utf-8 -*-
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestSupleinMetricas(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Metrica = cls.env["suplein.metrica.resumen"]
        cls.partner = cls.env["res.partner"].create({
            "name": "Cliente prueba métricas", "customer_rank": 1,
            "mobile": "+57 3000000000", "city": "Barranquilla",
        })
        cls.product = cls.env["product.product"].create({
            "name": "Servicio prueba métricas", "type": "service", "list_price": 10000,
        })

    def _fingerprint(self):
        so = self.env["sale.order"].search([])
        quants = self.env["stock.quant"].search([])
        return (len(so), sum(so.mapped("amount_total")), tuple(so.mapped("state")),
                len(quants), sum(quants.mapped("quantity")))

    def test_refresh_is_read_only_on_sources(self):
        rec = self.Metrica.create({"name": "Prueba"})
        before = self._fingerprint()
        rec.action_refresh_metrics()
        self.assertEqual(before, self._fingerprint())
        self.assertTrue(rec.fecha_calculo)

    def test_sales_metrics_count_new_confirmed_order(self):
        rec = self.Metrica.create({"name": "Prueba"})
        rec.action_refresh_metrics()
        base_ing, base_conf, base_uds = rec.ingresos_confirmados, rec.ordenes_confirmadas, rec.unidades_vendidas
        order = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "order_line": [(0, 0, {"product_id": self.product.id, "product_uom_qty": 2,
                                   "price_unit": 10000, "tax_id": [(6, 0, [])]})],
        })
        order.action_confirm()
        rec.action_refresh_metrics()
        self.assertEqual(rec.ordenes_confirmadas, base_conf + 1)
        self.assertAlmostEqual(rec.ingresos_confirmados, base_ing + 20000)
        self.assertAlmostEqual(rec.unidades_vendidas, base_uds + 2)
        # Los campos Monetary se redondean a la precisión de la moneda (COP: 0.01).
        self.assertAlmostEqual(rec.ticket_promedio, rec.ingresos_confirmados / rec.ordenes_confirmadas,
                               delta=rec.currency_id.rounding)

    def test_customer_metrics(self):
        rec = self.Metrica.create({"name": "Prueba"})
        rec.action_refresh_metrics()
        self.assertGreaterEqual(rec.clientes_total, 1)
        self.assertGreaterEqual(rec.clientes_con_telefono, 1)
        self.assertGreaterEqual(rec.clientes_con_direccion, 1)
        self.assertLessEqual(rec.clientes_con_telefono, rec.clientes_total)

    def test_default_location_is_internal(self):
        rec = self.Metrica.create({"name": "Prueba"})
        self.assertEqual(rec.ubicacion_id.usage, "internal")
