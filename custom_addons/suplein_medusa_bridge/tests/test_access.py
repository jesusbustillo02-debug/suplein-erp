# -*- coding: utf-8 -*-
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, new_test_user, tagged

MODELOS = {
    "suplein.medusa.evento": {"event_id": "acc-evt-1", "event_type": "ping"},
    "suplein.medusa.outbox": {"event_type": "stock.updated", "dedupe_key": "acc-key-1", "payload_json": "{}"},
}


@tagged("post_install", "-at_install")
class TestMedusaBridgeAccess(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.bridge_user = cls.env.ref("suplein_medusa_bridge.user_medusa_bridge")
        cls.portal = new_test_user(cls.env, login="bridge_portal_test", groups="base.group_portal")
        grupos_ventas = "base.group_user"
        if cls.env.ref("sales_team.group_sale_salesman", raise_if_not_found=False):
            grupos_ventas += ",sales_team.group_sale_salesman"
        cls.vendedor = new_test_user(cls.env, login="bridge_sales_test", groups=grupos_ventas)
        cls.admin = new_test_user(cls.env, login="bridge_admin_test", groups="base.group_user,base.group_system")
        cls.public = cls.env.ref("base.public_user")
        # Registros existentes creados como superusuario (solo en el test, con rollback).
        cls.registros = {m: cls.env[m].create(dict(vals)) for m, vals in MODELOS.items()}

    def _vals_nuevos(self, modelo):
        vals = dict(MODELOS[modelo])
        vals["event_id" if modelo == "suplein.medusa.evento" else "dedupe_key"] += "-nuevo"
        return vals

    def test_portal_ventas_y_publico_sin_acceso(self):
        for user in (self.portal, self.vendedor, self.public):
            for modelo, registro in self.registros.items():
                with self.subTest(user=user.login, modelo=modelo):
                    Model = self.env[modelo].with_user(user)
                    with self.assertRaises(AccessError):
                        Model.search([])
                    with self.assertRaises(AccessError):
                        registro.with_user(user).read(["state"])
                    with self.assertRaises(AccessError):
                        registro.with_user(user).write({"attempts": 99})
                    with self.assertRaises(AccessError):
                        Model.create(self._vals_nuevos(modelo))
                    with self.assertRaises(AccessError):
                        registro.with_user(user).unlink()

    def test_usuario_tecnico_minimo_privilegio(self):
        self.assertFalse(self.bridge_user.share, "Usuario interno no interactivo")
        self.assertFalse(self.bridge_user.email)
        self.assertTrue(self.bridge_user.has_group("suplein_medusa_bridge.group_medusa_bridge_integration"))
        self.assertFalse(self.bridge_user.has_group("base.group_system"))
        self.assertFalse(self.bridge_user.has_group("base.group_erp_manager"))
        if self.env.ref("sales_team.group_sale_salesman", raise_if_not_found=False):
            self.assertFalse(self.bridge_user.has_group("sales_team.group_sale_salesman"))
        for modelo, registro in self.registros.items():
            with self.subTest(modelo=modelo):
                Model = self.env[modelo].with_user(self.bridge_user)
                self.assertTrue(Model.search([("id", "=", registro.id)]))
                nuevo = Model.create(self._vals_nuevos(modelo))
                nuevo.write({"attempts": 3})
                with self.assertRaises(AccessError):
                    nuevo.unlink()

    def test_admin_solo_lectura_para_auditoria(self):
        for modelo, registro in self.registros.items():
            with self.subTest(modelo=modelo):
                Model = self.env[modelo].with_user(self.admin)
                self.assertEqual(Model.search([("id", "=", registro.id)]).ids, registro.ids)
                self.assertTrue(registro.with_user(self.admin).read(["state"]))
                with self.assertRaises(AccessError):
                    registro.with_user(self.admin).write({"attempts": 99})
                with self.assertRaises(AccessError):
                    Model.create(self._vals_nuevos(modelo))
                with self.assertRaises(AccessError):
                    registro.with_user(self.admin).unlink()
        menu = self.env.ref("suplein_medusa_bridge.menu_suplein_medusa_root")
        self.assertEqual(menu.groups_id, self.env.ref("base.group_system"))
