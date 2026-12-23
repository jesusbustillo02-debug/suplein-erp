# -*- coding: utf-8 -*-
"""Constancia mensual y canje. Las compras web se prueban en `suplein_medusa_bridge`."""
from datetime import datetime
from unittest.mock import patch

from psycopg2 import IntegrityError

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import Form, tagged
from odoo.tools import mute_logger

from ..models import suplein_embajador_periodo as periodo
from .test_embajadores import EmbajadoresCommon

PARAMETROS = {
    "suplein_amb_redemption_threshold": 80.0,
    "suplein_amb_stories_target": 6, "suplein_amb_stories_weight": 30.0,
    "suplein_amb_collabs_target": 4, "suplein_amb_collabs_weight": 20.0,
    "suplein_amb_visits_target": 150, "suplein_amb_visits_weight": 20.0,
    "suplein_amb_ondemand_target": 1, "suplein_amb_ondemand_weight": 10.0,
    "suplein_amb_order_points": 20.0, "suplein_amb_orders_base_weight": 20.0,
}


@tagged("post_install", "-at_install")
class TestConstancia(EmbajadoresCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.company.write(PARAMETROS)
        cls.Mes = cls.env["suplein.embajador.mes"]

    def _mes(self, **vals):
        return self.Mes.create(dict({"ambassador_id": self.embajador.id, "period_key": "2026-12"}, **vals))

    def _visitas(self, cuantas, cuando=datetime(2026, 12, 10, 15)):
        self.env["suplein.embajador.visita"].create([{
            "ambassador_id": self.embajador.id, "visitor_hash": "%s-%s" % (cuando, n), "visited_at": cuando,
            "visit_date": cuando.date()} for n in range(cuantas)])
        self.env.invalidate_all()

    def test_valores_por_defecto(self):
        nueva = self.env["res.company"].new({})
        self.assertEqual({c: nueva._fields[c].default(nueva) for c in PARAMETROS}, PARAMETROS)
        self.assertEqual(self._otro("test-emb-pago", aprobar=False).payout_method, "productos")

    def test_parametros_invalidos_y_solo_administradores(self):
        for vals in ({"suplein_amb_redemption_threshold": 101}, {"suplein_amb_stories_target": -1},
                     {"suplein_amb_order_points": -0.5}):
            with self.subTest(vals=vals), self.assertRaises(ValidationError), self.env.cr.savepoint():
                self.env.company.write(vals)
        with self.assertRaises(AccessError):
            self.env.company.with_user(self.gerente).write({"suplein_amb_stories_target": 1})

    def test_rango_del_mes_en_hora_de_colombia(self):
        self.assertEqual(periodo.rango_utc("2026-12"), (datetime(2026, 12, 1, 5), datetime(2027, 1, 1, 5)))
        self.assertEqual(periodo.nombre_periodo("2026-12"), "Diciembre 2026")
        for fecha in (datetime(2026, 12, 1, 4, 59, 59), datetime(2026, 12, 1, 5), datetime(2027, 1, 1, 4, 59, 59),
                      datetime(2027, 1, 1, 5)):
            self._visitas(1, fecha)
        self.assertEqual([self._mes(period_key=p).visits_count for p in ("2026-11", "2026-12", "2027-01")],
                         [1, 2, 1])

        class Reloj(datetime):
            @classmethod
            def now(cls, tz=None):
                return periodo.pytz.utc.localize(datetime(2027, 1, 1, 3)).astimezone(tz)
        with patch.object(periodo, "datetime", Reloj):
            self.assertEqual(periodo.periodo_colombia(), "2026-12", "En Colombia aún es 31 de diciembre")

    def test_formula(self):
        self._visitas(75)
        mes = self._mes(stories_count=6, collabs_count=3)
        self.assertEqual((mes.visits_count, mes.score_percent, mes.eligible_for_redemption), (75, 61.1, False))
        mes.write({"stories_count": 60, "collabs_count": 40})
        self.assertEqual(mes.score_percent, 66.7, "Pasar la meta no da puntos extra")
        # On-Demand entra al cálculo solo si se solicitó.
        mes.ondemand_count = 1
        self.assertEqual(mes.score_percent, 66.7)
        mes.ondemand_requested = True
        self.assertEqual(mes.score_percent, 70.0)
        mes.ondemand_count = 0
        self.assertEqual(mes.score_percent, 60.0)

    def test_metas_o_pesos_en_cero(self):
        mes = self._mes(stories_count=6)
        self.env.company.suplein_amb_stories_target = 0
        self.env.invalidate_all()
        self.assertEqual(mes.score_percent, 0.0)
        self.env.company.write({c: 0 for c in PARAMETROS if c.endswith("_weight")})
        self.env.invalidate_all()
        self.assertEqual(mes.score_percent, 0.0)

    def test_umbral_exacto_y_embajador_activo(self):
        self._visitas(75)
        mes = self._mes(stories_count=6, collabs_count=3)
        self.env.company.suplein_amb_redemption_threshold = 61.1
        self.env.invalidate_all()
        self.assertTrue(mes.eligible_for_redemption)
        self.embajador.action_pausar()
        self.assertFalse(mes.eligible_for_redemption)

    def test_un_registro_por_mes_y_formato(self):
        self._mes()
        for vals in ({}, {"period_key": "2026-13"}, {"period_key": "2026-1"},
                     {"period_key": "2026-11", "stories_count": -1}):
            with self.subTest(vals=vals), self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"), \
                    self.env.cr.savepoint():
                self._mes(**vals)

    def test_botones_rapidos_crean_mes_e_historial(self):
        emb = self.embajador.with_user(self.gerente)
        self.assertEqual((emb.current_score_percent, emb.current_period_label),
                         (0.0, periodo.nombre_periodo(periodo.periodo_colombia())))
        self.assertFalse(emb.month_ids, "Consultar no crea el mes")
        emb.action_sumar_historia()
        emb.action_sumar_historia()
        emb.action_sumar_collab()
        with self.assertRaises(UserError):
            emb.action_sumar_ondemand()
        emb.action_solicitar_ondemand()
        emb.action_sumar_ondemand()
        mes = emb.month_ids
        self.assertEqual((mes.period_key, mes.stories_count, mes.collabs_count, mes.ondemand_requested,
                          mes.ondemand_count), (periodo.periodo_colombia(), 2, 1, True, 1))
        self.assertEqual(emb.current_score_percent, mes.score_percent)
        self.assertEqual(mes.score_percent, 25.0)
        self.assertEqual(emb.activity_log_ids.sorted("id").mapped("activity_type"),
                         ["story", "story", "collab", "ondemand", "ondemand"])
        self.assertEqual((emb.activity_log_ids.month_id, emb.activity_log_ids.logged_by), (mes, self.gerente))
        emb.action_solicitar_ondemand()
        self.assertEqual((mes.ondemand_requested, mes.ondemand_count), (False, 1))
        emb.action_pausar()
        with self.assertRaises(UserError):
            emb.action_sumar_historia()

    def test_canje(self):
        emb = self.embajador.with_user(self.gerente)
        with self.assertRaises(UserError):
            emb.action_marcar_canje()
        mes = emb._suplein_mes_editable()
        self.env.company.suplein_amb_redemption_threshold = 50
        mes.write({"stories_count": 6, "collabs_count": 4})
        self.env.invalidate_all()
        self.assertTrue(emb.current_eligible)
        accion = emb.action_marcar_canje()
        wizard = self.env[accion["res_model"]].with_user(self.gerente).with_context(**accion["context"])
        with self.assertRaises(UserError), self.env.cr.savepoint():
            wizard.create({"product_note": "  "}).action_confirmar()
        with Form(wizard) as form:
            form.product_note = " Creatina   300 g "
        form.record.action_confirmar()
        self.assertEqual((mes.redemption_state, mes.redeemed_by, mes.redeemed_product_note),
                         ("redeemed", self.gerente, "Creatina 300 g"))
        self.assertTrue(mes.redeemed_at)
        self.assertTrue(mes.message_ids.filtered(lambda m: "55.6 %" in (m.body or "")))
        self.assertEqual((emb.current_redeemed, emb.current_eligible), (True, False))
        with self.assertRaises(UserError):
            form.record.action_confirmar()

    def test_canje_no_se_edita_a_mano(self):
        mes = self.Mes.with_user(self.gerente).create({
            "ambassador_id": self.embajador.id, "period_key": "2026-12", "redemption_state": "redeemed",
            "redeemed_product_note": "x"})
        self.assertEqual((mes.redemption_state, mes.redeemed_product_note), ("none", False))
        for vals in ({"redemption_state": "redeemed"}, {"redeemed_product_note": "x"}, {"period_key": "2026-11"}):
            with self.subTest(vals=vals), self.assertRaises(UserError):
                mes.write(vals)

    def test_permisos(self):
        mes = self._mes(stories_count=6)
        actividad = mes._suplein_registrar_actividad("story", "x", {"stories_count": 1})
        vendedor = self.embajador.with_user(self.vendedor)
        self.assertEqual(mes.with_user(self.vendedor).score_percent, mes.score_percent)
        for metodo in ("action_sumar_historia", "action_sumar_collab", "action_solicitar_ondemand",
                       "action_sumar_ondemand", "action_marcar_canje"):
            with self.subTest(metodo=metodo), self.assertRaises(AccessError):
                getattr(vendedor, metodo)()
        with self.assertRaises(AccessError):
            mes.with_user(self.vendedor).write({"stories_count": 6})
        with self.assertRaises(AccessError):
            mes.with_user(self.gerente).unlink()
        for operacion in (lambda a: a.write({"note": "y"}), lambda a: a.unlink()):
            with self.assertRaises(AccessError):
                operacion(actividad.with_user(self.gerente))
        falsa = self.env["suplein.embajador.actividad"].with_user(self.gerente).create({
            "month_id": mes.id, "activity_type": "story", "logged_by": self.vendedor.id,
            "logged_at": "2020-01-01 00:00:00"})
        self.assertEqual(falsa.logged_by, self.gerente)
        self.assertGreater(falsa.logged_at.year, 2020)

    def test_vistas(self):
        self.embajador.action_sumar_historia()
        for usuario in (self.gerente, self.vendedor):
            Form(self.embajador.with_user(usuario))
            Form(self.embajador.month_ids.with_user(usuario))
        with Form(self.Mes.with_user(self.gerente)) as form:
            form.ambassador_id = self.embajador
            form.period_key = "2026-1"      # a medio escribir: no debe fallar
            form.period_key = "2026-01"
            form.stories_count = 3
        self.assertEqual(form.record.score_percent, 16.7)
