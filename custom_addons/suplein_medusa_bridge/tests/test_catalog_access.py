# -*- coding: utf-8 -*-
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, new_test_user, tagged

SNAP_VALS = {"sku": "TEST-BR-ACC", "stock_publicado": 3, "precio_publicado": 1000, "publicado": True}


@tagged("post_install", "-at_install")
class TestCatalogAccess(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.bridge_user = cls.env.ref("suplein_medusa_bridge.user_medusa_bridge")
        cls.portal = new_test_user(cls.env, login="bridge_cat_portal", groups="base.group_portal")
        grupos_ventas = "base.group_user"
        if cls.env.ref("sales_team.group_sale_salesman", raise_if_not_found=False):
            grupos_ventas += ",sales_team.group_sale_salesman"
        cls.vendedor = new_test_user(cls.env, login="bridge_cat_sales", groups=grupos_ventas)
        cls.bodeguero = new_test_user(cls.env, login="bridge_cat_stock",
                                      groups="base.group_user,stock.group_stock_user")
        cls.admin = new_test_user(cls.env, login="bridge_cat_admin", groups="base.group_user,base.group_system")
        cls.foto = cls.env["suplein.medusa.catalog.snapshot"].create(dict(SNAP_VALS))
        cls.product = cls.env["product.product"].create({
            "name": "Producto acceso", "default_code": "TEST-BR-ACC-P", "type": "consu",
            "is_storable": True, "list_price": 1000})

    def test_usuario_tecnico_lee_y_escribe_foto_sin_borrar(self):
        Snap = self.env["suplein.medusa.catalog.snapshot"].with_user(self.bridge_user)
        self.assertTrue(Snap.search([("id", "=", self.foto.id)]))
        nueva = Snap.create(dict(SNAP_VALS, sku="TEST-BR-ACC-2"))
        nueva.write({"stock_publicado": 9})
        with self.assertRaises(AccessError):
            nueva.unlink()

    def test_usuario_tecnico_solo_lee_stock_y_productos(self):
        quant_model = self.env["stock.quant"].with_user(self.bridge_user)
        self.assertIsNotNone(quant_model.search_count([]))
        self.assertIsNotNone(self.env["stock.move"].with_user(self.bridge_user).search_count([]))
        self.assertIsNotNone(self.env["stock.lot"].with_user(self.bridge_user).search_count([]))
        bq = self.env["stock.warehouse"].search([("code", "=", "BQ")], limit=1).lot_stock_id
        with self.assertRaises(AccessError):
            quant_model.create({"product_id": self.product.id, "location_id": bq.id, "quantity": 5})
        with self.assertRaises(AccessError):
            self.env["stock.move"].with_user(self.bridge_user).create({
                "name": "x", "product_id": self.product.id, "product_uom": self.product.uom_id.id,
                "location_id": bq.id, "location_dest_id": bq.id})
        with self.assertRaises(AccessError):
            self.product.product_tmpl_id.with_user(self.bridge_user).write({"list_price": 1})
        with self.assertRaises(AccessError):
            self.product.with_user(self.bridge_user).write({"default_code": "TEST-BR-HACK"})
        self.assertFalse(self.bridge_user.has_group("stock.group_stock_user"))
        self.assertFalse(self.bridge_user.has_group("base.group_system"))

    def test_sin_privilegios_no_acceden_a_la_foto(self):
        for user in (self.portal, self.vendedor, self.bodeguero, self.env.ref("base.public_user")):
            with self.subTest(user=user.login):
                Snap = self.env["suplein.medusa.catalog.snapshot"].with_user(user)
                with self.assertRaises(AccessError):
                    Snap.search([])
                with self.assertRaises(AccessError):
                    self.foto.with_user(user).read(["sku"])
                with self.assertRaises(AccessError):
                    Snap.create(dict(SNAP_VALS, sku="TEST-BR-ACC-X"))
                with self.assertRaises(AccessError):
                    self.foto.with_user(user).write({"stock_publicado": 99})

    def test_admin_lectura_y_boton_manual(self):
        Snap = self.env["suplein.medusa.catalog.snapshot"].with_user(self.admin)
        self.assertEqual(Snap.search([("id", "=", self.foto.id)]), self.foto)
        with self.assertRaises(AccessError):
            self.foto.with_user(self.admin).write({"stock_publicado": 99})
        with self.assertRaises(AccessError):
            self.foto.with_user(self.admin).unlink()
        accion = Snap._accion_sincronizar_manual()
        self.assertEqual(accion["tag"], "display_notification")
        self.assertEqual(accion["params"]["type"], "success")
        foto = self.env["suplein.medusa.catalog.snapshot"].search([("sku", "=", "TEST-BR-ACC-P")])
        self.assertTrue(foto)
        self.assertEqual(foto.create_uid, self.bridge_user, "El trabajo lo hace el usuario técnico")

    def test_boton_manual_rechaza_no_administradores(self):
        for user in (self.vendedor, self.bodeguero):
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                self.env["suplein.medusa.catalog.snapshot"].with_user(user)._accion_sincronizar_manual()
        accion = self.env.ref("suplein_medusa_bridge.action_suplein_medusa_sincronizar_catalogo")
        self.assertEqual(accion.groups_id, self.env.ref("base.group_system"))
        for xmlid in ("menu_suplein_medusa_catalog_snapshot", "menu_suplein_medusa_sincronizar_catalogo"):
            menu = self.env.ref("suplein_medusa_bridge.%s" % xmlid)
            self.assertEqual(menu.groups_id, self.env.ref("base.group_system"))

    def test_stock_de_seguridad_solo_lo_edita_quien_edita_la_compania(self):
        company = self.env.company
        with self.assertRaises(AccessError):
            company.with_user(self.vendedor).write({"suplein_medusa_stock_seguridad": 5})
        company.with_user(self.admin).write({"suplein_medusa_stock_seguridad": 2})
        self.assertEqual(company.suplein_medusa_stock_seguridad, 2)
