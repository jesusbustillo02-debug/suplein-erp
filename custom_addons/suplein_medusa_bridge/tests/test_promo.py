# -*- coding: utf-8 -*-
"""Precio en promoción con fecha límite: validaciones, publicación y vencimiento automático."""
import json
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import tagged

from .test_catalog import CatalogoCommon


@tagged("post_install", "-at_install")
class TestPromo(CatalogoCommon):

    def _payload(self, sku):
        return json.loads(self._eventos(sku)[-1].payload_json)

    def _con_stock(self, sku, precio=50000, **vals):
        p = self._producto(sku, precio=precio, **vals)
        self._stock(p, self.bq, 5)
        return p

    # --- validaciones ---------------------------------------------------------------
    def test_validaciones_precio_promo(self):
        p = self._producto("TEST-PR-VAL", precio=50000)
        tmpl = p.product_tmpl_id
        for malo in (50000, 60000, -1):
            with self.subTest(precio=malo), self.assertRaises(ValidationError):
                tmpl.suplein_promo_price = malo
        tmpl.suplein_promo_price = 40000          # válido, sin fecha = indefinida
        self.assertTrue(tmpl.suplein_promo_activa)
        with self.assertRaises(ValidationError):  # bajar el precio regular por debajo de la promo
            tmpl.list_price = 40000
        tmpl.suplein_promo_price = 0              # 0 = sin promoción
        self.assertFalse(tmpl.suplein_promo_activa)

    def test_fecha_sin_precio_rechazada(self):
        p = self._producto("TEST-PR-FECHA")
        with self.assertRaises(ValidationError):
            p.product_tmpl_id.suplein_promo_end_date = fields.Datetime.now() + timedelta(days=1)

    # --- publicación ----------------------------------------------------------------
    def test_publica_promo_vigente_con_fecha(self):
        p = self._con_stock("TEST-PR-PUB")
        self._sync(p)
        base = self._payload("TEST-PR-PUB")
        self.assertEqual((base["price_cop"], base["promo_price_cop"], base["promo_ends_at"]),
                         (50000, None, None))
        fin = (fields.Datetime.now() + timedelta(days=3)).replace(microsecond=0)
        # Editar los campos encola solo, sin esperar al cron.
        p.product_tmpl_id.write({"suplein_promo_price": 39900, "suplein_promo_end_date": fin})
        self.assertEqual(len(self._eventos("TEST-PR-PUB")), 2)
        data = self._payload("TEST-PR-PUB")
        self.assertEqual(data["price_cop"], 50000)            # el regular no cambia
        self.assertEqual(data["price"], 50000)
        self.assertEqual(data["promo_price_cop"], 39900)
        self.assertEqual(data["promo_ends_at"], fin.strftime("%Y-%m-%dT%H:%M:%SZ"))
        foto = self._foto("TEST-PR-PUB")
        self.assertEqual((foto.promo_publicada, foto.revision), (39900, 2))
        # Sin cambios: no vuelve a encolar.
        self.assertEqual(self._sync(p)["encolados"], 0)

    def test_promo_indefinida_sin_fecha(self):
        p = self._con_stock("TEST-PR-INDEF")
        p.product_tmpl_id.suplein_promo_price = 30000
        data = self._payload("TEST-PR-INDEF")
        self.assertEqual((data["promo_price_cop"], data["promo_ends_at"]), (30000, None))

    # --- vencimiento automático -----------------------------------------------------
    def test_vencimiento_lo_detecta_el_cron(self):
        p = self._con_stock("TEST-PR-VENCE")
        fin = (fields.Datetime.now() + timedelta(hours=2)).replace(microsecond=0)
        p.product_tmpl_id.write({"suplein_promo_price": 35000, "suplein_promo_end_date": fin})
        self.assertEqual(self._payload("TEST-PR-VENCE")["promo_price_cop"], 35000)
        Snap = self.env["suplein.medusa.catalog.snapshot"]
        n = len(self._eventos("TEST-PR-VENCE"))
        # Pasa el tiempo: la promoción venció.
        with patch.object(fields.Datetime, "now", return_value=fin + timedelta(minutes=1)):
            self.assertFalse(p.product_tmpl_id._suplein_promo_vigente())
            Snap._cron_sincronizar_catalogo()
        self.assertEqual(len(self._eventos("TEST-PR-VENCE")), n + 1)
        data = self._payload("TEST-PR-VENCE")
        self.assertEqual((data["promo_price_cop"], data["promo_ends_at"], data["price_cop"]),
                         (None, None, 50000))
        self.assertEqual(self._foto("TEST-PR-VENCE").promo_publicada, 0)
        # Ya publicado el vencimiento: el cron no repite.
        with patch.object(fields.Datetime, "now", return_value=fin + timedelta(minutes=11)):
            Snap._cron_sincronizar_catalogo()
        self.assertEqual(len(self._eventos("TEST-PR-VENCE")), n + 1)

    def test_promo_ya_vencida_no_se_publica(self):
        p = self._con_stock("TEST-PR-PASADA")
        pasado = fields.Datetime.now() - timedelta(days=1)
        p.product_tmpl_id.write({"suplein_promo_price": 30000, "suplein_promo_end_date": pasado})
        self._sync(p)
        self.assertIsNone(self._payload("TEST-PR-PASADA")["promo_price_cop"])

    # --- compatibilidad ---------------------------------------------------------------
    def test_sin_promo_dedupe_key_y_retiro_compatibles(self):
        p = self._con_stock("TEST-PR-COMPAT")
        self._sync(p)
        self.assertEqual(self._eventos("TEST-PR-COMPAT").dedupe_key,
                         "catalog:TEST-PR-COMPAT:r1:s5:p50000:pub")
        p.product_tmpl_id.suplein_promo_price = 40000
        self.assertTrue(self._eventos("TEST-PR-COMPAT")[-1].dedupe_key.endswith(":p50000:q40000:pub"))
        p.sale_ok = False
        self._sync(p)
        retiro = self._payload("TEST-PR-COMPAT")
        self.assertEqual((retiro["publish"], retiro["available"], retiro["promo_price_cop"]),
                         (False, 0, None))
