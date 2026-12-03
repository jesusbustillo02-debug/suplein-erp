# -*- coding: utf-8 -*-
"""Fase 3: ciclo de vida de Suplein Premium y encolado de estado de cliente hacia Medusa."""
import json
from datetime import timedelta
from unittest.mock import patch

import psycopg2
from dateutil.relativedelta import relativedelta

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger

from odoo.addons.suplein_medusa_bridge.models.res_partner import hoy_colombia

SNAPSHOT_MOD = "odoo.addons.suplein_medusa_bridge.models.suplein_medusa_customer_snapshot"


class PremiumCommon(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.company.write({
            "suplein_puntos_cop_por_bloque": 10000, "suplein_puntos_por_bloque": 500,
            "suplein_puntos_mult_premium": 1.5, "suplein_puntos_auto": True,
        })
        cls.bridge_user = cls.env.ref("suplein_medusa_bridge.user_medusa_bridge")
        Product = cls.env["product.product"].with_context(active_test=False)
        cls.premium = Product.search([("default_code", "=", "SUPLEIN-PREMIUM-ANUAL")], limit=1) or \
            Product.create({"name": "Suplein Premium anual", "type": "service",
                            "default_code": "SUPLEIN-PREMIUM-ANUAL", "list_price": 30000})
        cls.proteina = cls.env["product.product"].create({
            "name": "Proteína premium test", "default_code": "TEST-BR-PREM-PROT", "type": "consu",
            "is_storable": True, "list_price": 100000})
        cls.vendedor = new_test_user(cls.env, login="bridge_prem_sales",
                                     groups="base.group_user,sales_team.group_sale_salesman")
        cls.hoy = hoy_colombia()
        cls.Outbox = cls.env["suplein.medusa.outbox"]
        cls.Activacion = cls.env["suplein.premium.activacion"]

    def _cliente(self, medusa_id=None, **vals):
        return self.env["res.partner"].create(dict({"name": "Cliente premium %s" % (medusa_id or "local"),
                                                    "medusa_customer_id": medusa_id}, **vals))

    def _orden(self, partner, lineas, user=None):
        Order = self.env["sale.order"].with_user(user) if user else self.env["sale.order"]
        order = Order.create({
            "partner_id": partner.id,
            "order_line": [(0, 0, {"product_id": p.id, "product_uom_qty": qty, "price_unit": p.list_price,
                                   "tax_id": [(5, 0, 0)]}) for p, qty in lineas],
        })
        order.action_confirm()
        return order

    def _eventos(self, medusa_id):
        return self.Outbox.search([("event_type", "=", "customer.state.updated"),
                                   ("dedupe_key", "=like", "customer:%s:r%%" % medusa_id)], order="id asc")

    def _ultimo(self, medusa_id):
        return json.loads(self._eventos(medusa_id)[-1].payload_json)


@tagged("post_install", "-at_install")
class TestPremiumCicloDeVida(PremiumCommon):

    def test_activacion_al_confirmar_y_extension_desde_el_vencimiento(self):
        cliente = self._cliente("cus_TEST_PREM_1")
        orden = self._orden(cliente, [(self.premium, 1), (self.proteina, 1)], user=self.vendedor)
        self.assertEqual(orden.state, "sale")
        hasta = self.hoy + relativedelta(years=1)
        self.assertEqual((cliente.suplein_premium_desde, cliente.suplein_premium_hasta), (self.hoy, hasta))
        self.assertTrue(cliente.suplein_es_premium)
        act = self.Activacion.search([("sale_order_id", "=", orden.id)])
        self.assertEqual((act.tipo, act.anios, act.hasta_anterior, act.hasta_nuevo), ("activacion", 1, False, hasta))
        self.assertEqual(act.create_uid, self.bridge_user)
        # Compatibilidad con suplein_puntos: la membresía (servicio) no da puntos y la proteína ya
        # gana con 1,5x porque Premium se activa antes de registrar la compra.
        compra = self.env["suplein.puntos.movimiento"].search([("sale_order_id", "=", orden.id)])
        self.assertEqual((compra.multiplicador, compra.puntos), (1.5, 7500))

        # Segunda compra estando vigente: +1 año desde el vencimiento actual (desde se conserva).
        orden2 = self._orden(cliente, [(self.premium, 1)])
        self.assertEqual(cliente.suplein_premium_desde, self.hoy)
        self.assertEqual(cliente.suplein_premium_hasta, hasta + relativedelta(years=1))
        self.assertEqual(self.Activacion.search([("sale_order_id", "=", orden2.id)]).tipo, "extension")

        # Dos unidades = dos años.
        self._orden(cliente, [(self.premium, 2)])
        self.assertEqual(cliente.suplein_premium_hasta, hasta + relativedelta(years=3))

    def test_reconfirmar_la_misma_orden_no_extiende_dos_veces(self):
        cliente = self._cliente("cus_TEST_PREM_2")
        orden = self._orden(cliente, [(self.premium, 1)])
        hasta = cliente.suplein_premium_hasta
        orden._action_cancel()
        orden.action_draft()
        orden.action_confirm()
        self.assertEqual(cliente.suplein_premium_hasta, hasta)
        self.assertEqual(self.Activacion.search_count([("sale_order_id", "=", orden.id)]), 1)
        with mute_logger("odoo.sql_db"), self.assertRaises(psycopg2.IntegrityError), self.env.cr.savepoint():
            self.Activacion.create({"partner_id": cliente.id, "sale_order_id": orden.id, "tipo": "activacion",
                                    "desde_nuevo": self.hoy, "hasta_nuevo": self.hoy})
            self.env.flush_all()

    def test_membresia_vencida_se_reactiva_desde_hoy(self):
        cliente = self._cliente(None, suplein_premium_desde=self.hoy - timedelta(days=400),
                                suplein_premium_hasta=self.hoy - timedelta(days=35))
        self.assertFalse(cliente.suplein_es_premium)
        orden = self._orden(cliente, [(self.premium, 1)])
        self.assertEqual((cliente.suplein_premium_desde, cliente.suplein_premium_hasta),
                         (self.hoy, self.hoy + relativedelta(years=1)))
        self.assertTrue(cliente.suplein_es_premium)
        self.assertEqual(self.Activacion.search([("sale_order_id", "=", orden.id)]).tipo, "activacion")

    def test_la_compra_se_aplica_a_la_entidad_comercial(self):
        empresa = self._cliente(None, is_company=True, name="Gimnasio test")
        contacto = self._cliente(None, parent_id=empresa.id, name="Contacto gimnasio test")
        self._orden(contacto, [(self.premium, 1)])
        self.assertTrue(empresa.suplein_es_premium)
        self.assertEqual(contacto.suplein_premium_hasta, empresa.suplein_premium_hasta)
        self.assertTrue(contacto.suplein_es_premium)

    def test_cron_diario_vence_y_activa_por_fecha(self):
        vence_hoy = self._cliente("cus_TEST_PREM_EXP", suplein_premium_desde=self.hoy - timedelta(days=365),
                                  suplein_premium_hasta=self.hoy)
        futuro = self._cliente("cus_TEST_PREM_FUT", suplein_premium_desde=self.hoy + timedelta(days=1),
                               suplein_premium_hasta=self.hoy + timedelta(days=366))
        manual = self._cliente("cus_TEST_PREM_MAN", suplein_es_premium=True)
        self.assertEqual((vence_hoy.suplein_es_premium, futuro.suplein_es_premium), (True, False),
                         "La vigencia es inclusiva y se aplica al escribir las fechas")
        n_exp = len(self._eventos("cus_TEST_PREM_EXP"))

        Snapshot = self.env["suplein.medusa.customer.snapshot"]
        Snapshot._cron_premium_y_clientes()
        self.assertTrue(vence_hoy.suplein_es_premium, "Hoy aún vigente")
        self.assertEqual(len(self._eventos("cus_TEST_PREM_EXP")), n_exp, "Sin cambios no encola")

        manana = self.hoy + timedelta(days=1)
        with patch(SNAPSHOT_MOD + ".hoy_colombia", return_value=manana):
            stats = Snapshot._cron_premium_y_clientes()
        self.assertEqual(stats["premium_actualizados"], 2)
        self.assertFalse(vence_hoy.suplein_es_premium)
        self.assertTrue(futuro.suplein_es_premium)
        self.assertTrue(manual.suplein_es_premium, "Sin fechas se respeta el valor manual")
        self.assertEqual(self._ultimo("cus_TEST_PREM_EXP")["is_premium"], False)
        self.assertEqual(self._ultimo("cus_TEST_PREM_EXP")["premium_until"], None)
        self.assertEqual(self._ultimo("cus_TEST_PREM_FUT")["is_premium"], True)
        self.assertEqual(self._eventos("cus_TEST_PREM_EXP")[-1].create_uid, self.bridge_user)
        cron = self.env.ref("suplein_medusa_bridge.ir_cron_suplein_premium_clientes")
        self.assertTrue(cron.active)
        self.assertEqual((cron.interval_number, cron.interval_type), (1, "days"))

    def test_fechas_invertidas_rechazadas(self):
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self._cliente(None, suplein_premium_desde=self.hoy, suplein_premium_hasta=self.hoy - timedelta(days=1))


@tagged("post_install", "-at_install")
class TestOutboxCliente(PremiumCommon):

    def test_solo_contactos_enlazados_encolan(self):
        local = self._cliente(None)
        antes = self.Outbox.search_count([("event_type", "=", "customer.state.updated")])
        self._orden(local, [(self.premium, 1), (self.proteina, 1)])
        self.env["suplein.puntos.movimiento"].create({"partner_id": local.id, "tipo": "ajuste",
                                                      "puntos": 100, "motivo": "Prueba"})
        self.assertTrue(local.suplein_es_premium)
        self.assertEqual(self.Outbox.search_count([("event_type", "=", "customer.state.updated")]), antes)

    def test_cambio_de_premium_o_puntos_encola_payload_minimo(self):
        cliente = self._cliente("cus_TEST_OUT_1", email="out.test@example.com", phone="3990000909")
        self.assertEqual(len(self._eventos("cus_TEST_OUT_1")), 1, "Estado inicial al enlazar")

        orden = self._orden(cliente, [(self.premium, 1), (self.proteina, 1)], user=self.vendedor)
        ev = self._eventos("cus_TEST_OUT_1")
        payload = json.loads(ev[-1].payload_json)
        hasta = (self.hoy + relativedelta(years=1)).isoformat()
        self.assertEqual(payload, {"medusa_customer_id": "cus_TEST_OUT_1", "is_premium": True,
                                   "premium_until": hasta, "points_balance": 7500,
                                   "revision": payload["revision"]})
        self.assertEqual(ev[-1].dedupe_key, "customer:cus_TEST_OUT_1:r%s:p1:u%s:b7500"
                         % (payload["revision"], hasta.replace("-", "")))
        self.assertEqual(ev[-1].create_uid, self.bridge_user, "Lo encola el usuario técnico, no el vendedor")
        for dato in ("out.test", "3990000909", "Cliente premium"):
            self.assertNotIn(dato, ev[-1].payload_json)
        # Las revisiones previas pendientes quedan reemplazadas.
        self.assertTrue(all(e.state == "descartado" for e in ev[:-1]))
        self.assertEqual(ev[-1].state, "pendiente")

        # Sin cambios reales: no encola.
        n = len(ev)
        self.env["suplein.medusa.customer.snapshot"]._entorno_puente()._sincronizar_clientes([cliente.id])
        self.assertEqual(len(self._eventos("cus_TEST_OUT_1")), n)

        # Movimiento de puntos (canje manual): encola el nuevo saldo.
        self.env["suplein.puntos.movimiento"].create({"partner_id": cliente.id, "tipo": "redencion",
                                                      "puntos": 500})
        self.assertEqual(self._ultimo("cus_TEST_OUT_1")["points_balance"], 7000)

        # Cancelar la orden anula los puntos ganados: también se publica.
        orden._action_cancel()
        self.assertEqual(self._ultimo("cus_TEST_OUT_1")["points_balance"], -500)

    def test_fallo_del_puente_no_bloquea_la_venta(self):
        cliente = self._cliente("cus_TEST_OUT_ERR")
        with patch(SNAPSHOT_MOD + ".SupleinMedusaCustomerSnapshot._sincronizar_clientes",
                   side_effect=RuntimeError("fallo simulado")), mute_logger(SNAPSHOT_MOD):
            orden = self._orden(cliente, [(self.premium, 1), (self.proteina, 1)])
        self.assertEqual(orden.state, "sale")
        self.assertTrue(cliente.suplein_es_premium)
        stats = self.env["suplein.medusa.customer.snapshot"]._cron_premium_y_clientes()
        self.assertGreaterEqual(stats["encolados"], 1)
        self.assertTrue(self._ultimo("cus_TEST_OUT_ERR")["is_premium"])


@tagged("post_install", "-at_install")
class TestEnlaceMedusaPartner(PremiumCommon):

    def test_indice_unico_parcial_medusa_customer_id(self):
        self.env.cr.execute("SELECT indexdef FROM pg_indexes WHERE indexname = %s",
                            ("suplein_res_partner_medusa_customer_id_uniq",))
        definicion = self.env.cr.fetchone()[0]
        self.assertIn("UNIQUE", definicion)
        self.assertIn("medusa_customer_id IS NOT NULL", definicion)
        self._cliente("cus_TEST_UNIQ")
        with mute_logger("odoo.sql_db"), self.assertRaises(psycopg2.IntegrityError), self.env.cr.savepoint():
            self._cliente("cus_TEST_UNIQ")
            self.env.flush_all()
        self._cliente(None)
        self._cliente("")
        self._cliente("")
        self.env.flush_all()
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self._cliente("cus con espacio")

    def test_solo_puente_o_admin_enlazan(self):
        gestor = new_test_user(self.env, login="bridge_prem_partner_mgr",
                               groups="base.group_user,base.group_partner_manager,sales_team.group_sale_salesman")
        admin = new_test_user(self.env, login="bridge_prem_admin",
                              groups="base.group_user,base.group_partner_manager,base.group_system")
        cliente = self._cliente(None)
        with self.assertRaises(AccessError):
            cliente.with_user(gestor).write({"medusa_customer_id": "cus_TEST_HIJACK"})
        with self.assertRaises(AccessError):
            self.env["res.partner"].with_user(gestor).create({"name": "x", "medusa_customer_id": "cus_TEST_H2"})
        cliente.with_user(gestor).write({"name": "Editar otros campos sí se puede"})
        cliente.with_user(admin).write({"medusa_customer_id": "cus_TEST_ADMIN"})
        self.assertEqual(cliente.medusa_customer_id, "cus_TEST_ADMIN")
        self.assertFalse(cliente.copy().medusa_customer_id, "El enlace no se copia")
