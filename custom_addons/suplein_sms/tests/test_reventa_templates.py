# -*- coding: utf-8 -*-
"""Textos editables de los avisos de reventa. La llamada a LabsMobile siempre está mockeada."""
import os
from datetime import timedelta
from unittest.mock import MagicMock, patch

from lxml import etree
from psycopg2 import IntegrityError

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools import file_open, mute_logger

from odoo.addons.suplein_reventa.models.suplein_reventa_seguimiento import SMS_PLANTILLAS

from ..models import sms_text
from ..models.reventa_defaults import REVENTA_DEFAULTS

POST = "odoo.addons.suplein_reventa.models.labsmobile_service.requests.post"
HITOS = ("15d", "7d", "0d")
DIAS = {"15d": 12, "7d": 5, "0d": 0}


@tagged("post_install", "-at_install")
class TestReventaTemplates(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Seg = cls.env["suplein.reventa.seguimiento"]
        cls.Template = cls.env["suplein.sms.template"]
        cls.today = fields.Date.context_today(cls.Seg)
        cls.partner = cls.env["res.partner"].create({"name": "Ána María Prueba", "mobile": "300 123 4567"})
        cls.product = cls.env["product.product"].create({
            "name": "Creatina Ñandú Test", "default_code": "TEST-CRE-TPL-60S",
            "type": "consu", "is_storable": True, "suplein_servings_per_unit": 60,
        })
        cls.gerente = new_test_user(cls.env, login="tpl_gerente", groups="sales_team.group_sale_manager")
        cls.vendedor = new_test_user(cls.env, login="tpl_vendedor", groups="sales_team.group_sale_salesman")
        cls.portal = new_test_user(cls.env, login="tpl_portal", groups="base.group_portal")
        cls.tpl = {h: cls.env.ref("suplein_sms.sms_template_reventa_%s" % h) for h in HITOS}
        # El usuario puede haber editado los textos en esta base: se parte del texto de fábrica
        # (solo dentro de la transacción del test; se revierte).
        for hito, plantilla in cls.tpl.items():
            plantilla.write({"body": REVENTA_DEFAULTS[hito], "active": True})
        # Estas pruebas cubren el respaldo por plantilla: sin regla de «Mensajes automáticos».
        parche = patch.object(type(cls.env["suplein.sms.auto.rule"]), "_get_rule",
                              lambda self, code: self.browse())
        parche.start()
        cls.addClassCleanup(parche.stop)

    def _seg(self, dias_restantes, partner=None):
        seg = self.Seg.create({"partner_id": (partner or self.partner).id, "product_id": self.product.id,
                               "fecha_compra": self.today - timedelta(days=60 - dias_restantes)})
        self.Seg.search([("partner_id", "=", seg.partner_id.id)]).write({"seguimiento_anterior_id": False})
        return seg

    def _original(self, seg, hito):
        """Texto que arma `suplein_reventa` por sí solo (plantilla archivada)."""
        plantilla = self.tpl[hito]
        activa = plantilla.active
        plantilla.active = False
        try:
            return seg._sms_mensaje(hito)
        finally:
            plantilla.active = activa

    # -- carga inicial -------------------------------------------------
    def test_plantillas_iniciales(self):
        with file_open("suplein_sms/data/suplein_sms_reventa_data.xml", "rb") as archivo:
            semilla = {r.findtext("field[@name='reventa_stage']"): r.findtext("field[@name='body']")
                       for r in etree.fromstring(archivo.read()).iter("record")}
        self.assertEqual(set(self.tpl), set(HITOS))
        for hito, tpl in self.tpl.items():
            with self.subTest(hito=hito):
                self.assertTrue(tpl.active)
                self.assertEqual((tpl.reventa_stage, tpl.code), (hito, "reventa_" + hito))
                self.assertEqual(semilla[hito], REVENTA_DEFAULTS[hito])
                # Son los textos de suplein_reventa, con el nombre sin el espacio inicial.
                self.assertEqual(semilla[hito], SMS_PLANTILLAS[hito].replace("Hola{nombre}!", "Hola {primer_nombre}!"))

    def test_noupdate(self):
        for hito in HITOS:
            data = self.env["ir.model.data"].search([("module", "=", "suplein_sms"),
                                                     ("name", "=", "sms_template_reventa_" + hito)])
            self.assertTrue(data.noupdate, hito)

    # -- render real usado por reventa ---------------------------------
    def test_mismo_texto_que_el_original(self):
        sin_nombre = self.env["res.partner"].create({"name": "\U0001F600", "mobile": "300 123 4568"})
        largo = self.env["product.product"].create({
            "name": "Proteina Hipercalorica Extra Grande " * 6, "default_code": "TEST-LARGO-TPL-60S",
            "type": "consu", "is_storable": True, "suplein_servings_per_unit": 60})
        for hito, dias in DIAS.items():
            for partner in (self.partner, sin_nombre):
                with self.subTest(hito=hito, partner=partner.id):
                    seg = self._seg(dias, partner)
                    self.assertEqual(seg._sms_mensaje(hito), self._original(seg, hito))
                    seg.unlink()
            with self.subTest(hito=hito, largo=True):
                seg = self._seg(dias)
                seg.product_id = largo
                msg = seg._sms_mensaje(hito)
                self.assertEqual(msg, self._original(seg, hito))
                self.assertLessEqual(len(msg), 155)
                seg.unlink()

    def test_edicion_se_usa_y_vendedor_la_lee(self):
        self.tpl["7d"].with_user(self.gerente).write(
            {"body": "Ey {primer_nombre}, quedan {dias} de {producto} ({servicios} serv). {puntos} pts {premium}"})
        seg = self._seg(5)
        esperado = "Ey Ana, quedan 5 dias de Creatina Nandu Test (60 serv). 0 pts"
        self.assertEqual(seg._sms_mensaje("7d"), esperado)
        self.assertEqual(seg.with_user(self.vendedor)._sms_mensaje("7d"), esperado)
        self.assertEqual(seg._sms_mensaje("15d"), self._original(seg, "15d"))   # las demás no cambian

    def test_fallback_al_texto_por_defecto(self):
        seg = self._seg(5)
        original = self._original(seg, "7d")
        self.assertTrue(original.startswith("Hola Ana! Te quedan 5 dias de Creatina Nandu Test"))
        self.tpl["7d"].write({"body": "Texto editado {primer_nombre}"})
        self.assertEqual(seg._sms_mensaje("7d"), "Texto editado Ana")
        self.tpl["7d"].active = False                      # archivada
        self.assertEqual(seg._sms_mensaje("7d"), original)
        self.tpl["7d"].active = True
        # Sin plantilla (hito sin registro) y con variables inválidas (editada fuera de la interfaz).
        self.env.cr.execute("UPDATE suplein_sms_template SET reventa_stage = NULL WHERE id = %s",
                            (self.tpl["7d"].id,))
        self.tpl["7d"].invalidate_recordset()
        self.assertEqual(seg._sms_mensaje("7d"), original)
        self.env.cr.execute("UPDATE suplein_sms_template SET reventa_stage = '7d', body = %s WHERE id = %s",
                            ("Hola {Producto}", self.tpl["7d"].id))
        self.tpl["7d"].invalidate_recordset()
        with self.assertLogs("odoo.addons.suplein_sms", "WARNING"):
            self.assertEqual(seg._sms_mensaje("7d"), original)

    def test_el_cron_no_se_detiene_sin_plantillas(self):
        env_limpio = {k: v for k, v in os.environ.items() if not k.startswith("LABSMOBILE_")}
        icp = self.env["ir.config_parameter"]
        icp.set_param("suplein_reventa.labsmobile_username", "usuario@test")
        icp.set_param("suplein_reventa.labsmobile_api_token", "token-test")
        icp.set_param("suplein_reventa.labsmobile_dry_run", "0")
        icp.set_param("suplein_reventa.labsmobile_daily_limit", "300")
        self.env["suplein.labsmobile.cupo"].sudo().search([]).unlink()
        resp = MagicMock(status_code=200, content=b"x")
        resp.json.return_value = {"code": "0"}
        self.Seg.search([("estado", "not in", ("recompra_realizada", "descartado"))]).write(
            {"estado": "descartado"})      # solo aísla el cron de datos reales (se revierte al final)
        self.tpl["15d"].active = False
        self._seg(12)
        with patch.dict(os.environ, env_limpio, clear=True), patch(POST, return_value=resp) as post:
            stats = self.Seg._cron_enviar_avisos_sms()
        self.assertEqual(stats, {"enviados_15d": 1})
        self.assertTrue(post.call_args.kwargs["json"]["message"].startswith("Hola Ana! Tu Creatina Nandu Test"))

    # -- variables y vista previa -------------------------------------
    def test_validacion_de_variables(self):
        tpl = self.tpl["7d"].with_user(self.gerente)
        for malo in ("Hola {Producto}", "Hola {apellido}", "{nombre"):
            if malo == "{nombre":
                tpl.body = malo      # una llave sin cerrar es texto literal, no una variable
                continue
            with self.subTest(body=malo), self.assertRaises(ValidationError):
                tpl.body = malo
        tpl.body = "{nombre}{primer_nombre}{puntos}{premium}{producto}{dias}{servicios}"
        genericas = self.Template.with_user(self.gerente)
        with self.assertRaises(ValidationError):
            genericas.create({"name": "G", "code": "G-TPL", "body": "Tu {producto}"})
        genericas.create({"name": "G", "code": "G-TPL", "body": "Tu {puntos}"})

    def test_vista_previa(self):
        tpl = self.tpl["15d"]
        self.assertEqual(tpl.preview, "Hola Maria! Tu Whey Protein 2 lb (30 servicios) se acaba en 7 dias. "
                                      "Pide tu recompra a SUPLEIN y no pares tu progreso.")
        self.assertEqual(tpl.preview_length, len(tpl.preview))
        self.assertFalse(tpl.preview_too_long)
        tpl.body = "Qué tal {nombre} ñandú ¡ya! " + "x " * 100
        self.assertTrue(tpl.preview_too_long)
        self.assertGreater(tpl.preview_length, 155)
        self.assertLessEqual(len(tpl.preview), 155)
        self.assertTrue(tpl.preview.startswith("Que tal Maria Perez nandu ya!"))

    # -- restaurar, borrar y permisos ---------------------------------
    def test_restaurar_texto(self):
        tpl = self.tpl["0d"]
        tpl.write({"body": "Otro texto"})
        tpl.with_user(self.gerente).action_restore_default()
        self.assertEqual(tpl.body, REVENTA_DEFAULTS["0d"])
        tpl.write({"body": "Otro texto"})
        for usuario in (self.vendedor, self.portal):
            with self.assertRaises(AccessError):
                tpl.with_user(usuario).action_restore_default()
        self.assertEqual(tpl.body, "Otro texto")
        generica = self.Template.create({"name": "G", "code": "G-TPL2", "body": "x"})
        with self.assertRaises(UserError):
            generica.with_user(self.gerente).action_restore_default()

    def test_no_se_borran_ni_se_cambian_los_datos_de_sistema(self):
        gerente = self.tpl["7d"].with_user(self.gerente)
        with self.assertRaises(UserError):
            gerente.unlink()
        with self.assertRaises(AccessError):
            gerente.write({"reventa_stage": "15d"})
        with self.assertRaises(AccessError):
            gerente.write({"code": "otro"})
        with self.assertRaises(AccessError):
            self.Template.with_user(self.gerente).create(
                {"name": "X", "code": "X-TPL", "body": "x", "reventa_stage": "7d"})
        gerente.write({"name": "Aviso 7 días (editado)", "active": False})   # sí puede editarla y archivarla
        self.assertFalse(self.tpl["7d"].active)

    def test_un_solo_registro_por_hito(self):
        with self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"), self.env.cr.savepoint():
            self.Template.create({"name": "Dup", "code": "dup_7d", "body": "x", "reventa_stage": "7d"})

    def test_permisos(self):
        for usuario, escribir in ((self.vendedor, False), (self.gerente, True)):
            with self.subTest(usuario=usuario.login):
                tpl = self.tpl["15d"].with_user(usuario)
                self.assertEqual(tpl.body, REVENTA_DEFAULTS["15d"])        # ambos la leen
                if escribir:
                    tpl.body = "Hola {primer_nombre}"
                else:
                    with self.assertRaises(AccessError):
                        tpl.body = "Hola"
        for usuario in (self.portal, self.env.ref("base.public_user")):
            with self.subTest(usuario=usuario.login), self.assertRaises(AccessError):
                self.Template.with_user(usuario).search([("reventa_stage", "!=", False)])

    def test_no_se_mezclan_con_campanas_ni_envio_individual(self):
        campana = self.env["suplein.sms.campaign"].with_user(self.gerente).create({
            "name": "C", "body": "Hola", "partner_ids": [(6, 0, self.partner.ids)],
            "template_id": self.tpl["7d"].id})
        with self.assertRaises(UserError):
            campana.action_launch()
        wizard = self.env["suplein.sms.send.wizard"].with_user(self.vendedor).create(
            {"partner_id": self.partner.id, "body": "Tu {producto}"})
        with self.assertRaises(UserError):
            wizard.action_send()
        # El selector de la interfaz tampoco las ofrece.
        self.assertIn("reventa_stage", self.env["suplein.sms.campaign"]._fields["template_id"].domain)
        self.assertIn("reventa_stage", self.env["suplein.sms.send.wizard"]._fields["template_id"].domain)
        self.assertEqual(sms_text.render("{producto}", None), "{producto}")   # fuera de reventa no se rellena
