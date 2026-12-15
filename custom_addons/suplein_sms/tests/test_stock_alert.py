# -*- coding: utf-8 -*-
"""Alerta interna de stock bajo. La llamada a LabsMobile siempre está mockeada."""
import os
from unittest.mock import MagicMock, patch

from odoo.exceptions import AccessError, ValidationError
from odoo.service.model import get_public_method
from odoo.tests import TransactionCase, new_test_user, tagged

POST = "odoo.addons.suplein_reventa.models.labsmobile_service.requests.post"
DESTINO = "573001234567"


@tagged("post_install", "-at_install")
class TestStockAlert(TransactionCase):

    def setUp(self):
        super().setUp()
        env_limpio = {k: v for k, v in os.environ.items() if not k.startswith("LABSMOBILE_")}
        patcher = patch.dict(os.environ, env_limpio, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.icp = self.env["ir.config_parameter"]
        for key, value in (("username", "usuario@test"), ("api_token", "token-test"),
                           ("dry_run", "0"), ("daily_limit", "300")):
            self.icp.set_param("suplein_reventa.labsmobile_" + key, value)
        self._config(enabled="1", phone="300 123 4567", threshold="2")
        self.resp = MagicMock(status_code=200, content=b"x")
        self.resp.json.return_value = {"code": "0"}
        post = patch(POST, return_value=self.resp)
        self.post = post.start()
        self.addCleanup(post.stop)
        self.Product = self.env["product.product"]
        # Aísla de los productos reales de la base (todo se revierte al terminar).
        self.Product.with_context(active_test=False).search([]).write(
            {"suplein_stock_alert_exclude": True, "suplein_stock_alert_sent": False})
        self.env["suplein.labsmobile.cupo"].sudo().search([]).unlink()
        self.location = self.env["stock.warehouse"].search(
            [("company_id", "=", self.env.company.id)], limit=1).lot_stock_id

    def _config(self, **valores):
        for key, value in valores.items():
            self.icp.set_param("suplein_sms.stock_alert_" + key, value)

    def _producto(self, sku="TEST-ALERTA", qty=0, **vals):
        producto = self.Product.create(dict(
            {"name": "Creatina Alerta", "default_code": sku, "type": "consu", "is_storable": True}, **vals))
        if qty:
            self._mover(producto, qty)
        return producto

    def _mover(self, producto, qty):
        self.env["stock.quant"]._update_available_quantity(producto, self.location, qty)
        self.env.invalidate_all()

    def _cron(self):
        return self.Product._cron_suplein_stock_alert()

    def _logs(self):
        return self.env["suplein.sms.log"].search([("origin", "=", "stock_alert")])

    def test_envia_bajo_umbral_una_sola_vez(self):
        producto = self._producto(qty=1)
        limite = self._producto("TEST-ALERTA-OK", qty=2)  # 2 no es menor que 2
        antes = len(self._logs())
        self.assertEqual(self._cron(), 1)
        payload = self.post.call_args.kwargs["json"]
        self.assertEqual(payload["recipient"], [{"msisdn": DESTINO}])
        self.assertEqual(payload["message"], "SUPLEIN STOCK: Creatina Alerta (TEST-ALERTA) agotado o "
                                             "critico. Stock actual: 1 uds.")
        self.assertNotIn("test", payload)
        self.assertTrue(producto.suplein_stock_alert_sent)
        self.assertFalse(limite.suplein_stock_alert_sent)
        log = self._logs()[0]
        self.assertEqual(len(self._logs()), antes + 1)
        self.assertEqual((log.state, log.phone, log.partner_id.id), ("sent", DESTINO, False))
        self.assertEqual(self._cron(), 0)
        self.assertEqual(self.post.call_count, 1)

    def test_rearme_al_reponer(self):
        producto = self._producto()
        self._cron()
        self._mover(producto, 5)
        self.assertEqual(self._cron(), 0)
        self.assertFalse(producto.suplein_stock_alert_sent)
        self._mover(producto, -5)
        self.assertEqual(self._cron(), 1)
        self.assertEqual(self.post.call_count, 2)

    def test_umbral_negativo(self):
        self._config(threshold="-2")
        cero = self._producto("TEST-ALERTA-CERO")
        negativo = self._producto("TEST-ALERTA-NEG", qty=-3)
        self.assertEqual(self._cron(), 1)
        self.assertFalse(cero.suplein_stock_alert_sent)
        self.assertTrue(negativo.suplein_stock_alert_sent)

    def test_excluye_servicios_no_almacenables_archivados_y_excluidos(self):
        self._producto("TEST-AL-SERV", type="service", is_storable=False)
        self._producto("TEST-AL-CONSU", is_storable=False)
        self._producto("TEST-AL-ARCH", active=False)
        excluido = self._producto("TEST-AL-EXC", suplein_stock_alert_exclude=True)
        self.assertEqual(self._cron(), 0)
        self.post.assert_not_called()
        excluido.product_tmpl_id.suplein_stock_alert_exclude = False
        self.assertFalse(excluido.suplein_stock_alert_exclude)
        self.assertEqual(self._cron(), 1)

    def test_dry_run_no_consume_cupo(self):
        self.icp.set_param("suplein_reventa.labsmobile_dry_run", "1")
        producto = self._producto()
        self.assertEqual(self._cron(), 1)
        self.assertEqual(self.post.call_args.kwargs["json"]["test"], 1)
        self.assertEqual(self._logs()[0].state, "dry_run")
        self.assertTrue(producto.suplein_stock_alert_sent)
        self.assertFalse(self.env["suplein.labsmobile.cupo"].sudo().search([]))

    def test_desactivada_o_sin_telefono_no_envia(self):
        producto = self._producto()
        for valores in ({"enabled": "0"}, {"enabled": "1", "phone": ""}, {"phone": "12345"}):
            with self.subTest(**valores):
                self._config(**valores)
                self.assertEqual(self._cron(), 0)
        self.post.assert_not_called()
        self.assertFalse(producto.suplein_stock_alert_sent)

    def test_tope_diario_deja_pendientes(self):
        self.icp.set_param("suplein_reventa.labsmobile_daily_limit", "1")
        productos = self._producto("TEST-AL-T1") | self._producto("TEST-AL-T2")
        antes = len(self._logs())
        self.assertEqual(self._cron(), 1)
        self.assertEqual(self._cron(), 0)
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(sorted(productos.mapped("suplein_stock_alert_sent")), [False, True])
        self.assertEqual(len(self._logs()), antes + 1)

    def test_fallo_no_marca_y_detiene_el_lote(self):
        self.resp.json.return_value = {"code": "35"}
        productos = self._producto("TEST-AL-F1") | self._producto("TEST-AL-F2")
        self.assertEqual(self._cron(), 0)
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(productos.mapped("suplein_stock_alert_sent"), [False, False])
        self.assertEqual(self._logs()[0].state, "failed")

    def test_nombre_largo_cabe_en_un_sms(self):
        self._producto(name="Proteina Hipercalorica Extra Grande " * 6)
        self._cron()
        mensaje = self.post.call_args.kwargs["json"]["message"]
        self.assertLessEqual(len(mensaje), 155)
        self.assertTrue(mensaje.endswith("(TEST-ALERTA) agotado o critico. Stock actual: 0 uds."))

    def test_configuracion_solo_gerente(self):
        gerente = new_test_user(self.env, login="al_gerente", groups="sales_team.group_sale_manager")
        vendedor = new_test_user(self.env, login="al_vendedor", groups="sales_team.group_sale_salesman")
        portal = new_test_user(self.env, login="al_portal", groups="base.group_portal")
        Config = self.env["suplein.sms.stock.alert.config"]
        for user in (vendedor, portal, self.env.ref("base.public_user")):
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                Config.with_user(user).create({"enabled": True, "phone": "3001112233"})
        form = Config.with_user(gerente).create({})
        self.assertEqual((form.enabled, form.threshold), (True, 2))
        form.write({"phone": "573001112233", "threshold": -1, "message": "Bajo: {sku} {stock}"})
        form.action_save()
        cfg = self.Product._suplein_stock_alert_config()
        self.assertEqual((cfg["phone"], cfg["threshold"], cfg["message"]),
                         ("573001112233", -1, "Bajo: {sku} {stock}"))
        for malo in ({"phone": "123"}, {"message": "{precio}"}, {"message": "x" * 150}):
            with self.subTest(**malo), self.assertRaises(ValidationError):
                Config.with_user(gerente).create(malo).action_save()

    def test_sec01_envio_no_es_publico_y_cron_configurado(self):
        for metodo in ("_cron_suplein_stock_alert", "_suplein_stock_alert_config"):
            with self.subTest(metodo=metodo), self.assertRaises(AccessError):
                get_public_method(self.Product, metodo)
        cron = self.env.ref("suplein_sms.ir_cron_suplein_stock_alert")
        self.assertEqual((cron.name, cron.interval_number, cron.interval_type, cron.active),
                         ("SUPLEIN: alertas internas de stock bajo por SMS", 10, "minutes", True))
