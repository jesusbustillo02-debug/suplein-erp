# -*- coding: utf-8 -*-
"""Mensajes automáticos editables (suplein.sms.auto.rule). LabsMobile siempre está mockeado."""
import os
import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

from odoo import Command, fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged

POST = "odoo.addons.suplein_reventa.models.labsmobile_service.requests.post"
SEND = "odoo.addons.suplein_reventa.models.labsmobile_service.SupleinLabsmobileService._send_sms"
SHIPPED_DEFAULT = "SUPLEIN: Tu pedido se encuentra en camino."
DELIVERED_DEFAULT = "SUPLEIN: Tu pedido ya fue entregado, gracias por tu compra"


@tagged("post_install", "-at_install")
class TestAutoRules(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Rule = cls.env["suplein.sms.auto.rule"]
        cls.wh = cls.env["stock.warehouse"].search([("company_id", "=", cls.env.company.id)], limit=1)
        cls.partner = cls.env["res.partner"].create({"name": "Ana Prueba", "mobile": "300 123 4567"})
        cls.product = cls.env["product.product"].create({
            "name": "Whey Auto SMS", "default_code": "TEST-AUTO-SMS", "type": "consu",
            "is_storable": True, "list_price": 100000, "suplein_servings_per_unit": 30})
        cls.gerente = new_test_user(cls.env, login="auto_gerente", groups="sales_team.group_sale_manager")
        cls.vendedor = new_test_user(cls.env, login="auto_vendedor", groups="sales_team.group_sale_salesman")
        cls.portal = new_test_user(cls.env, login="auto_portal", groups="base.group_portal")
        cls.bodeguero = new_test_user(cls.env, login="auto_bodega", groups="base.group_user,stock.group_stock_user")

    def setUp(self):
        super().setUp()
        env_limpio = {k: v for k, v in os.environ.items() if not k.startswith("LABSMOBILE_")}
        patcher = patch.dict(os.environ, env_limpio, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        icp = self.env["ir.config_parameter"]
        for key, value in (("username", "usuario@test"), ("api_token", "token-test"),
                           ("dry_run", "0"), ("daily_limit", "300")):
            icp.set_param("suplein_reventa.labsmobile_" + key, value)
        self.resp = MagicMock(status_code=200, content=b"x")
        self.resp.json.return_value = {"code": "0"}
        post = patch(POST, return_value=self.resp)
        self.post = post.start()
        self.addCleanup(post.stop)
        self.env["suplein.labsmobile.cupo"].sudo().search([]).unlink()
        self.shipped = self.env.ref("suplein_sms.auto_rule_delivery_shipped")
        self.delivered = self.env.ref("suplein_sms.auto_rule_delivery_delivered")
        self.confirmed = self.env.ref("suplein_sms.auto_rule_sale_confirmed")
        # El usuario puede haber editado los textos/estados en esta base: se parte de fábrica (se revierte).
        self.shipped.write({"body": SHIPPED_DEFAULT, "active_sending": True, "channel_scope": "all"})
        self.delivered.write({"body": DELIVERED_DEFAULT, "active_sending": True, "channel_scope": "all"})
        self.confirmed.write({"active_sending": False, "channel_scope": "all"})
        self.env["stock.quant"]._update_available_quantity(self.product, self.wh.lot_stock_id, 50)

    # ------------------------------------------------------------------
    def _despacho(self, web=False, partner=None):
        order = self.env["sale.order"].create({
            "partner_id": (partner or self.partner).id, "warehouse_id": self.wh.id,
            "medusa_order_id": ("order_TEST_AUTO_%s" % uuid.uuid4().hex[:8]) if web else False,
            "order_line": [Command.create({"product_id": self.product.id, "product_uom_qty": 1,
                                           "price_unit": 100000, "tax_id": [Command.clear()]})]})
        order.action_confirm()
        return order.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")

    def _validar(self, picking):
        picking = picking.with_user(self.bodeguero)
        picking.action_assign()
        for move in picking.move_ids:
            move.write({"quantity": move.product_uom_qty, "picked": True})
        picking.button_validate()
        self.assertEqual(picking.state, "done")
        return picking

    def _mensajes(self):
        return [c.kwargs["json"]["message"] for c in self.post.call_args_list]

    # -- entrega: en camino ---------------------------------------------
    def test_en_camino_con_texto_editado_y_sin_duplicar(self):
        self.shipped.write({"body": "SUPLEIN: Pedido {pedido} en camino con {transportadora}, guia {guia}."})
        picking = self._despacho()
        picking.write({"suplein_transportadora": "Servientrega", "suplein_numero_guia": "SV123"})
        picking = self._validar(picking)
        self.assertEqual(self._mensajes(), ["SUPLEIN: Pedido %s en camino con Servientrega, guia SV123."
                                            % picking.sale_id.name])
        self.assertTrue(picking.suplein_sms_shipped_sent)
        log = self.env["suplein.sms.log"].search([("origin", "=", "auto")], limit=1)
        self.assertEqual((log.state, log.partner_id), ("sent", self.partner))
        # Reintentos: ni el hook directo ni validar de nuevo reenvían.
        picking._suplein_sms_auto("delivery_shipped")
        picking.button_validate()
        self.assertEqual(self.post.call_count, 1)

    # -- entrega: entregado ---------------------------------------------
    def test_entregado_texto_por_defecto_y_sin_duplicar(self):
        picking = self._validar(self._despacho())
        picking.action_suplein_marcar_entregado()
        self.assertEqual(self._mensajes(), [SHIPPED_DEFAULT, DELIVERED_DEFAULT[:155]])
        self.assertTrue(picking.suplein_entregado and picking.suplein_sms_delivered_sent)
        picking.action_suplein_marcar_entregado()
        picking._suplein_sms_auto("delivery_delivered")
        self.assertEqual(self.post.call_count, 2)

    def test_entregado_texto_modificado(self):
        self.delivered.body = "SUPLEIN: Gracias {primer_nombre}, tu pedido {pedido} llego."
        picking = self._validar(self._despacho())
        picking.action_suplein_marcar_entregado()
        self.assertEqual(self._mensajes()[-1], "SUPLEIN: Gracias Ana, tu pedido %s llego." % picking.sale_id.name)

    def test_apagar_el_envio_no_falla(self):
        self.shipped.active_sending = False
        self.delivered.active_sending = False
        picking = self._validar(self._despacho())
        picking.action_suplein_marcar_entregado()
        self.assertEqual(self.post.call_count, 0)
        self.assertFalse(picking.suplein_sms_shipped_sent or picking.suplein_sms_delivered_sent)
        self.assertTrue(picking.suplein_entregado)

    def test_channel_scope(self):
        self.shipped.channel_scope = "manual_only"
        self._validar(self._despacho(web=True))
        self.assertEqual(self.post.call_count, 0, "Pedido web con alcance solo manual: no se envía")
        manual = self._validar(self._despacho())
        self.assertEqual(self.post.call_count, 1)
        self.assertTrue(manual.suplein_sms_shipped_sent)
        self.shipped.channel_scope = "web_only"
        self._validar(self._despacho())
        self.assertEqual(self.post.call_count, 1, "Pedido manual con alcance solo web: no se envía")

    def test_dry_run_se_respeta(self):
        self.env["ir.config_parameter"].set_param("suplein_reventa.labsmobile_dry_run", "1")
        picking = self._validar(self._despacho())
        self.assertEqual(self.post.call_args.kwargs["json"].get("test"), 1)
        self.assertTrue(picking.suplein_sms_shipped_sent)
        self.assertEqual(self.env["suplein.sms.log"].search([("origin", "=", "auto")], limit=1).state, "dry_run")
        self.assertFalse(self.env["suplein.labsmobile.cupo"].sudo().search([]).mapped("enviados"))

    def test_un_fallo_no_bloquea_validar_ni_entregar(self):
        with patch(SEND, side_effect=RuntimeError("red caida")):
            picking = self._validar(self._despacho())
            picking.action_suplein_marcar_entregado()
        self.assertEqual(picking.state, "done")
        self.assertTrue(picking.suplein_entregado)
        self.assertFalse(picking.suplein_sms_shipped_sent or picking.suplein_sms_delivered_sent)
        # LabsMobile rechaza: tampoco se marca como enviado (se podrá reintentar).
        self.resp.status_code = 500
        otro = self._validar(self._despacho())
        self.assertFalse(otro.suplein_sms_shipped_sent)
        # Cliente sin teléfono: se omite sin error.
        sin_tel = self.env["res.partner"].create({"name": "Sin Telefono"})
        sin = self._validar(self._despacho(partner=sin_tel))
        self.assertFalse(sin.suplein_sms_shipped_sent)

    # -- pedido confirmado ----------------------------------------------
    def test_pedido_confirmado_apagado_por_defecto(self):
        rule = self.env.ref("suplein_sms.auto_rule_sale_confirmed")
        self.assertFalse(rule.active_sending)
        self._despacho()
        self.assertEqual(self.post.call_count, 0)
        rule.active_sending = True
        picking = self._despacho()
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self._mensajes()[0], "SUPLEIN: Recibimos tu pedido %s. Ya lo estamos preparando."
                         % picking.sale_id.name)
        self.assertTrue(picking.sale_id.suplein_sms_confirmed_sent)

    # -- render seguro --------------------------------------------------
    def test_render_seguro(self):
        render = self.Rule._render_text
        permitidas = ("nombre", "guia")
        self.assertEqual(render("Hola {nombre}, guia {guia}!", {"nombre": "Ana", "guia": None}, permitidas),
                         "Hola Ana, guia!")
        self.assertEqual(render("Raro { suelta } {x} {{nombre}} }", {"nombre": "Ana"}, permitidas),
                         "Raro suelta Ana")
        self.assertEqual(render("{__class__} {0}", {}, permitidas), "")
        with self.assertRaises(ValidationError):
            self.shipped.body = "Hola {precio}"
        with self.assertRaises(ValidationError):
            self.shipped.body = "   "

    def test_contador_aviso_y_vista_previa(self):
        self.shipped.body = "SUPLEIN " + "x" * 200
        self.assertGreater(self.shipped.char_count, 155)
        self.assertTrue(self.shipped.gsm_warning)
        self.shipped.body = "SUPLEIN: Pedido {pedido} con {guia}."
        self.assertFalse(self.shipped.gsm_warning)
        self.assertEqual(self.shipped.preview_text, "SUPLEIN: Pedido S00042 con GU123456.")
        self.assertIn("{guia}", self.shipped.available_variables)

    # -- permisos -------------------------------------------------------
    def test_permisos(self):
        Rule = self.Rule
        self.assertEqual(Rule.with_user(self.vendedor).search([]), Rule.search([]))
        with self.assertRaises(AccessError):
            self.shipped.with_user(self.vendedor).write({"body": "x"})
        self.shipped.with_user(self.gerente).write({"body": "SUPLEIN: Va en camino."})
        for user in (self.gerente, self.vendedor):
            with self.assertRaises(AccessError):
                Rule.with_user(user).create({"code": "otro", "name": "Otro", "body": "x"})
            with self.assertRaises(AccessError):
                self.shipped.with_user(user).unlink()
        for user in (self.portal,):
            with self.assertRaises(AccessError):
                Rule.with_user(user).search([])
        with self.assertRaises(AccessError):
            self.env["suplein.sms.auto.rule"].with_user(self.env.ref("base.public_user")).search([])

    def test_codigo_inmutable_y_regla_de_sistema_no_se_borra(self):
        with self.assertRaises(UserError):
            self.shipped.code = "otro_codigo"
        with self.assertRaises(UserError):
            self.shipped.unlink()

    def test_sin_metodos_publicos_de_envio(self):
        from odoo.service.model import get_public_method
        for nombre in ("_enviar_a_partner", "_render", "_get_rule"):
            with self.assertRaises(AccessError):
                get_public_method(self.Rule, nombre)

    # -- reventa y alerta de stock --------------------------------------
    def test_reventa_lee_la_regla(self):
        regla = self.env.ref("suplein_sms.auto_rule_reventa_7d")
        regla.body = "Hola {primer_nombre}! Quedan {dias} de {producto}. SUPLEIN"
        hoy = fields.Date.context_today(self.Rule)
        seg = self.env["suplein.reventa.seguimiento"].create({
            "partner_id": self.partner.id, "product_id": self.product.id,
            "fecha_compra": hoy - timedelta(days=23)})
        self.assertTrue(seg._sms_mensaje("7d").startswith("Hola Ana! Quedan "))
        regla.active_sending = False
        res = seg._enviar_aviso_sms("7d")
        self.assertEqual((res["ok"], res["error"]), (False, "desactivado"))
        self.assertEqual(self.post.call_count, 0)
        regla.active_sending = True
        self.partner.suplein_sms_opt_out = True
        self.assertEqual(seg._enviar_aviso_sms("7d")["error"], "opt_out")
        self.assertEqual(self.post.call_count, 0)

    def test_alerta_de_stock_lee_la_regla(self):
        icp = self.env["ir.config_parameter"]
        icp.set_param("suplein_sms.stock_alert_enabled", "1")
        icp.set_param("suplein_sms.stock_alert_phone", "3001234567")
        icp.set_param("suplein_sms.stock_alert_threshold", "2")
        Product = self.env["product.product"]
        Product.with_context(active_test=False).search([("id", "!=", self.product.id)]).write(
            {"suplein_stock_alert_exclude": True})
        self.product.suplein_stock_alert_sent = False
        regla = self.env.ref("suplein_sms.auto_rule_stock_alert")
        regla.write({"body": "ALERTA {sku} queda {stock}", "active_sending": False})
        self.env["stock.quant"]._update_available_quantity(self.product, self.wh.lot_stock_id, -49)
        self.env.invalidate_all()
        self.assertEqual(Product._cron_suplein_stock_alert(), 0)
        self.assertEqual(self.post.call_count, 0)
        regla.active_sending = True
        self.assertEqual(Product._cron_suplein_stock_alert(), 1)
        self.assertEqual(self._mensajes(), ["ALERTA TEST-AUTO-SMS queda 1"])
