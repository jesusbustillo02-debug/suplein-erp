# -*- coding: utf-8 -*-
"""Ofertas independientes y programables por variante (product.product) y productos simples."""
from datetime import timedelta

from odoo import Command, fields
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestVariantPromo(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        attr = cls.env["product.attribute"].create({
            "name": "Presentación promo test", "create_variant": "always",
            "value_ids": [Command.create({"name": "2LB"}), Command.create({"name": "5LB"})]})
        cls.tmpl_multi = cls.env["product.template"].create({
            "name": "Proteína multi promo", "type": "consu", "is_storable": True, "list_price": 100000,
            "attribute_line_ids": [Command.create({
                "attribute_id": attr.id, "value_ids": [Command.set(attr.value_ids.ids)]})]})
        cls.va, cls.vb = cls.tmpl_multi.product_variant_ids.sorted("id")
        cls.tmpl_simple = cls.env["product.template"].create({
            "name": "Creatina simple promo", "type": "consu", "is_storable": True, "list_price": 80000})

    def test_ofertas_independientes_por_variante(self):
        ahora = fields.Datetime.now().replace(microsecond=0)
        self.va.suplein_variant_price = 120000
        self.va.write({
            "suplein_promo_price": 99000,
            "suplein_promo_start_date": ahora - timedelta(hours=1),
            "suplein_promo_end_date": ahora + timedelta(days=2),
        })
        self.assertEqual(self.va.suplein_promo_state, "active")
        self.assertTrue(self.va.suplein_promo_activa)
        # La variante B no se ve afectada y los precios regulares no cambian.
        self.assertEqual(self.vb.suplein_promo_price, 0)
        self.assertEqual(self.vb.suplein_promo_state, "none")
        self.assertFalse(self.vb.suplein_promo_activa)
        self.assertEqual((self.va.lst_price, self.vb.lst_price), (120000, 100000))

        # Oferta programada distinta en B al mismo tiempo.
        self.vb.write({
            "suplein_promo_price": 85000,
            "suplein_promo_start_date": ahora + timedelta(hours=3),
            "suplein_promo_end_date": ahora + timedelta(days=5),
        })
        self.assertEqual(self.vb.suplein_promo_state, "scheduled")
        self.assertFalse(self.vb.suplein_promo_activa)
        self.assertEqual(self.va.suplein_promo_price, 99000)

    def test_estados_promo(self):
        ahora = fields.Datetime.now().replace(microsecond=0)
        v = self.tmpl_simple.product_variant_id
        self.assertEqual(v.suplein_promo_state, "none")
        v.write({
            "suplein_promo_price": 65000,
            "suplein_promo_start_date": ahora + timedelta(hours=2),
            "suplein_promo_end_date": ahora + timedelta(hours=6),
        })
        self.assertEqual((v.suplein_promo_state, v.suplein_promo_activa), ("scheduled", False))
        v.write({"suplein_promo_start_date": ahora - timedelta(hours=1)})
        self.assertEqual((v.suplein_promo_state, v.suplein_promo_activa), ("active", True))
        v.write({
            "suplein_promo_start_date": ahora - timedelta(hours=5),
            "suplein_promo_end_date": ahora - timedelta(minutes=1),
        })
        self.assertEqual((v.suplein_promo_state, v.suplein_promo_activa), ("expired", False))

    def test_validaciones_promo_variante(self):
        ahora = fields.Datetime.now().replace(microsecond=0)
        # Precio negativo, igual o mayor al regular de la variante.
        for malo in (-1, 100000, 120000):
            with self.subTest(precio=malo), self.assertRaises(ValidationError):
                self.va.suplein_promo_price = malo
        # Fechas sin precio promocional.
        with self.assertRaises(ValidationError):
            self.va.suplein_promo_start_date = ahora + timedelta(hours=1)
        with self.assertRaises(ValidationError):
            self.va.suplein_promo_end_date = ahora + timedelta(days=1)
        # Inicio >= Fin.
        with self.assertRaises(ValidationError):
            self.va.write({
                "suplein_promo_price": 80000,
                "suplein_promo_start_date": ahora + timedelta(days=2),
                "suplein_promo_end_date": ahora + timedelta(days=2),
            })
        with self.assertRaises(ValidationError):
            self.va.write({
                "suplein_promo_price": 80000,
                "suplein_promo_start_date": ahora + timedelta(days=3),
                "suplein_promo_end_date": ahora + timedelta(days=1),
            })
        # Bajar precio regular de la variante o de la plantilla por debajo de la promo.
        self.va.suplein_promo_price = 80000
        with self.assertRaises(ValidationError):
            self.va.suplein_variant_price = 80000
        with self.assertRaises(ValidationError):
            self.tmpl_multi.list_price = 80000

    def test_producto_simple_delega_desde_plantilla(self):
        ahora = fields.Datetime.now().replace(microsecond=0)
        inicio = ahora + timedelta(hours=1)
        fin = ahora + timedelta(days=2)
        self.tmpl_simple.write({
            "suplein_promo_price": 69900,
            "suplein_promo_start_date": inicio,
            "suplein_promo_end_date": fin,
        })
        v = self.tmpl_simple.product_variant_id
        self.assertEqual((v.suplein_promo_price, v.suplein_promo_start_date, v.suplein_promo_end_date),
                         (69900, inicio, fin))
        self.assertEqual(self.tmpl_simple.suplein_promo_state, "scheduled")
        # Retirar la oferta de forma atómica desde la plantilla.
        self.tmpl_simple.write({
            "suplein_promo_price": 0,
            "suplein_promo_start_date": False,
            "suplein_promo_end_date": False,
        })
        self.assertEqual((v.suplein_promo_price, v.suplein_promo_start_date, v.suplein_promo_end_date),
                         (0, False, False))
        self.assertEqual(self.tmpl_simple.suplein_promo_state, "none")

    def test_edicion_inline_promo_desde_plantilla_multivariante(self):
        ahora = fields.Datetime.now().replace(microsecond=0)
        fin = ahora + timedelta(days=1)
        self.tmpl_multi.write({"product_variant_ids": [
            Command.update(self.va.id, {"suplein_promo_price": 88000, "suplein_promo_end_date": fin})]})
        self.assertEqual((self.va.suplein_promo_price, self.va.suplein_promo_end_date), (88000, fin))
        self.assertEqual(self.vb.suplein_promo_price, 0)
