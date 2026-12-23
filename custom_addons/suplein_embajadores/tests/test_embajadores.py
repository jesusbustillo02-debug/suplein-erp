# -*- coding: utf-8 -*-
"""Reglas del programa de embajadores. Datos sintéticos; todo se revierte al terminar cada test."""
from datetime import timedelta

from psycopg2 import IntegrityError

from odoo import Command, fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import Form, TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger


class EmbajadoresCommon(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.gerente = new_test_user(cls.env, login="emb_gerente",
                                    groups="base.group_user,sales_team.group_sale_manager")
        cls.vendedor = new_test_user(cls.env, login="emb_vendedor",
                                     groups="base.group_user,sales_team.group_sale_salesman")
        Partner = cls.env["res.partner"]
        cls.partner = Partner.create({"name": "Embajadora Test", "email": "Embajadora.Test@example.com",
                                      "phone": "+57 399 111 0001"})
        cls.cliente = Partner.create({"name": "Seguidor Test", "email": "seguidor.test@example.com",
                                      "phone": "3991110002"})
        Product = cls.env["product.product"]
        cls.fisico = Product.create({"name": "Whey emb", "default_code": "TEST-EMB-FIS", "type": "consu",
                                     "list_price": 100000, "taxes_id": [Command.clear()]})
        cls.servicio = Product.create({"name": "Servicio emb", "default_code": "TEST-EMB-SRV", "type": "service",
                                       "list_price": 30000, "taxes_id": [Command.clear()]})
        cls.Embajador = cls.env["suplein.embajador"]
        cls.Comision = cls.env["suplein.embajador.comision"]
        cls.embajador = cls.Embajador.create({"partner_id": cls.partner.id, "slug": "test-emb-uno"})
        cls.embajador.action_aprobar()

    def _otro(self, slug, aprobar=True, **vals):
        partner = self.env["res.partner"].create({"name": "Otro %s" % slug})
        emb = self.Embajador.create(dict(vals, partner_id=partner.id, slug=slug))
        if aprobar:
            emb.action_aprobar()
        return emb

    def _pedido(self, confirmar=True, embajador=None, lineas=None, **vals):
        order = self.env["sale.order"].create(dict({
            "partner_id": self.cliente.id,
            "user_id": self.vendedor.id,
            "suplein_ambassador_id": (self.embajador if embajador is None else embajador).id,
            "order_line": [Command.create({"product_id": p.id, "product_uom_qty": q, "price_unit": precio,
                                           "tax_id": [Command.clear()]})
                           for p, q, precio in (lineas or [(self.fisico, 2, 90000)])]}, **vals))
        if confirmar:
            order.action_confirm()
        return order

    def _comision(self, order):
        return self.Comision.search([("sale_order_id", "=", order.id)])

    def _entregar(self, order):
        self.patch(self.registry["sale.order"], "_suplein_embajador_entregado", lambda rec: rec.id == order.id)
        order._suplein_embajador_aprobar_entregados()


@tagged("post_install", "-at_install")
class TestEmbajador(EmbajadoresCommon):

    def test_normaliza_y_deriva_codigo(self):
        emb = self._otro(" @Test-Emb-Dos ", aprobar=False)
        self.assertEqual((emb.slug, emb.coupon_code, emb.state), ("test-emb-dos", "TESTEMBDOS", "pending"))
        emb.slug = "test-emb-tres"
        self.assertEqual(emb.coupon_code, "TESTEMBTRES")
        emb.coupon_code = "testpropio"
        self.assertEqual(emb.coupon_code, "TESTPROPIO")
        self.assertFalse(emb.alias_ids, "Sin aprobar no hay enlaces en uso que conservar")

    def test_slug_y_codigo_invalidos_reservados_o_repetidos(self):
        for slug in ("ab", "-abc", "con espacio", "tilde-á", "a" * 31, "admin", "Embajadores", "e",
                     "TEST-EMB-UNO"):
            with self.subTest(slug=slug), self.assertRaises(ValidationError), self.env.cr.savepoint():
                self._otro(slug, aprobar=False)
        for codigo in ("BIENVENIDO10", "bienvenido10", "CON-GUION", "CON ESPACIO", "testembuno", "AB"):
            with self.subTest(codigo=codigo), self.assertRaises(ValidationError), self.env.cr.savepoint():
                self._otro("test-emb-cod", aprobar=False, coupon_code=codigo)

    def test_un_perfil_por_cliente_y_unicidad_en_base(self):
        with self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"), self.env.cr.savepoint():
            self.Embajador.create({"partner_id": self.partner.id})
        otro = self._otro("test-emb-dos")
        with self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"), self.env.cr.savepoint():
            self.env.cr.execute("UPDATE suplein_embajador SET slug = 'TEST-emb-UNO' WHERE id = %s", (otro.id,))

    def test_rangos(self):
        for vals in ({"commission_rate": 50.5}, {"commission_rate": -1}, {"discount_percent": 31}):
            with self.subTest(vals=vals), self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"), \
                    self.env.cr.savepoint():
                self.embajador.write(vals)
                self.embajador.flush_recordset()
        with self.assertRaises(ValidationError):
            self.embajador.display_name_public = "<script>"

    def test_flujo_de_estados_y_permisos(self):
        emb = self.Embajador.create({"partner_id": self.cliente.id})
        with self.assertRaises(UserError):
            emb.with_user(self.gerente).action_aprobar()       # sin usuario ni código
        emb.slug = "test-emb-flujo"
        for accion in ("action_aprobar", "action_rechazar"):
            with self.subTest(accion=accion), self.assertRaises(AccessError):
                getattr(emb.with_user(self.vendedor), accion)()
        emb.with_user(self.gerente).action_aprobar()
        self.assertEqual((emb.state, emb.approved_by), ("active", self.gerente))
        self.assertTrue(emb.approved_at)
        with self.assertRaises(UserError):
            emb.action_rechazar()
        emb.with_user(self.gerente).action_pausar()
        self.assertEqual(emb.state, "paused")
        emb.with_user(self.gerente).action_aprobar()
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            emb.slug = False
        otro = self._otro("test-emb-rech", aprobar=False)
        otro.with_user(self.gerente).action_rechazar()
        self.assertEqual(otro.state, "rejected")
        otro.with_user(self.gerente).action_reabrir()
        self.assertEqual(otro.state, "pending")

    def test_vendedor_no_ve_datos_de_pago(self):
        self.embajador.write({"payout_method": "transferencia", "payout_details": "dato de prueba"})
        emb = self.embajador.with_user(self.vendedor)
        self.assertEqual((emb.slug, emb.total_visits), ("test-emb-uno", 0))
        with self.assertRaises(AccessError):
            emb.read(["payout_details"])
        with self.assertRaises(AccessError):
            emb.write({"notes": "x"})
        with self.assertRaises(AccessError):
            self.env["suplein.embajador.liquidacion"].with_user(self.vendedor).search([])

    def test_alias_vigente_atribuye_y_reserva(self):
        self.embajador.with_user(self.gerente).slug = "test-emb-nuevo"
        alias = self.embajador.alias_ids
        self.assertEqual((alias.old_slug, alias.old_coupon_code), ("test-emb-uno", "TESTEMBUNO"))
        self.assertAlmostEqual(alias.expires_at, fields.Datetime.now() + timedelta(days=30),
                               delta=timedelta(minutes=1))
        Emb = self.Embajador
        self.assertEqual(Emb._suplein_resolver(slug="TEST-emb-uno"), (self.embajador, "link"))
        self.assertEqual(Emb._suplein_resolver(coupon_code="testembuno"), (self.embajador, "coupon"))
        for campo, valor in (("slug", "test-emb-uno"), ("coupon_code", "TESTEMBUNO")):
            with self.subTest(campo=campo), self.assertRaises(ValidationError), self.env.cr.savepoint():
                self._otro("test-emb-ladron", aprobar=False).write({campo: valor})
        # Vencido: ya no atribuye y queda libre.
        alias.expires_at = fields.Datetime.now() - timedelta(minutes=1)
        self.assertFalse(Emb._suplein_resolver(slug="test-emb-uno")[0])
        self.assertTrue(self._otro("test-emb-uno"))

    def test_resolver_codigo_manda_y_solo_activos(self):
        otro = self._otro("test-emb-dos")
        Emb = self.Embajador
        self.assertEqual(Emb._suplein_resolver(slug="test-emb-uno", coupon_code="TESTEMBDOS"), (otro, "coupon"))
        self.assertEqual(Emb._suplein_resolver(slug="test-emb-uno", coupon_code="BIENVENIDO10"),
                         (self.embajador, "link"))
        otro.action_pausar()
        self.assertEqual(Emb._suplein_resolver(slug="test-emb-uno", coupon_code="TESTEMBDOS"),
                         (self.embajador, "link"))
        self.assertEqual(Emb._suplein_resolver(slug="", coupon_code=""), (Emb, False))

    def test_visitas_unicas_por_dia_y_conversion(self):
        Visita = self.env["suplein.embajador.visita"]
        visita, nueva = Visita._suplein_registrar(self.embajador, "a" * 64, "/")
        self.assertTrue(nueva)
        misma, nueva = Visita._suplein_registrar(self.embajador, "a" * 64, "/producto/x")
        self.assertEqual((misma, nueva, visita.hits, visita.landing_path), (visita, False, 2, "/"))
        Visita._suplein_registrar(self.embajador, "b" * 64, "/")
        visita.visit_date -= timedelta(days=1)
        self.assertTrue(Visita._suplein_registrar(self.embajador, "a" * 64, "/")[1], "Otro día: visita nueva")
        order = self._pedido()
        Visita._suplein_convertir(self.embajador, "b" * 64, order)
        self.embajador.invalidate_recordset()
        self.assertEqual((self.embajador.total_visits, self.embajador.total_orders), (3, 1))
        self.assertAlmostEqual(self.embajador.conversion_rate, 33.33, places=2)


@tagged("post_install", "-at_install")
class TestComision(EmbajadoresCommon):

    def test_base_excluye_servicios_y_resta_descuentos(self):
        order = self._pedido(lineas=[(self.fisico, 2, 90000), (self.servicio, 1, 30000),
                                     (self.servicio, 1, -5555)])
        comision = self._comision(order)
        self.assertEqual((comision.commissionable_base_cop, comision.commission_rate,
                          comision.commission_amount_cop), (174445, 10, 17445))
        self.assertEqual((comision.state, comision.attribution_source), ("pending", "manual"))
        self.assertEqual((order.suplein_ambassador_commission_id, order.suplein_ambassador_commission_state),
                         (comision, "pending"))

    def test_base_sin_iva(self):
        iva = self.env["account.tax"].create({"name": "19% emb test", "amount": 19, "type_tax_use": "sale",
                                              "price_include_override": "tax_excluded"})
        order = self._pedido(confirmar=False)
        order.order_line.tax_id = iva
        self.assertEqual(order.amount_total, 214200)
        self.assertEqual(order._suplein_embajador_base(), 180000)

    def test_solo_servicios_no_da_comision(self):
        self.assertFalse(self._comision(self._pedido(lineas=[(self.servicio, 1, 30000)])))

    def test_borrador_no_crea_comision_y_vendedor_confirma(self):
        order = self._pedido(confirmar=False)
        self.assertFalse(self._comision(order))
        order.with_user(self.vendedor).action_confirm()
        comision = self._comision(order)
        self.assertEqual(comision.state, "pending")
        self.assertEqual(comision.create_uid, self.vendedor, "El historial conserva quién operó")
        for vals in ({"state": "paid"}, {"commission_rate": 50}, {"rejection_reason": "x"}):
            with self.subTest(vals=vals), self.assertRaises(UserError):
                comision.with_user(self.vendedor).write(vals)
        with self.assertRaises(UserError):
            comision.with_user(self.gerente).write({"state": "approved"})
        with self.assertRaises(AccessError):
            self.Comision.with_user(self.gerente).create({
                "ambassador_id": self.embajador.id, "sale_order_id": order.id, "attribution_source": "manual"})

    def test_tasa_congelada(self):
        order = self._pedido()
        self.embajador.commission_rate = 20
        self._entregar(order)
        self.assertEqual((self._comision(order).commission_rate, self._comision(order).commission_amount_cop),
                         (10, 18000))

    def test_una_comision_por_pedido(self):
        order = self._pedido()
        with self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"), self.env.cr.savepoint():
            self.Comision.create({"ambassador_id": self.embajador.id, "sale_order_id": order.id,
                                  "attribution_source": "manual"})

    def test_auto_referido(self):
        Partner = self.env["res.partner"]
        self.embajador.whatsapp_phone = "+57 399 111 0099"
        compradores = {
            "mismo contacto": self.partner,
            "contacto hijo": Partner.create({"name": "Hijo", "parent_id": self.partner.id}),
            "correo": Partner.create({"name": "X", "email": " EMBAJADORA.test@example.com"}),
            "teléfono": Partner.create({"name": "X", "mobile": "399-111-0001"}),
            "whatsapp": Partner.create({"name": "X", "phone": "(57) 3991110099"}),
        }
        for caso, comprador in compradores.items():
            with self.subTest(caso=caso):
                order = self._pedido(partner_id=comprador.id)
                self.assertEqual(order.state, "sale")
                self.assertFalse(self._comision(order))
                self.assertTrue(order.message_ids.filtered(lambda m: "auto-referido" in (m.body or "")))
        # Sin datos de contacto en ninguno de los dos: vacío no es coincidencia.
        sin_datos = self._otro("test-emb-sindatos")
        order = self._pedido(embajador=sin_datos, partner_id=Partner.create({"name": "Sin datos"}).id)
        self.assertTrue(self._comision(order))

    def test_embajador_no_activo_no_gana_pero_conserva_lo_ganado(self):
        previa = self._pedido()
        self.embajador.action_pausar()
        order = self._pedido()
        self.assertFalse(self._comision(order))
        self.assertTrue(order.message_ids.filtered(lambda m: "no está activo" in (m.body or "")))
        self._entregar(previa)
        self.assertEqual(self._comision(previa).state, "approved")

    def test_aprobacion_solo_confirmado_y_entregado(self):
        order = self._pedido(confirmar=False)
        order._suplein_embajador_registrar()           # como un pedido web pendiente de pago
        comision = self._comision(order)
        self._entregar(order)
        self.assertEqual(comision.state, "pending", "Entregado en borrador (sin pagar): no se aprueba")
        order.order_line.write({"product_uom_qty": 3, "price_unit": 90000})
        order.action_confirm()
        self.assertEqual((comision.state, comision.commissionable_base_cop), ("approved", 270000))
        self.assertTrue(comision.approved_at)

    def test_cancelar_y_reconfirmar(self):
        order = self._pedido()
        comision = self._comision(order)
        order.with_user(self.vendedor)._action_cancel()
        self.assertEqual((comision.state, comision.rejection_reason), ("rejected", "Pedido cancelado"))
        order.action_draft()
        order.action_confirm()
        self.assertEqual(self._comision(order), comision, "Nunca una segunda comisión")
        self.assertEqual((comision.state, comision.rejection_reason), ("pending", False))
        self._entregar(order)
        order._action_cancel()
        self.assertEqual(comision.state, "rejected", "También se rechaza una aprobada")

    def test_rechazo_manual_es_definitivo(self):
        order = self._pedido()
        comision = self._comision(order).with_user(self.gerente)
        with self.assertRaises(UserError):
            comision.action_rechazar()
        comision.rejection_reason = "Devolución"
        with self.assertRaises(AccessError):
            comision.with_user(self.vendedor).action_rechazar()
        comision.action_rechazar()
        self.assertEqual((comision.state, comision.rejected_by), ("rejected", self.gerente))
        order._action_cancel()
        order.action_draft()
        order.action_confirm()
        self.assertEqual((comision.state, comision.rejection_reason), ("rejected", "Devolución"))

    def test_cambiar_embajador(self):
        otro = self._otro("test-emb-dos", commission_rate=20)
        order = self._pedido()
        comision = self._comision(order)
        order.with_user(self.vendedor).suplein_ambassador_id = otro
        self.assertEqual((comision.ambassador_id, comision.commission_amount_cop), (otro, 36000))
        order.suplein_ambassador_id = False
        self.assertEqual(comision.state, "rejected")
        order.suplein_ambassador_id = self.embajador
        self.assertEqual((comision.ambassador_id, comision.state, comision.commission_rate),
                         (self.embajador, "pending", 10))
        self._entregar(order)
        with self.assertRaises(UserError):
            order.suplein_ambassador_id = otro

    def test_solo_un_gerente_reasigna_una_venta_atribuida_por_la_tienda(self):
        otro = self._otro("test-emb-dos")
        order = self._pedido()
        self._comision(order).attribution_source = "link"
        for contexto in ({}, {"suplein_embajador_atribucion": True}):
            with self.subTest(contexto=contexto), self.assertRaises(AccessError):
                order.with_user(self.vendedor).with_context(**contexto).suplein_ambassador_id = otro
        self.assertEqual(self._comision(order).ambassador_id, self.embajador)
        order.with_user(self.gerente).suplein_ambassador_id = otro
        self.assertEqual((self._comision(order).ambassador_id, self._comision(order).attribution_source),
                         (otro, "manual"))

    def test_cron_cuadra_lo_que_faltó(self):
        entregado, cancelado = self._pedido(), self._pedido()
        self.patch(self.registry["sale.order"], "_suplein_embajador_entregado", lambda rec: rec.id == entregado.id)
        self.env.cr.execute("UPDATE sale_order SET state = 'cancel' WHERE id = %s", (cancelado.id,))
        self.env.invalidate_all()
        self.Comision._cron_cuadrar()
        self.assertEqual(self._comision(entregado).state, "approved")
        self.assertEqual(self._comision(cancelado).state, "rejected")

    def test_fallo_de_comisiones_no_bloquea_la_venta(self):
        def falla(rec, *args, **kwargs):
            raise ValueError("fallo simulado")
        falla.__name__ = "_suplein_embajador_registrar"
        self.patch(self.registry["sale.order"], "_suplein_embajador_registrar", falla)
        with self.assertLogs("odoo.addons.suplein_embajadores.models.sale_order", "ERROR"):
            order = self._pedido()
        self.assertEqual(order.state, "sale")


@tagged("post_install", "-at_install")
class TestLiquidacion(EmbajadoresCommon):

    def _aprobadas(self, n=2):
        comisiones = self.Comision
        for _i in range(n):
            order = self._pedido()
            self._entregar(order)
            comisiones |= self._comision(order)
        self.assertEqual(set(comisiones.mapped("state")), {"approved"})
        return comisiones

    def _liquidar(self, comisiones, **vals):
        return self.env["suplein.embajador.liquidacion"].with_user(self.gerente).create(dict({
            "ambassador_id": self.embajador.id, "commission_ids": [Command.set(comisiones.ids)]}, **vals))

    def test_pago_completo(self):
        self.embajador.payout_method = "transferencia"
        comisiones = self._aprobadas()
        accion = comisiones.with_user(self.gerente).action_crear_liquidacion()
        liq = self.env["suplein.embajador.liquidacion"].with_user(self.gerente).browse(accion["res_id"])
        self.assertEqual((liq.state, liq.total_cop, liq.commission_ids), ("draft", 36000, comisiones))
        with self.assertRaises(UserError):
            liq.action_confirmar_pago()                 # transferencia sin comprobante
        with self.assertRaises(UserError):
            liq.state = "paid"
        liq.reference = "TEST-TRX-1"
        liq.action_confirmar_pago()
        self.assertEqual(liq.state, "paid")
        self.assertEqual(set(comisiones.mapped("state")), {"paid"})
        self.assertEqual(comisiones.settlement_id, liq)
        self.assertTrue(all(comisiones.mapped("paid_at")))
        self.assertEqual((self.embajador.commission_approved_cop, self.embajador.commission_paid_cop), (0, 36000))
        for operacion in (liq.action_confirmar_pago, liq.unlink, lambda: liq.write({"reference": "otra"})):
            with self.assertRaises(UserError):
                operacion()
        # Cancelar un pedido ya pagado: alerta, sin tocar el historial contable.
        order = comisiones[0].sale_order_id
        order._action_cancel()
        self.assertEqual(comisiones[0].state, "paid")
        self.assertTrue(order.message_ids.filtered(lambda m: "ya se pagó" in (m.body or "")))

    def test_formularios(self):
        """Los formularios funcionan con los permisos reales de cada persona."""
        comisiones = self._aprobadas()
        self.embajador.payout_method = "productos"
        with Form(self.env["suplein.embajador.liquidacion"].with_user(self.gerente)) as form:
            form.ambassador_id = self.embajador
            self.assertEqual(form.payout_method, "productos")
            self.assertEqual(form.total_cop, 36000, "Propone todo lo que está por pagar")
        self.assertEqual(form.record.commission_ids, comisiones)
        with Form(self.Embajador.with_user(self.gerente)) as form:
            form.partner_id = self.cliente
            form.slug = "@Test-Emb-Form"
            self.assertEqual((form.slug, form.coupon_code), ("test-emb-form", "TESTEMBFORM"))
        for registro in (self.embajador, comisiones[0], comisiones[0].sale_order_id):
            Form(registro.with_user(self.vendedor))

    def test_canje_en_productos_no_exige_comprobante(self):
        liq = self._liquidar(self._aprobadas(1), payout_method="productos")
        liq.action_confirmar_pago()
        self.assertEqual(liq.state, "paid")

    def test_no_paga_comisiones_canceladas_ajenas_ni_dos_veces(self):
        comisiones = self._aprobadas()
        liq = self._liquidar(comisiones, reference="TEST-TRX-2")
        comisiones[0].sale_order_id._action_cancel()
        with self.assertRaises(UserError):
            liq.action_confirmar_pago()
        self.assertEqual(comisiones[1].state, "approved", "Todo o nada")
        liq.commission_ids = comisiones[1]
        repetida = self._liquidar(comisiones[1], reference="TEST-TRX-3")
        liq.action_confirmar_pago()
        with self.assertRaises(UserError):
            repetida.action_confirmar_pago()
        with self.assertRaises(ValidationError):
            self.env["suplein.embajador.liquidacion"].create({
                "ambassador_id": self._otro("test-emb-dos").id, "commission_ids": [Command.set(comisiones.ids)]})
        pendiente = self._comision(self._pedido())
        with self.assertRaises(UserError):
            pendiente.with_user(self.gerente).action_crear_liquidacion()
