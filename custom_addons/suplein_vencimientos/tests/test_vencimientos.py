# -*- coding: utf-8 -*-
from datetime import datetime, time, timedelta
from unittest.mock import patch

import pytz

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.suplein_vencimientos.models.stock_lot import SUPLEIN_TZ


@tagged("post_install", "-at_install")
class TestSupleinVencimientos(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Zona horaria fija del negocio para que el resultado no dependa del usuario de pruebas.
        cls.env = cls.env(context=dict(cls.env.context, tz=SUPLEIN_TZ))
        cls.Lot = cls.env["stock.lot"]
        cls.company = cls.env.company
        cls.company.write({"suplein_venc_umbral_60": 60, "suplein_venc_umbral_30": 30,
                           "suplein_venc_umbral_15": 15})
        cls.today = cls.Lot._suplein_hoy()
        cls.product = cls.env["product.product"].create({
            "name": "Proteína prueba vencimientos", "default_code": "TEST-VENC-PROT",
            "type": "consu", "is_storable": True, "tracking": "lot", "use_expiration_date": True,
        })
        cls.stock_location = cls.env.ref("stock.stock_location_stock")

    def _vence_en(self, dias):
        """Datetime UTC (naive) que cae al mediodía hora Colombia de hoy + ``dias``."""
        local = pytz.timezone(SUPLEIN_TZ).localize(
            datetime.combine(self.today + timedelta(days=dias), time(12, 0)))
        return local.astimezone(pytz.utc).replace(tzinfo=None)

    def _lot(self, dias=None, name=None):
        vals = {"name": name or "TEST-LOTE-%s" % dias, "product_id": self.product.id,
                "company_id": self.company.id}
        lot = self.Lot.create(vals)
        # Fecha explícita (o ninguna) tras crear: product_expiry la autocompleta con use_expiration_date.
        lot.expiration_date = self._vence_en(dias) if dias is not None else False
        return lot

    # --- Días restantes -----------------------------------------------------------
    def test_dias_restantes(self):
        for dias in (90, 45, 10, 1, 0, -1, -30):
            self.assertEqual(self._lot(dias).dias_restantes, dias)

    def test_dias_restantes_cruce_de_medianoche(self):
        """23:30 hora Colombia ya es el día siguiente en UTC: cuenta el día local."""
        lot = self._lot(10)
        local = pytz.timezone(SUPLEIN_TZ).localize(
            datetime.combine(self.today + timedelta(days=5), time(23, 30)))
        lot.expiration_date = local.astimezone(pytz.utc).replace(tzinfo=None)
        self.assertEqual(lot.dias_restantes, 5)

    # --- Clasificación ---------------------------------------------------------------
    def test_clasificacion(self):
        esperado = {120: "vigente", 45: "alerta_60d", 20: "alerta_30d", 7: "alerta_15d",
                    -10: "vencido"}
        for dias, estado in esperado.items():
            self.assertEqual(self._lot(dias).estado_vencimiento, estado, dias)

    def test_limites_exactos(self):
        esperado = {
            61: "vigente", 60: "alerta_60d",
            31: "alerta_60d", 30: "alerta_30d",
            16: "alerta_30d", 15: "alerta_15d",
            1: "alerta_15d", 0: "vencido", -1: "vencido",
        }
        for dias, estado in esperado.items():
            self.assertEqual(self._lot(dias).estado_vencimiento, estado, "dias=%s" % dias)

    def test_sin_fecha_no_es_vigente_ni_vencido(self):
        lot = self._lot(None, name="TEST-LOTE-SIN-FECHA")
        self.assertFalse(lot.expiration_date)
        self.assertEqual(lot.estado_vencimiento, "sin_fecha")
        vencidos = self.Lot.search([("estado_vencimiento", "=", "vencido"), ("id", "=", lot.id)])
        self.assertFalse(vencidos)

    def test_umbrales_configurables_por_compania(self):
        lot = self._lot(50)
        self.assertEqual(lot.estado_vencimiento, "alerta_60d")
        self.company.write({"suplein_venc_umbral_60": 90, "suplein_venc_umbral_30": 50,
                            "suplein_venc_umbral_15": 20})
        self.assertEqual(lot.estado_vencimiento, "alerta_30d")
        self.assertEqual(self._lot(20).estado_vencimiento, "alerta_15d")
        self.assertEqual(self._lot(91).estado_vencimiento, "vigente")

    def test_umbrales_por_defecto_y_validacion(self):
        nueva = self.env["res.company"].create({"name": "Compañía prueba vencimientos"})
        self.assertEqual((nueva.suplein_venc_umbral_60, nueva.suplein_venc_umbral_30,
                          nueva.suplein_venc_umbral_15), (60, 30, 15))
        with self.assertRaises(ValidationError):
            self.company.write({"suplein_venc_umbral_30": 70})
        with self.assertRaises(ValidationError):
            self.company.write({"suplein_venc_umbral_15": 0})

    # --- Cron -----------------------------------------------------------------------
    def test_cron_recalcula_sin_tocar_stock(self):
        lot = self._lot(31)
        self.env["stock.quant"]._update_available_quantity(self.product, self.stock_location, 5, lot_id=lot)
        self.assertEqual(lot.estado_vencimiento, "alerta_60d")
        fecha = lot.expiration_date
        qty = lot.product_qty
        # Pasa un día: el cron baja a 30 días -> alerta_30d.
        with patch.object(type(self.Lot), "_suplein_hoy", return_value=self.today + timedelta(days=1)):
            self.Lot._cron_suplein_recalcular_vencimientos()
        lot.invalidate_recordset()
        self.assertEqual(lot.dias_restantes, 30)
        self.assertEqual(lot.estado_vencimiento, "alerta_30d")
        self.assertEqual(lot.expiration_date, fecha)
        self.assertEqual(lot.product_qty, qty)
        self.assertEqual(qty, 5)
        # Pasa el vencimiento.
        with patch.object(type(self.Lot), "_suplein_hoy", return_value=self.today + timedelta(days=32)):
            self.Lot._cron_suplein_recalcular_vencimientos()
        lot.invalidate_recordset()
        self.assertEqual(lot.estado_vencimiento, "vencido")
        self.assertEqual(lot.dias_restantes, -1)

    def test_cron_registrado(self):
        cron = self.env.ref("suplein_vencimientos.ir_cron_suplein_vencimientos_recalcular")
        self.assertTrue(cron.active)
        self.assertEqual(cron.interval_type, "days")
        self.assertEqual(cron.interval_number, 1)

    # --- Permisos -------------------------------------------------------------------
    def test_permisos(self):
        lot = self._lot(20)
        user_stock = new_test_user(self.env, login="test_venc_stock", groups="stock.group_stock_user")
        portal = new_test_user(self.env, login="test_venc_portal", groups="base.group_portal")
        # Un usuario de inventario lee el estado y la cantidad.
        leido = lot.with_user(user_stock).read(["dias_restantes", "estado_vencimiento", "product_qty"])[0]
        self.assertEqual(leido["estado_vencimiento"], "alerta_30d")
        # Pero no cambia los umbrales de la compañía.
        with self.assertRaises(AccessError):
            self.company.with_user(user_stock).write({"suplein_venc_umbral_60": 70})
        # El portal no ve lotes.
        with self.assertRaises(AccessError):
            lot.with_user(portal).read(["estado_vencimiento"])
        # El módulo no añade accesos propios (no amplía permisos sobre modelos existentes).
        accesos = self.env["ir.model.access"].search([]).filtered(
            lambda a: a.get_external_id().get(a.id, "").startswith("suplein_vencimientos."))
        self.assertFalse(accesos)
        # Menú restringido a usuarios de inventario.
        menu = self.env.ref("suplein_vencimientos.menu_stock_lot_vencimientos")
        self.assertEqual(menu.group_ids if "group_ids" in menu._fields else menu.groups_id,
                         self.env.ref("stock.group_stock_user"))

    def test_filtros_de_accion(self):
        proximo, vencido, vigente = self._lot(10), self._lot(-3), self._lot(200)
        ids = (proximo | vencido | vigente).ids
        dominio_proximos = [("estado_vencimiento", "in", ("alerta_60d", "alerta_30d", "alerta_15d"))]
        self.assertEqual(self.Lot.search(dominio_proximos + [("id", "in", ids)]), proximo)
        self.assertEqual(self.Lot.search([("estado_vencimiento", "=", "vencido"), ("id", "in", ids)]), vencido)
