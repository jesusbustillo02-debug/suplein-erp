# -*- coding: utf-8 -*-
from psycopg2 import IntegrityError
from psycopg2.errors import LockNotAvailable

from odoo import sql_db
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger


@tagged("post_install", "-at_install")
class TestSupleinPuntos(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Mov = cls.env["suplein.puntos.movimiento"]
        cls.env.company.write({
            "suplein_puntos_cop_por_bloque": 10000, "suplein_puntos_por_bloque": 500,
            "suplein_puntos_mult_premium": 1.5, "suplein_puntos_auto": True,
            "suplein_canje_puntos": 100, "suplein_canje_cop": 60, "suplein_canje_umbral_margen": 30.0,
            "suplein_canje_tope_alto": 15.0, "suplein_canje_tope_bajo": 10.0,
        })
        cls.std = cls.env["res.partner"].create({"name": "Cliente estándar test"})
        cls.prem = cls.env["res.partner"].create({"name": "Cliente premium test",
                                                  "is_company": True, "suplein_es_premium": True})
        Product = cls.env["product.product"]
        cls.product = Product.create({"name": "Proteína puntos test", "type": "consu",
                                      "is_storable": True, "list_price": 150000})
        cls.alto = Product.create({"name": "Margen 50 test", "type": "consu", "is_storable": True,
                                   "list_price": 100000, "standard_price": 50000})
        cls.bajo = Product.create({"name": "Margen 20 test", "type": "consu", "is_storable": True,
                                   "list_price": 100000, "standard_price": 80000})
        cls.justo = Product.create({"name": "Margen 30 test", "type": "consu", "is_storable": True,
                                    "list_price": 100000, "standard_price": 70000})
        cls.descuento = cls.env.ref("suplein_puntos.product_suplein_puntos_descuento")
        # Servicios: membresía (como SUPLEIN-PREMIUM-ANUAL) y envío (futuro).
        cls.membresia = Product.create({"name": "Membresía Premium test", "type": "service",
                                        "default_code": "TEST-PREMIUM-ANUAL", "list_price": 30000})
        cls.envio = Product.create({"name": "Envío test", "type": "service",
                                    "default_code": "TEST-ENVIO", "list_price": 10000})

    def _compra(self, partner, monto):
        """Compra real: una orden confirmada por `monto` genera su movimiento (único origen válido)."""
        order = self._orden(partner, [(self.product, monto)])
        order.action_confirm()
        return self.Mov.search([("sale_order_id", "=", order.id), ("tipo", "=", "compra")])

    def _dar(self, partner, puntos):
        return self.Mov.create({"partner_id": partner.id, "tipo": "ajuste", "puntos": puntos,
                                "motivo": "Saldo de prueba"})

    def _orden(self, partner, lineas=None):
        lineas = lineas or [(self.product, 150000)]
        return self.env["sale.order"].create({
            "partner_id": partner.id,
            "order_line": [(0, 0, {"product_id": p.id, "product_uom_qty": 1, "price_unit": precio,
                                   "tax_id": [(5, 0, 0)]}) for p, precio in lineas],
        })

    def _linea_descuento(self, order):
        return order.order_line.filtered(lambda l: l.product_id == self.descuento)

    # --- 1. Acumulación: 500 puntos por cada $ 10.000 y 1,5x Premium ------------------
    def test_standard_vs_premium(self):
        std = self._compra(self.std, 150000)
        prem = self._compra(self.prem, 150000)
        self.assertEqual((std.multiplicador, std.puntos), (1.0, 7500))      # 15 bloques × 500
        self.assertEqual((prem.multiplicador, prem.puntos), (1.5, 11250))   # 7500 × 1,5
        self.assertEqual(self.std.suplein_puntos_saldo, 7500)
        self.assertEqual(self.prem.suplein_puntos_saldo, 11250)

    def test_only_full_blocks_floor(self):
        self.assertEqual(self._compra(self.std, 9999).puntos, 0)
        self.assertEqual(self._compra(self.std, 10000).puntos, 500)
        self.assertEqual(self._compra(self.std, 19999.99).puntos, 500)
        self.assertEqual(self._compra(self.prem, 10000).puntos, 750)
        self.env.company.suplein_puntos_mult_premium = 1.33
        self.assertEqual(self._compra(self.prem, 10000).puntos, 665)
        self.env.company.write({"suplein_puntos_mult_premium": 1.5, "suplein_puntos_por_bloque": 333})
        self.assertEqual(self._compra(self.prem, 10000).puntos, 499)          # 499,5 -> 499

    def test_ledger_immutable_and_multiplier_frozen(self):
        mov = self._compra(self.std, 100000)
        self.std.suplein_es_premium = True                           # sube de nivel después
        self.env.company.suplein_puntos_cop_por_bloque = 5000        # cambia la regla después
        self.assertEqual((mov.multiplicador, mov.puntos), (1.0, 5000))
        with self.assertRaises(UserError):
            mov.puntos = 999
        mov.motivo = "Nota editable"
        self.assertEqual(self._compra(self.std, 100000).puntos, 15000)  # 20 bloques × 500 × 1,5

    def test_child_contact_uses_commercial_partner(self):
        hijo = self.env["res.partner"].create({"name": "Contacto hijo", "parent_id": self.prem.id})
        self.assertTrue(hijo.suplein_es_premium)
        mov = self._compra(hijo, 10000)
        self.assertEqual(mov.partner_id, self.prem)
        self.assertEqual(mov.puntos, 750)

    def test_redemption_and_adjustment(self):
        self._compra(self.std, 20000)                                # +1000
        red = self.Mov.create({"partner_id": self.std.id, "tipo": "redencion", "puntos": 400,
                               "motivo": "Canje shaker"})
        self.assertEqual(red.puntos, -400)
        self.Mov.create({"partner_id": self.std.id, "tipo": "ajuste", "puntos": 15, "motivo": "Bono"})
        self.Mov.create({"partner_id": self.std.id, "tipo": "ajuste", "puntos": -5, "motivo": "Corrección"})
        self.assertEqual(self.std.suplein_puntos_saldo, 610)
        with self.assertRaises(ValidationError):                    # saldo insuficiente
            self.Mov.create({"partner_id": self.std.id, "tipo": "redencion", "puntos": 611})
        with self.assertRaises(ValidationError):                    # ajuste sin motivo
            self.Mov.create({"partner_id": self.std.id, "tipo": "ajuste", "puntos": 3})

    # --- 2. Canje: 100 puntos = $ 60 y topes por margen -------------------------------
    def test_redemption_value(self):
        a_cop, a_pts = self.Mov._puntos_a_cop, self.Mov._cop_a_puntos_max
        self.assertEqual((a_cop(100), a_cop(150), a_cop(99), a_cop(0), a_cop(-5)), (60, 90, 59, 0, 0))
        self.assertEqual((a_pts(60), a_pts(25000), a_pts(59)), (100, 41666, 98))
        order = self._orden(self.std)
        self.assertEqual(order._suplein_puntos_normalizar(101), 100)    # 101 pts valen lo mismo que 100
        self.assertEqual(order._suplein_puntos_normalizar(41666), 41665)

    def test_margin_caps_per_line(self):
        order = self._orden(self.std, [(self.alto, 100000), (self.bajo, 100000), (self.justo, 100000),
                                       (self.product, 100000)])       # product sin costo
        filas, tope = order._suplein_puntos_topes()
        por_producto = {f["line"].product_id: f for f in filas}
        self.assertAlmostEqual(por_producto[self.alto]["margen"], 50.0)
        self.assertEqual(por_producto[self.alto]["pct"], 15.0)
        self.assertEqual(por_producto[self.bajo]["pct"], 10.0)
        self.assertEqual(por_producto[self.justo]["pct"], 10.0)          # exactamente 30 % -> 10 %
        self.assertIsNone(por_producto[self.product]["margen"])          # sin costo -> 10 %
        self.assertEqual(por_producto[self.product]["pct"], 10.0)
        self.assertEqual(tope, 15000 + 10000 + 10000 + 10000)

    def test_redeem_clipped_to_margin_cap(self):
        self._dar(self.std, 100000)
        order = self._orden(self.std, [(self.alto, 100000), (self.bajo, 100000)])   # tope 25.000
        wiz = self.env["suplein.puntos.canje.wizard"].create({"order_id": order.id})
        self.assertEqual((wiz.tope_cop, wiz.saldo, wiz.max_puntos), (25000, 100000, 41665))
        self.assertIn("margen 50,0 % -> tope 15 %", wiz.resumen)
        self.assertIn("margen 20,0 % -> tope 10 %", wiz.resumen)
        wiz.puntos = 999999
        self.assertTrue(wiz.recortado)
        self.assertEqual((wiz.puntos_aplicados, wiz.valor_cop), (41665, 24999))
        action = wiz.action_confirmar()
        self.assertEqual(action["params"]["type"], "warning")
        linea = self._linea_descuento(order)
        self.assertEqual((linea.price_unit, linea.price_total, linea.tax_id.ids), (-24999, -24999, []))
        self.assertEqual(order._suplein_puntos_canje()[0].puntos, -41665)
        self.assertEqual(order._suplein_puntos_canje()[0].monto_cop, 24999)
        self.assertEqual(self.std.suplein_puntos_saldo, 100000 - 41665)
        self.assertEqual(order.amount_total, 200000 - 24999)

    def test_redeem_clipped_to_balance_and_blocked(self):
        self._dar(self.std, 1000)
        order = self._orden(self.std, [(self.alto, 100000)])
        mov, recortado = order._suplein_puntos_canjear(5000)
        self.assertTrue(recortado)
        self.assertEqual((mov.puntos, mov.monto_cop), (-1000, 600))
        self.assertEqual(self.std.suplein_puntos_saldo, 0)
        with self.assertRaises(UserError):                         # un canje por orden
            order._suplein_puntos_canjear(10)
        sin_saldo = self._orden(self.std, [(self.alto, 100000)])
        with self.assertRaises(UserError):                         # saldo 0 -> bloqueado
            sin_saldo._suplein_puntos_canjear(100)
        self._dar(self.std, 500)
        sin_saldo.action_confirm()
        with self.assertRaises(UserError):                         # orden confirmada -> bloqueado
            sin_saldo._suplein_puntos_canjear(100)

    def test_confirm_requires_matching_discount_and_accrues_on_net(self):
        self._dar(self.prem, 50000)
        order = self._orden(self.prem, [(self.alto, 100000), (self.bajo, 100000)])
        order._suplein_puntos_canjear(41665)                       # descuento 24.999
        self._linea_descuento(order).price_unit = -30000            # alguien lo edita a mano
        with self.assertRaises(UserError):
            order.action_confirm()
        self._linea_descuento(order).price_unit = -24999
        order.action_confirm()
        compra = self.Mov.search([("sale_order_id", "=", order.id), ("tipo", "=", "compra")])
        self.assertEqual(compra.monto_cop, 175001)                  # se gana sobre lo pagado
        self.assertEqual(compra.puntos, 17 * 500 * 1.5)

    def test_cancel_and_void_return_points_once(self):
        self._dar(self.std, 10000)
        order = self._orden(self.std, [(self.alto, 100000)])
        order._suplein_puntos_canjear(10000)                       # tope 15.000 > 6.000 del saldo
        self.assertEqual(self.std.suplein_puntos_saldo, 0)
        order.action_cancel()
        self.assertEqual(self.std.suplein_puntos_saldo, 10000)
        self.assertFalse(order._suplein_puntos_canje()[1])
        order._suplein_puntos_revertir_canje()                     # idempotente
        self.assertEqual(self.Mov.search_count([("sale_order_id", "=", order.id), ("tipo", "=", "reverso")]), 1)
        otra = self._orden(self.std, [(self.alto, 100000)])
        otra._suplein_puntos_canjear(500)
        otra.action_suplein_puntos_anular_canje()
        self.assertFalse(self._linea_descuento(otra))
        self.assertEqual(self.std.suplein_puntos_saldo, 10000)
        with self.assertRaises(UserError):                         # la orden ya usó su canje
            otra._suplein_puntos_canjear(500)

    def test_reverse_cannot_create_points(self):
        self._dar(self.std, 1000)
        order = self._orden(self.std, [(self.alto, 100000)])
        order._suplein_puntos_canjear(1000)
        with self.assertRaises(ValidationError):
            self.Mov.create({"partner_id": self.std.id, "tipo": "reverso", "puntos": 5000,
                             "sale_order_id": order.id})
        sin_canje = self._orden(self.std)
        with self.assertRaises(ValidationError):
            self.Mov.create({"partner_id": self.std.id, "tipo": "reverso", "puntos": 10,
                             "sale_order_id": sin_canje.id})

    def test_copy_does_not_carry_discount(self):
        self._dar(self.std, 1000)
        order = self._orden(self.std, [(self.alto, 100000)])
        order._suplein_puntos_canjear(1000)
        copia = order.copy()
        self.assertFalse(self._linea_descuento(copia))
        self.assertEqual(copia.order_line.product_id, self.alto)

    # --- 3. Idempotencia y no duplicación ---------------------------------------------
    def test_confirm_hook_and_sync_idempotent(self):
        order = self._orden(self.prem)
        order.action_confirm()
        snap = (order.state, order.amount_total, order.write_date, order.order_line.price_subtotal)
        mov = self.Mov.search([("sale_order_id", "=", order.id)])
        self.assertEqual(len(mov), 1)
        self.assertEqual((mov.tipo, mov.monto_cop, mov.puntos), ("compra", 150000, 11250))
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
        self.assertEqual(self.Mov.search([("sale_order_id", "=", order.id)]).puntos, 7500)

    def test_unique_movements_per_order_db(self):
        order = self._orden(self.std)
        order.action_confirm()
        with mute_logger("odoo.sql_db"), self.assertRaises(IntegrityError), self.cr.savepoint():
            self.Mov.create({"partner_id": self.std.id, "tipo": "compra", "monto_cop": 1000,
                             "sale_order_id": order.id})
        self._dar(self.std, 20000)
        cot = self._orden(self.std, [(self.alto, 100000)])
        cot._suplein_puntos_canjear(100)
        with mute_logger("odoo.sql_db"), self.assertRaises(IntegrityError), self.cr.savepoint():
            self.Mov.create({"partner_id": self.std.id, "tipo": "redencion", "puntos": 100,
                             "sale_order_id": cot.id})

    def test_salesman_can_redeem_but_not_adjust(self):
        vendedor = new_test_user(self.env, login="vendedor_puntos_test",
                                 groups="sales_team.group_sale_salesman")
        Mov = self.Mov.with_user(vendedor)
        self._compra(self.std, 50000)                                # +2500
        self.Mov.create({"partner_id": self.std.id, "tipo": "redencion", "puntos": 10})
        with self.assertRaises(AccessError):                         # SEC-02: sin creación directa
            Mov.create({"partner_id": self.std.id, "tipo": "redencion", "puntos": 10})
        with self.assertRaises(AccessError):
            Mov.create({"partner_id": self.std.id, "tipo": "ajuste", "puntos": 10, "motivo": "x"})
        with self.assertRaises(AccessError):
            Mov.search([], limit=1).unlink()
        order = self._orden(self.std, [(self.alto, 100000)])
        order.user_id = vendedor
        order = order.with_user(vendedor)
        wiz = self.env["suplein.puntos.canje.wizard"].with_user(vendedor).create({"order_id": order.id})
        wiz.action_confirmar()
        self.assertEqual(order._suplein_puntos_canje()[0].puntos, -2490)  # saldo 2490 -> 1494 COP

    # --- SEC-02: los movimientos solo nacen de los flujos internos ---------------------
    def test_sec02_vendedor_no_acuna_puntos(self):
        vendedor = new_test_user(self.env, login="vendedor_sec02_test",
                                 groups="sales_team.group_sale_salesman")
        Mov = self.Mov.with_user(vendedor)
        for tipo, extra in (("compra", {"monto_cop": 20000000}), ("redencion", {"puntos": 1}),
                            ("reverso", {"puntos": 10}), ("anulacion", {"puntos": 10})):
            with self.assertRaises(AccessError, msg=tipo):
                Mov.create(dict({"partner_id": self.std.id, "tipo": tipo}, **extra))
        self.assertFalse(self.Mov.search([("partner_id", "=", self.std.id)]))
        # Por los flujos normales sí: confirmar genera la compra y el asistente canjea.
        order = self._orden(self.std, [(self.alto, 100000)])
        order.user_id = vendedor
        order.with_user(vendedor).action_confirm()
        compra = self.Mov.search([("sale_order_id", "=", order.id)])
        self.assertEqual((compra.tipo, compra.puntos, compra.user_id), ("compra", 5000, vendedor))
        cot = self._orden(self.std, [(self.alto, 100000)])
        cot.user_id = vendedor
        wiz = self.env["suplein.puntos.canje.wizard"].with_user(vendedor).create({"order_id": cot.id})
        wiz.action_confirmar()
        canje = cot._suplein_puntos_canje()[0]
        self.assertEqual((canje.puntos, canje.monto_cop, canje.user_id), (-5000, 3000, vendedor))
        cot.with_user(vendedor).action_suplein_puntos_anular_canje()
        self.assertEqual(self.std.suplein_puntos_saldo, 5000)

    def test_sec02_compra_exige_orden_confirmada_y_su_base(self):
        with self.assertRaisesRegex(ValidationError, "orden de venta confirmada"), self.cr.savepoint():
            self.Mov.create({"partner_id": self.std.id, "tipo": "compra", "monto_cop": 20000000})
        cot = self._orden(self.std)
        with self.assertRaisesRegex(ValidationError, "orden de venta confirmada"), self.cr.savepoint():
            self.Mov.create({"partner_id": self.std.id, "tipo": "compra", "monto_cop": 150000,
                             "sale_order_id": cot.id})
        self.env.company.suplein_puntos_auto = False
        order = self._orden(self.std)
        order.action_confirm()
        with self.assertRaisesRegex(ValidationError, "base elegible"), self.cr.savepoint():
            self.Mov.create({"partner_id": self.std.id, "tipo": "compra", "monto_cop": 1500000,
                             "sale_order_id": order.id})
        with self.assertRaisesRegex(ValidationError, "cliente y la compañía"), self.cr.savepoint():
            self.Mov.create({"partner_id": self.prem.id, "tipo": "compra", "monto_cop": 150000,
                             "sale_order_id": order.id})
        with self.assertRaisesRegex(ValidationError, "regla vigente"), self.cr.savepoint():
            self.Mov.create({"partner_id": self.std.id, "tipo": "compra", "monto_cop": 150000,
                             "sale_order_id": order.id, "puntos": 999999})
        with self.assertRaisesRegex(ValidationError, "regla vigente"), self.cr.savepoint():
            self.Mov.create({"partner_id": self.std.id, "tipo": "compra", "monto_cop": 150000,
                             "sale_order_id": order.id, "multiplicador": 10.0})
        ok = self.Mov.create({"partner_id": self.std.id, "tipo": "compra", "monto_cop": 150000,
                              "sale_order_id": order.id})
        self.assertEqual(ok.puntos, 7500)

    def test_sec02_redencion_respeta_la_tasa(self):
        self._dar(self.std, 10000)
        with self.assertRaisesRegex(ValidationError, "tasa vigente"), self.cr.savepoint():
            self.Mov.create({"partner_id": self.std.id, "tipo": "redencion", "puntos": 100,
                             "monto_cop": 500000})
        red = self.Mov.create({"partner_id": self.std.id, "tipo": "redencion", "puntos": 100})
        self.assertEqual((red.puntos, red.monto_cop), (-100, 60))

    # --- 4. Fase 0: bloqueo concurrente, anulación al cancelar y servicios ------------
    def _cancelar(self, order):
        if order.locked:
            order.action_unlock()
        return order.with_context(disable_cancel_warning=True).action_cancel()

    def _bloqueo_externo(self, partner):
        """Bloquea la fila del cliente desde otra conexión, como lo haría otra transacción que
        está actualizando su saldo (un UPDATE toma FOR NO KEY UPDATE). Ese bloqueo no choca con
        los FOR KEY SHARE que el test toma al crear registros que apuntan al cliente, pero sí
        con el FOR UPDATE del canje. El cliente debe existir fuera de la transacción del test."""
        otra = sql_db.db_connect(self.env.cr.dbname).cursor()
        try:
            otra.execute("SELECT id FROM res_partner WHERE id = %s FOR NO KEY UPDATE NOWAIT",
                         (partner.id,))
        except Exception:
            otra.close()
            raise
        return otra

    def test_debit_locks_partner_row(self):
        cliente = self.env.ref("base.partner_root")        # fila ya confirmada en la base
        saldo_inicial = cliente.suplein_puntos_saldo
        order = self._orden(cliente, [(self.alto, 100000)])
        otra = self._bloqueo_externo(cliente)
        try:
            # Redención directa: espera el bloqueo del cliente antes de validar el saldo.
            with mute_logger("odoo.sql_db"), self.assertRaises(LockNotAvailable), self.cr.savepoint():
                self.env.cr.execute("SET LOCAL lock_timeout = '300ms'")
                self.Mov.create({"partner_id": cliente.id, "tipo": "redencion", "puntos": 1})
            # Canje desde la cotización: bloquea antes de leer el saldo y calcular el máximo.
            with mute_logger("odoo.sql_db"), self.assertRaises(LockNotAvailable), self.cr.savepoint():
                self.env.cr.execute("SET LOCAL lock_timeout = '300ms'")
                order._suplein_puntos_canjear(100)
        finally:
            otra.rollback()
            otra.close()
        # Liberado el bloqueo, las sumas no tocan la fila (no se bloquean) y el canje funciona.
        self._dar(cliente, 1000)
        order._suplein_puntos_canjear(100)
        self.assertEqual(cliente.suplein_puntos_saldo, saldo_inicial + 900)

    def test_balance_never_negative(self):
        self._dar(self.std, 1000)
        primera = self._orden(self.std, [(self.alto, 100000)])
        primera._suplein_puntos_canjear(1000)
        self.assertEqual(self.std.suplein_puntos_saldo, 0)
        segunda = self._orden(self.std, [(self.alto, 100000)])
        with self.assertRaises(UserError):                         # mismo saldo, segundo canje
            segunda._suplein_puntos_canjear(1000)
        with self.assertRaises(ValidationError):
            self.Mov.create({"partner_id": self.std.id, "tipo": "redencion", "puntos": 1})
        with self.assertRaises(ValidationError):
            self.Mov.create({"partner_id": self.std.id, "tipo": "ajuste", "puntos": -1,
                             "motivo": "Corrección"})
        self.assertEqual(self.std.suplein_puntos_saldo, 0)

    def test_cancel_returns_redemption_and_voids_earned_points_once(self):
        self._dar(self.std, 10000)
        order = self._orden(self.std, [(self.alto, 100000)])
        order._suplein_puntos_canjear(10000)                       # descuento 6.000
        order.action_confirm()
        compra = self.Mov.search([("sale_order_id", "=", order.id), ("tipo", "=", "compra")])
        self.assertEqual((compra.monto_cop, compra.puntos), (94000, 4500))
        compra_antes = (compra.puntos, compra.monto_cop, compra.write_date)
        self.assertEqual(self.std.suplein_puntos_saldo, 4500)
        self._cancelar(order)
        self.assertEqual(order.state, "cancel")
        anulacion = self.Mov.search([("sale_order_id", "=", order.id), ("tipo", "=", "anulacion")])
        self.assertEqual((anulacion.puntos, anulacion.monto_cop), (-4500, 94000))
        self.assertEqual(self.std.suplein_puntos_saldo, 10000)     # canje devuelto, compra anulada
        # Reintentos: volver a cancelar o llamar directo no duplica nada.
        order.action_draft()
        self._cancelar(order)
        self.assertFalse(order._suplein_puntos_anular_compra())
        order._suplein_puntos_revertir_canje()
        conteo = {t: self.Mov.search_count([("sale_order_id", "=", order.id), ("tipo", "=", t)])
                  for t in ("compra", "redencion", "reverso", "anulacion")}
        self.assertEqual(conteo, {"compra": 1, "redencion": 1, "reverso": 1, "anulacion": 1})
        self.assertEqual(self.std.suplein_puntos_saldo, 10000)
        self.assertEqual(compra_antes, (compra.puntos, compra.monto_cop, compra.write_date))

    def test_cancel_after_points_spent_leaves_debt(self):
        order = self._orden(self.std)                               # 150.000 -> 7.500 puntos
        order.action_confirm()
        self.Mov.create({"partner_id": self.std.id, "tipo": "redencion", "puntos": 7500})
        self._cancelar(order)                                       # la cancelación no se bloquea
        self.assertEqual(self.std.suplein_puntos_saldo, -7500)
        with self.assertRaises(ValidationError):
            self.Mov.create({"partner_id": self.std.id, "tipo": "redencion", "puntos": 1})
        cot = self._orden(self.std, [(self.alto, 100000)])
        with self.assertRaises(UserError):
            cot._suplein_puntos_canjear(100)

    def test_void_must_match_purchase_and_is_unique(self):
        order = self._orden(self.std)
        order.action_confirm()                                      # compra de 7.500
        with self.assertRaises(ValidationError):                    # no coincide con la compra
            self.Mov.create({"partner_id": self.std.id, "tipo": "anulacion", "puntos": 100,
                             "sale_order_id": order.id})
        sin_compra = self._orden(self.std)
        with self.assertRaises(ValidationError):                    # orden sin compra
            self.Mov.create({"partner_id": self.std.id, "tipo": "anulacion", "puntos": 10,
                             "sale_order_id": sin_compra.id})
        self._cancelar(order)
        with mute_logger("odoo.sql_db"), self.assertRaises(IntegrityError), self.cr.savepoint():
            self.Mov.create({"partner_id": self.std.id, "tipo": "anulacion", "puntos": 7500,
                             "sale_order_id": order.id})

    def test_cancel_quotation_without_purchase_has_no_void(self):
        order = self._orden(self.std)
        order.action_cancel()                                       # cotización: no ganó puntos
        self.assertFalse(self.Mov.search([("sale_order_id", "=", order.id)]))

    def test_services_do_not_accrue_points(self):
        order = self._orden(self.std, [(self.product, 150000), (self.membresia, 30000),
                                       (self.envio, 10000)])
        self.assertEqual(order.amount_total, 190000)
        self.assertEqual(order._suplein_puntos_base_compra(), 150000)
        order.action_confirm()
        compra = self.Mov.search([("sale_order_id", "=", order.id), ("tipo", "=", "compra")])
        self.assertEqual((compra.monto_cop, compra.puntos), (150000, 7500))
        solo_membresia = self._orden(self.prem, [(self.membresia, 30000)])
        solo_membresia.action_confirm()
        self.assertFalse(self.Mov.search([("sale_order_id", "=", solo_membresia.id)]))
        self.Mov._sync_from_sales()                                 # tampoco por sincronización
        self.assertFalse(self.Mov.search([("sale_order_id", "=", solo_membresia.id)]))

    def test_services_excluded_from_redemption_cap(self):
        order = self._orden(self.std, [(self.alto, 100000), (self.membresia, 30000),
                                       (self.envio, 10000)])
        filas, tope = order._suplein_puntos_topes()
        self.assertEqual([f["line"].product_id for f in filas], [self.alto])
        self.assertEqual(tope, 15000)                               # solo el 15 % de la línea física
        solo_servicios = self._orden(self.std, [(self.membresia, 30000), (self.envio, 10000)])
        self.assertEqual(solo_servicios._suplein_puntos_topes(), ([], 0))
        self._dar(self.std, 100000)
        with self.assertRaises(UserError):                          # sin líneas físicas no hay canje
            solo_servicios._suplein_puntos_canjear(1000)

    def test_cap_uses_net_price_after_coupon(self):
        order = self._orden(self.std, [(self.alto, 100000)])
        order.order_line.discount = 10                              # cupón aplicado en la línea
        filas, tope = order._suplein_puntos_topes()
        self.assertEqual(filas[0]["valor"], 90000)
        self.assertAlmostEqual(filas[0]["margen"], 44.4444, places=3)   # (90.000 − 50.000) / 90.000
        self.assertEqual(tope, 13500)                               # 15 % del neto pagado
