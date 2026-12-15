# -*- coding: utf-8 -*-
"""Precio de venta y costo propios por variante (todo dentro de la transacción del test)."""
from odoo import Command
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestVariantPrice(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        attr = cls.env["product.attribute"].create({
            "name": "Sabor test", "create_variant": "always",
            "value_ids": [Command.create({"name": "Vainilla"}), Command.create({"name": "Chocolate"}),
                          Command.create({"name": "Fresa"})]})
        cls.tmpl = cls.env["product.template"].create({
            "name": "Whey test variantes", "type": "consu", "is_storable": True, "list_price": 100000,
            "attribute_line_ids": [Command.create({
                "attribute_id": attr.id, "value_ids": [Command.set(attr.value_ids.ids)]})]})
        cls.va, cls.vb, cls.vc = cls.tmpl.product_variant_ids.sorted("id")
        cls.partner = cls.env["res.partner"].create({"name": "Cliente variantes"})

    def test_sin_precio_propio_comportamiento_normal(self):
        for v in (self.va, self.vb, self.vc):
            self.assertEqual(v.lst_price, 100000)
            self.assertEqual(v.price_extra, 0)

    def test_precios_y_costos_distintos_por_variante(self):
        self.va.write({"suplein_variant_price": 120000, "standard_price": 70000})
        self.vb.write({"suplein_variant_price": 90000, "standard_price": 50000})
        self.assertEqual((self.va.lst_price, self.vb.lst_price, self.vc.lst_price), (120000, 90000, 100000))
        self.assertEqual((self.va.standard_price, self.vb.standard_price), (70000, 50000))
        self.assertEqual(self.tmpl.list_price, 100000)

    def test_cambiar_una_variante_no_cambia_las_demas(self):
        self.va.suplein_variant_price = 120000
        self.vb.suplein_variant_price = 90000
        self.va.suplein_variant_price = 130000
        self.assertEqual(self.va.lst_price, 130000)
        self.assertEqual(self.vb.lst_price, 90000)
        self.assertEqual(self.vc.lst_price, 100000)
        # Cambiar el precio base de la plantilla solo mueve a las que no tienen precio propio.
        self.tmpl.list_price = 110000
        self.assertEqual((self.va.lst_price, self.vb.lst_price, self.vc.lst_price), (130000, 90000, 110000))

    def test_volver_a_cero_restaura_precio_normal(self):
        self.va.suplein_variant_price = 120000
        self.va.suplein_variant_price = 0
        self.assertEqual(self.va.lst_price, 100000)

    def test_precio_negativo_rechazado(self):
        with self.assertRaises(ValidationError):
            self.va.suplein_variant_price = -1

    def test_editar_lst_price_actualiza_el_precio_propio(self):
        self.va.suplein_variant_price = 120000
        self.va.lst_price = 125000
        self.assertEqual(self.va.suplein_variant_price, 125000)
        self.assertEqual(self.vb.lst_price, 100000)

    def test_orden_de_venta_toma_el_precio_exacto_de_cada_variante(self):
        self.va.suplein_variant_price = 120000
        self.vb.suplein_variant_price = 90000
        order = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "order_line": [Command.create({"product_id": v.id, "product_uom_qty": 1})
                           for v in (self.va, self.vb, self.vc)]})
        precios = {l.product_id.id: l.price_unit for l in order.order_line}
        self.assertEqual(precios, {self.va.id: 120000, self.vb.id: 90000, self.vc.id: 100000})

    def test_lista_de_precios_usa_el_precio_de_la_variante(self):
        self.va.suplein_variant_price = 120000
        pricelist = self.env["product.pricelist"].create({"name": "Lista test variantes"})
        self.assertEqual(pricelist._get_product_price(self.va, 1.0), 120000)
        self.assertEqual(pricelist._get_product_price(self.vc, 1.0), 100000)

    def test_edicion_inline_desde_la_plantilla(self):
        self.tmpl.write({"product_variant_ids": [
            Command.update(self.va.id, {"standard_price": 65000, "suplein_variant_price": 118000})]})
        self.assertEqual((self.va.standard_price, self.va.lst_price), (65000, 118000))
        self.assertEqual(self.vb.lst_price, 100000)
