# -*- coding: utf-8 -*-
from psycopg2 import IntegrityError

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger


@tagged("post_install", "-at_install")
class TestSupleinPuntos(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Mov = cls.env["suplein.puntos.movimiento"]
        cls.env.company.write({"suplein_puntos_cop_por_punto": 1000,
                               "suplein_puntos_mult_premium": 1.5,
                               "suplein_puntos_auto": True})
        cls.std = cls.env["res.partner"].create({"name": "Cliente estándar test"})
        cls.prem = cls.env["res.partner"].create({"name": "Cliente premium test",
                                                  "is_company": True, "suplein_es_premium": True})
        cls.product = cls.env["product.product"].create({
            "name": "Proteína puntos test", "type": "consu", "is_storable": True, "list_price": 150000})

    def _compra(self, partner, monto):
        return self.Mov.create({"partner_id": partner.id, "tipo": "compra", "monto_cop": monto})

    def _orden(self, partner, precio=150000):
        return self.env["sale.order"].create({
            "partner_id": partner.id,
            "order_line": [(0, 0, {"product_id": self.product.id, "product_uom_qty": 1,
                                   "price_unit": precio, "tax_id": [(5, 0, 0)]})],
        })

    def test_standard_vs_premium(self):
        std = self._compra(self.std, 150000)
        prem = self._compra(self.prem, 150000)
        self.assertEqual((std.multiplicador, std.puntos), (1.0, 150))
        self.assertEqual((prem.multiplicador, prem.puntos), (1.5, 225))
        self.assertEqual(self.std.suplein_puntos_saldo, 150)
        self.assertEqual(self.prem.suplein_puntos_saldo, 225)

    def test_rounding_half_up(self):
        self.assertEqual(self._compra(self.std, 1500).puntos, 2)    # 1.5 -> 2
        self.assertEqual(self._compra(self.std, 1499).puntos, 1)
        self.assertEqual(self._compra(self.prem, 1000).puntos, 2)   # 1.5 -> 2

    def test_redemption_and_adjustment(self):
        self._compra(self.std, 100000)                               # +100
        red = self.Mov.create({"partner_id": self.std.id, "tipo": "redencion", "puntos": 40,
                               "motivo": "Canje shaker"})
        self.assertEqual(red.puntos, -40)                            # el signo se normaliza
        self.assertEqual(self.std.suplein_puntos_saldo, 60)
        self.Mov.create({"partner_id": self.std.id, "tipo": "ajuste", "puntos": 15, "motivo": "Bono"})
        self.Mov.create({"partner_id": self.std.id, "tipo": "ajuste", "puntos": -5, "motivo": "Corrección"})
        self.assertEqual(self.std.suplein_puntos_saldo, 70)
        with self.assertRaises(ValidationError):                    # saldo insuficiente
            self.Mov.create({"partner_id": self.std.id, "tipo": "redencion", "puntos": 71})
        with self.assertRaises(ValidationError):                    # ajuste sin motivo
            self.Mov.create({"partner_id": self.std.id, "tipo": "ajuste", "puntos": 3})

    def test_ledger_immutable_and_multiplier_frozen(self):
        mov = self._compra(self.std, 100000)
        self.std.suplein_es_premium = True                           # sube de nivel después
        self.env.company.suplein_puntos_cop_por_punto = 500          # cambia la regla después
        self.assertEqual((mov.multiplicador, mov.puntos), (1.0, 100))
        with self.assertRaises(UserError):
            mov.puntos = 999
        mov.motivo = "Nota editable"
        self.assertEqual(self._compra(self.std, 100000).puntos, 300)  # nuevos: 100000/500 × 1.5

    def test_child_contact_uses_commercial_partner(self):
        hijo = self.env["res.partner"].create({"name": "Contacto hijo", "parent_id": self.prem.id})
        self.assertTrue(hijo.suplein_es_premium)                     # campo comercial heredado
        mov = self._compra(hijo, 10000)
        self.assertEqual(mov.partner_id, self.prem)
        self.assertEqual(mov.puntos, 15)

    def test_confirm_hook_and_sync_idempotent(self):
        order = self._orden(self.prem)
        order.action_confirm()
        snap = (order.state, order.amount_total, order.write_date, order.order_line.price_subtotal)
        mov = self.Mov.search([("sale_order_id", "=", order.id)])
        self.assertEqual(len(mov), 1)
        self.assertEqual((mov.tipo, mov.monto_cop, mov.puntos), ("compra", 150000, 225))
        first = self.Mov._sync_from_sales()
        second = self.Mov._sync_from_sales()
        self.assertEqual(second["creados"], 0)
        self.assertEqual(self.Mov.search_count([("sale_order_id", "=", order.id)]), 1)
        self.assertGreaterEqual(first["ordenes"], 1)
        self.assertEqual(snap, (order.state, order.amount_total, order.write_date,
                                order.order_line.price_subtotal))
        action = self.Mov.action_sync_from_sales()
        self.assertEqual(action["type"], "ir.actions.client")

    def test_auto_disabled(self):
        self.env.company.suplein_puntos_auto = False
        order = self._orden(self.std)
        order.action_confirm()
        self.assertFalse(self.Mov.search([("sale_order_id", "=", order.id)]))
        self.Mov._sync_from_sales()
        self.assertEqual(self.Mov.search([("sale_order_id", "=", order.id)]).puntos, 150)

    def test_unique_purchase_per_order_db(self):
        order = self._orden(self.std)
        order.action_confirm()
        with mute_logger("odoo.sql_db"), self.assertRaises(IntegrityError), self.cr.savepoint():
            self.Mov.create({"partner_id": self.std.id, "tipo": "compra", "monto_cop": 1000,
                             "sale_order_id": order.id})

    def test_salesman_cannot_adjust(self):
        vendedor = new_test_user(self.env, login="vendedor_puntos_test",
                                 groups="sales_team.group_sale_salesman")
        Mov = self.Mov.with_user(vendedor)
        self._compra(self.std, 50000)
        Mov.create({"partner_id": self.std.id, "tipo": "redencion", "puntos": 10})
        with self.assertRaises(AccessError):
            Mov.create({"partner_id": self.std.id, "tipo": "ajuste", "puntos": 10, "motivo": "x"})
        with self.assertRaises(AccessError):
            Mov.search([], limit=1).unlink()
