# -*- coding: utf-8 -*-
"""Precio propio por variante: el puente publica el `price_cop` exacto de cada SKU y la promo se valida
contra el precio regular de la variante."""
import json

from odoo import Command
from odoo.exceptions import ValidationError
from odoo.tests import tagged

from .test_catalog import CatalogoCommon


@tagged("post_install", "-at_install")
class TestVariantPriceBridge(CatalogoCommon):

    def setUp(self):
        super().setUp()
        attr = self.env["product.attribute"].create({
            "name": "Tamaño test puente", "create_variant": "always",
            "value_ids": [Command.create({"name": "2LB"}), Command.create({"name": "5LB"})]})
        self.tmpl = self.env["product.template"].create({
            "name": "Proteina puente variantes", "type": "consu", "is_storable": True, "list_price": 100000,
            "attribute_line_ids": [Command.create({
                "attribute_id": attr.id, "value_ids": [Command.set(attr.value_ids.ids)]})]})
        self.va, self.vb = self.tmpl.product_variant_ids.sorted("id")
        self.va.default_code, self.vb.default_code = "TEST-VP-A", "TEST-VP-B"
        for v in (self.va, self.vb):
            self._stock(v, self.bq, 5)

    def _payload(self, sku):
        return json.loads(self._eventos(sku)[-1].payload_json)

    def test_publica_price_cop_exacto_por_variante(self):
        self.va.write({"suplein_variant_price": 120000, "standard_price": 70000})
        self.vb.write({"suplein_variant_price": 90000, "standard_price": 50000})
        self._sync(self.va, self.vb)
        self.assertEqual(self._payload("TEST-VP-A")["price_cop"], 120000)
        self.assertEqual(self._payload("TEST-VP-B")["price_cop"], 90000)

    def test_cambio_de_precio_encola_evento_solo_de_esa_variante(self):
        self._sync(self.va, self.vb)
        antes_b = len(self._eventos("TEST-VP-B"))
        self.assertEqual(self._payload("TEST-VP-A")["price_cop"], 100000)
        self.va.suplein_variant_price = 125000   # sin llamar al cron: encola de inmediato
        eventos_a = self._eventos("TEST-VP-A")
        self.assertEqual(len(eventos_a), 2)
        self.assertEqual(json.loads(eventos_a[-1].payload_json)["price_cop"], 125000)
        self.assertEqual(eventos_a[-1].event_type, "catalog.sku.updated")
        self.assertEqual(len(self._eventos("TEST-VP-B")), antes_b)
        self.assertEqual(self._foto("TEST-VP-A").precio_publicado, 125000)

    def test_promo_se_valida_contra_el_precio_regular_de_la_variante(self):
        self.va.suplein_variant_price = 120000
        self.tmpl.suplein_promo_price = 80000
        self._sync(self.va, self.vb)
        data_a, data_b = self._payload("TEST-VP-A"), self._payload("TEST-VP-B")
        # El descuento de plantilla se traslada al extra de cada variante (A: 80000+20000).
        self.assertEqual((data_a["price_cop"], data_a["promo_price_cop"]), (120000, 100000))
        self.assertEqual((data_b["price_cop"], data_b["promo_price_cop"]), (100000, 80000))
        tmpl = self.va.product_tmpl_id
        # Promo igual o mayor al regular de la variante A (120000) se rechaza; menor se acepta.
        for malo in (120000, 130000):
            with self.subTest(promo=malo), self.assertRaises(ValidationError), self.env.cr.savepoint():
                tmpl._suplein_aplicar_promo_medusa(self.va, malo, None)
        res = tmpl._suplein_aplicar_promo_medusa(self.va, 110000, None)
        self.assertEqual((res["price_cop"], res["promo_price_cop"]), (120000, 110000))
