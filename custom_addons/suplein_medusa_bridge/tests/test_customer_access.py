# -*- coding: utf-8 -*-
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, new_test_user, tagged


@tagged("post_install", "-at_install")
class TestCustomerAccess(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.bridge_user = cls.env.ref("suplein_medusa_bridge.user_medusa_bridge")
        cls.portal = new_test_user(cls.env, login="bridge_cus_portal", groups="base.group_portal")
        cls.vendedor = new_test_user(cls.env, login="bridge_cus_sales",
                                     groups="base.group_user,sales_team.group_sale_salesman")
        cls.gerente = new_test_user(cls.env, login="bridge_cus_manager",
                                    groups="base.group_user,sales_team.group_sale_manager")
        cls.admin = new_test_user(cls.env, login="bridge_cus_admin", groups="base.group_user,base.group_system")
        cls.cliente = cls.env["res.partner"].create({"name": "Cliente acceso test",
                                                     "medusa_customer_id": "cus_TEST_ACC"})
        # Al enlazarse, el contacto ya recibe su foto inicial (encolado automático).
        cls.foto = cls.env["suplein.medusa.customer.snapshot"].search([("partner_id", "=", cls.cliente.id)])
        cls.orden = cls.env["sale.order"].create({"partner_id": cls.cliente.id})
        cls.act = cls.env["suplein.premium.activacion"].create({
            "partner_id": cls.cliente.id, "sale_order_id": cls.orden.id, "tipo": "activacion",
            "desde_nuevo": "2026-01-01", "hasta_nuevo": "2027-01-01"})

    def test_usuario_tecnico_minimo_privilegio(self):
        Partner = self.env["res.partner"].with_user(self.bridge_user)
        nuevo = Partner.create({"name": "Alta puente test", "medusa_customer_id": "cus_TEST_ACC_2"})
        nuevo.write({"phone": "3990001111"})
        with self.assertRaises(AccessError):
            nuevo.unlink()
        Snap = self.env["suplein.medusa.customer.snapshot"].with_user(self.bridge_user)
        foto = Snap.search([("partner_id", "=", nuevo.id)])
        self.assertEqual(foto.create_uid, self.bridge_user, "La foto inicial la crea el usuario técnico")
        foto.write({"points_balance": 5})
        with self.assertRaises(AccessError):                         # SEC-12: sin contactos sueltos
            Partner.create({"name": "Sin enlace test"})
        otro = self.env["res.partner"].create({"name": "Sin enlace test"})
        self.assertTrue(Snap.create({"partner_id": otro.id, "medusa_customer_id": "cus_TEST_ACC_3"}))
        with self.assertRaises(AccessError):
            foto.unlink()
        with self.assertRaises(AccessError):
            self.act.with_user(self.bridge_user).write({"anios": 9})
        with self.assertRaises(AccessError):
            self.act.with_user(self.bridge_user).unlink()
        # Desde la Fase 4 solo ve pedidos web (regla de registro): las órdenes manuales le son
        # invisibles e intocables, y no puede crear ajustes de puntos.
        self.assertFalse(self.env["sale.order"].with_user(self.bridge_user).search([("id", "=", self.orden.id)]))
        with self.assertRaises(AccessError):
            self.orden.with_user(self.bridge_user).write({"note": "x"})
        with self.assertRaises(AccessError):
            self.env["suplein.puntos.movimiento"].with_user(self.bridge_user).create({
                "partner_id": nuevo.id, "tipo": "ajuste", "puntos": 1000, "motivo": "x"})
        for grupo in ("base.group_system", "sales_team.group_sale_salesman", "base.group_partner_manager"):
            self.assertFalse(self.bridge_user.has_group(grupo), grupo)

    def test_sin_privilegios_no_acceden(self):
        for user in (self.portal, self.vendedor, self.env.ref("base.public_user")):
            for registro in (self.foto, self.act):
                with self.subTest(user=user.login, modelo=registro._name):
                    with self.assertRaises(AccessError):
                        self.env[registro._name].with_user(user).search([])
                    with self.assertRaises(AccessError):
                        registro.with_user(user).read(["partner_id"])
                    with self.assertRaises(AccessError):
                        registro.with_user(user).write({"partner_id": self.cliente.id})

    def test_gerente_y_admin_solo_lectura(self):
        self.assertEqual(self.env["suplein.premium.activacion"].with_user(self.gerente).search(
            [("id", "=", self.act.id)]), self.act)
        with self.assertRaises(AccessError):
            self.act.with_user(self.gerente).write({"anios": 2})
        with self.assertRaises(AccessError):
            self.env["suplein.medusa.customer.snapshot"].with_user(self.gerente).search([])
        self.assertEqual(self.env["suplein.medusa.customer.snapshot"].with_user(self.admin).search(
            [("id", "=", self.foto.id)]), self.foto)
        with self.assertRaises(AccessError):
            self.foto.with_user(self.admin).write({"points_balance": 1})
        accion = self.env["suplein.medusa.customer.snapshot"].with_user(self.admin)._accion_sincronizar_manual()
        self.assertEqual(accion["params"]["type"], "success")
        with self.assertRaises(AccessError):
            self.env["suplein.medusa.customer.snapshot"].with_user(self.gerente)._accion_sincronizar_manual()
        for xmlid in ("menu_suplein_medusa_customer_snapshot", "menu_suplein_premium_activacion",
                      "menu_suplein_medusa_sincronizar_clientes"):
            self.assertEqual(self.env.ref("suplein_medusa_bridge.%s" % xmlid).groups_id,
                             self.env.ref("base.group_system"))

    def test_vendedor_sin_permiso_de_contactos_igual_activa_premium(self):
        """El vendedor solo confirma la orden; la vigencia la escribe el usuario técnico."""
        self.assertFalse(self.vendedor.has_group("base.group_partner_manager"))
        with self.assertRaises(AccessError):
            self.cliente.with_user(self.vendedor).write({"suplein_premium_hasta": "2030-01-01"})
        premium = self.env["product.product"].with_context(active_test=False).search(
            [("default_code", "=", "SUPLEIN-PREMIUM-ANUAL")], limit=1)
        if not premium:
            self.skipTest("No existe SUPLEIN-PREMIUM-ANUAL")
        cliente = self.env["res.partner"].create({"name": "Cliente vendedor test"})
        orden = self.env["sale.order"].with_user(self.vendedor).create({
            "partner_id": cliente.id,
            "order_line": [(0, 0, {"product_id": premium.id, "product_uom_qty": 1, "price_unit": 30000,
                                   "tax_id": [(5, 0, 0)]})]})
        orden.action_confirm()
        self.assertTrue(cliente.suplein_es_premium)
