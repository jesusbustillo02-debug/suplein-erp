# -*- coding: utf-8 -*-
from odoo.exceptions import AccessError
from odoo.tests import tagged

from .common import WooCommon


@tagged("post_install", "-at_install")
class TestWooAccess(WooCommon):

    def _user(self, login, xmlids):
        return self.env["res.users"].with_context(no_reset_password=True).create({
            "name": login, "login": login, "email": login + "@test.invalid",
            "groups_id": [(6, 0, [self.env.ref(x).id for x in xmlids])]})

    def test_gerente_de_ventas_opera_la_cola(self):
        gerente = self._user("woo_mgr_test", ["base.group_user", "sales_team.group_sale_manager"])
        tmpl = self.producto("TEST-W-ACL")
        Outbox = self.Outbox.with_user(gerente)
        self.assertTrue(Outbox.search([("product_tmpl_id", "=", tmpl.id)]))
        res = Outbox.action_procesar_cola()
        self.assertEqual(res["params"]["type"], "info")
        self.assertTrue(tmpl.suplein_woo_product_id)
        self.assertEqual(Outbox.action_probar_conexion()["params"]["type"], "success")

    def test_otros_usuarios_sin_acceso_pero_pueden_editar_productos(self):
        interno = self._user("woo_int_test", ["base.group_user"])
        portal = self._user("woo_portal_test", ["base.group_portal"])
        for user in (interno, portal):
            with self.subTest(user=user.login):
                with self.assertRaises(AccessError):
                    self.Outbox.with_user(user).search([])
                with self.assertRaises(AccessError):
                    self.Outbox.with_user(user).action_encolar_catalogo()
        public = self.env.ref("base.public_user")
        with self.assertRaises(AccessError):
            self.Outbox.with_user(public).search([])
        # Un usuario sin acceso a la cola no ve bloqueada la edición de productos.
        tmpl = self.producto("TEST-W-ACL2")
        editor = self._user("woo_stk_test", ["base.group_user", "stock.group_stock_manager"])
        tmpl.with_user(editor).list_price = 61000
        self.assertTrue(self.Outbox.search([("product_tmpl_id", "=", tmpl.id)]))


@tagged("post_install", "-at_install")
class TestWooBotones(WooCommon):

    def test_botones_via_call_kw_como_el_navegador(self):
        """`call_button` envía [ids] (aquí vacío o con registros): ninguno debe lanzar TypeError."""
        from odoo import api
        self.set_dry_run(True)   # la BD es la real: el catálogo encolado incluye productos ya enlazados
        self.producto("TEST-W-BTN")
        job = self.Outbox.search([], limit=1)
        for metodo in ("action_probar_conexion", "action_encolar_catalogo", "action_procesar_cola"):
            for ids in ([], job.ids):
                with self.subTest(metodo=metodo, ids=ids):
                    res = api.call_kw(self.Outbox, metodo, [ids], {})
                    self.assertEqual(res["tag"], "display_notification")
