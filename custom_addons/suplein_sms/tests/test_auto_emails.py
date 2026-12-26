# -*- coding: utf-8 -*-
"""Pruebas de correos HTML automáticos para los 3 estados de pedido en suplein.sms.auto.rule."""
import os
import uuid
from unittest.mock import MagicMock, patch

from odoo import Command
from odoo.exceptions import AccessError
from odoo.service.model import get_public_method
from odoo.tests import TransactionCase, new_test_user, tagged

POST = "odoo.addons.suplein_reventa.models.labsmobile_service.requests.post"
SEND_MAIL = "odoo.addons.mail.models.mail_template.MailTemplate.send_mail"
LOGO_PARAM = "suplein_sms.email_logo_url"
LOGO_HTTPS = "https://suplein.com/images/logo-suplein.png"


@tagged("post_install", "-at_install")
class TestAutoEmails(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Rule = cls.env["suplein.sms.auto.rule"]
        cls.wh = cls.env["stock.warehouse"].search([("company_id", "=", cls.env.company.id)], limit=1)
        cls.partner = cls.env["res.partner"].create({
            "name": "Carlos Atleta",
            "email": "carlos.atleta@example.com",
            "mobile": "300 555 0199",
            "street": "Calle 84 # 45-20",
            "city": "Barranquilla",
        })
        cls.partner_sin_email = cls.env["res.partner"].create({
            "name": "Sin Correo",
            "mobile": "300 555 0100",
        })
        cls.product = cls.env["product.product"].create({
            "name": "Creatina Monohidratada 300g",
            "default_code": "TEST-EMAIL-CREA",
            "type": "consu",
            "is_storable": True,
            "list_price": 120000,
            "suplein_servings_per_unit": 60,
        })
        cls.service_product = cls.env["product.product"].create({
            "name": "Asesoria Nutricional Servicio",
            "default_code": "TEST-EMAIL-SERV",
            "type": "service",
            "list_price": 30000,
        })
        cls.bodeguero = new_test_user(
            cls.env, login="email_bodega", groups="base.group_user,stock.group_stock_user")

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
        # Dejar logo vacío por defecto para controlar cada escenario explícitamente.
        icp.set_param(LOGO_PARAM, "")
        self.env.company.write({
            "suplein_puntos_auto": True,
            "suplein_puntos_cop_por_bloque": 10000,
            "suplein_puntos_por_bloque": 500,
        })
        self.resp = MagicMock(status_code=200, content=b"x")
        self.resp.json.return_value = {"code": "0"}
        post = patch(POST, return_value=self.resp)
        self.post = post.start()
        self.addCleanup(post.stop)
        self.env["suplein.labsmobile.cupo"].sudo().search([]).unlink()

        self.rule_received = self.env.ref("suplein_sms.auto_rule_sale_confirmed")
        self.rule_shipped = self.env.ref("suplein_sms.auto_rule_delivery_shipped")
        self.rule_delivered = self.env.ref("suplein_sms.auto_rule_delivery_delivered")
        self.tpl_received = self.env.ref("suplein_sms.mail_template_order_received")
        self.tpl_shipped = self.env.ref("suplein_sms.mail_template_order_shipped")
        self.tpl_delivered = self.env.ref("suplein_sms.mail_template_order_delivered")

        self.rule_received.write({
            "active_sending": False,
            "channel_scope": "all",
            "email_active_sending": True,
            "email_channel_scope": "manual_only",
            "email_template_id": self.tpl_received.id,
        })
        self.rule_shipped.write({
            "active_sending": True,
            "channel_scope": "all",
            "email_active_sending": True,
            "email_channel_scope": "all",
            "email_template_id": self.tpl_shipped.id,
        })
        self.rule_delivered.write({
            "active_sending": True,
            "channel_scope": "all",
            "email_active_sending": True,
            "email_channel_scope": "all",
            "email_template_id": self.tpl_delivered.id,
        })
        self.env["stock.quant"]._update_available_quantity(self.product, self.wh.lot_stock_id, 50)

    def _crear_orden(self, web=False, partner=None, confirm=True, product=None, qty=2, price=120000):
        order = self.env["sale.order"].create({
            "partner_id": (partner or self.partner).id,
            "warehouse_id": self.wh.id,
            "medusa_order_id": ("order_TEST_MAIL_%s" % uuid.uuid4().hex[:8]) if web else False,
            "order_line": [Command.create({
                "product_id": (product or self.product).id,
                "product_uom_qty": qty,
                "price_unit": price,
                "tax_id": [Command.clear()],
            })],
        })
        if confirm:
            order.action_confirm()
        return order

    def _validar_picking(self, picking):
        picking = picking.with_user(self.bodeguero)
        picking.action_assign()
        for move in picking.move_ids:
            move.write({"quantity": move.product_uom_qty, "picked": True})
        picking.button_validate()
        self.assertEqual(picking.state, "done")
        return picking

    def _mails_de(self, record):
        return self.env["mail.mail"].sudo().search([
            ("model", "=", record._name),
            ("res_id", "=", record.id),
        ])

    def _assert_sin_prohibidos(self, text):
        low = (text or "").lower()
        for prohibido in ("localhost", "127.0.0.1", "envío gratis", "envio gratis", "$60", "equivalente"):
            self.assertNotIn(prohibido, low)

    # -- 1. Pedido Recibido (con puntos, logo HTTPS y fallback) ----------
    def test_pedido_recibido_con_puntos_logo_y_sin_duplicar(self):
        # Con logo HTTPS configurado: debe renderizar <img src="https://...">
        self.env["ir.config_parameter"].set_param(LOGO_PARAM, LOGO_HTTPS)
        # 2 x 120.000 = 240.000 COP -> 24 bloques x 500 = 12.000 puntos
        order = self._crear_orden(web=False)
        self.assertTrue(order.suplein_email_received_sent)
        self.assertEqual(order.suplein_email_puntos_ganados, 12000)
        self.assertEqual(order.suplein_email_puntos_saldo, 12000)

        mails = self._mails_de(order)
        self.assertEqual(len(mails), 1)
        mail = mails[0]
        self.assertIn("notificaciones@suplein.com", mail.email_from or "")
        self.assertEqual(mail.reply_to, "contacto@suplein.com")
        self.assertEqual(
            mail.subject,
            "SUPLEIN: Recibimos tu pedido %s y sumaste +12.000 puntos" % order.name,
        )
        self.assertIn(self.partner, mail.recipient_ids)

        body = mail.body_html or ""
        self.assertIn('src="%s"' % LOGO_HTTPS, body)
        self.assertIn("<img", body)
        self.assertIn("PEDIDO CONFIRMADO", body)
        self.assertIn("TU COMPROMISO YA ESTÁ EN MARCHA", body)
        self.assertIn("Carlos Atleta", body)
        self.assertIn(order.name, body)
        self.assertIn("Creatina Monohidratada 300g", body)
        self.assertIn("$240.000 COP", body)
        self.assertIn("Barranquilla", body)
        self.assertIn("12.000", body)
        self.assertIn("Ganaste en esta compra", body)
        self.assertIn("Tu saldo total actual", body)
        self.assertIn("descuentos en tus próximas compras y productos exclusivos", body)
        self.assertIn("https://suplein.com/cuenta?tab=puntos", body)
        self.assertIn("https://wa.me/573246725262", body)
        self._assert_sin_prohibidos(body)
        self._assert_sin_prohibidos(mail.subject)

        # Cancelar, volver a borrador y reconfirmar no duplica el correo.
        order._action_cancel()
        order.action_draft()
        order.action_confirm()
        self.assertEqual(len(self._mails_de(order)), 1)

        # Pedido web Medusa con email_channel_scope='manual_only': no envía correo.
        order_web = self._crear_orden(web=True)
        self.assertFalse(order_web.suplein_email_received_sent)
        self.assertEqual(len(self._mails_de(order_web)), 0)

    def test_pedido_recibido_sin_puntos_y_fallback_sin_logo(self):
        # Logo vacío (o no HTTPS): no debe renderizar <img> y usa logotipo tipográfico.
        self.env["ir.config_parameter"].set_param(LOGO_PARAM, "http://inseguro.example.com/logo.png")
        # Producto de servicio -> 0 puntos ganados y 0 saldo previo.
        order = self._crear_orden(web=False, product=self.service_product, qty=1, price=30000)
        self.assertTrue(order.suplein_email_received_sent)
        self.assertEqual(order.suplein_email_puntos_ganados, 0)
        self.assertEqual(order.suplein_email_puntos_saldo, 0)

        mails = self._mails_de(order)
        self.assertEqual(len(mails), 1)
        mail = mails[0]
        self.assertEqual(
            mail.subject,
            "SUPLEIN: Recibimos tu pedido %s — ya estamos en marcha" % order.name,
        )
        self.assertNotIn("+0 puntos", mail.subject)
        body = mail.body_html or ""
        self.assertNotIn("<img", body)
        self.assertIn("SUPLEIN", body)
        self.assertNotIn("Ganaste en esta compra", body)
        self._assert_sin_prohibidos(body)

    # -- 2. Pedido En camino (cero menciones de puntos) ------------------
    def test_pedido_en_camino_sin_puntos_con_y_sin_guia(self):
        order = self._crear_orden()
        picking = order.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
        picking.write({"suplein_transportadora": "Coordinadora", "suplein_numero_guia": "CO987654"})
        picking = self._validar_picking(picking)
        self.assertTrue(picking.suplein_email_shipped_sent)
        mails = self._mails_de(picking)
        self.assertEqual(len(mails), 1)
        mail = mails[0]
        self.assertIn("notificaciones@suplein.com", mail.email_from or "")
        self.assertEqual(mail.reply_to, "contacto@suplein.com")
        self.assertEqual(mail.subject, "SUPLEIN: Tu pedido %s ya va en camino" % order.name)

        body = mail.body_html or ""
        self.assertIn("EN CAMINO", body)
        self.assertIn("TU COMBUSTIBLE YA ESTÁ EN RUTA", body)
        self.assertIn("Coordinadora", body)
        self.assertIn("CO987654", body)
        self.assertIn("Creatina Monohidratada 300g", body)
        self.assertIn("https://wa.me/573246725262", body)
        # Regla estricta: cero menciones de puntos ni saldo en "En camino".
        self.assertNotIn("puntos", body.lower())
        self.assertNotIn("saldo", body.lower())
        self.assertNotIn("puntos", (mail.subject or "").lower())
        self._assert_sin_prohibidos(body)

        # Sin duplicar al revalidar o llamar el hook directo.
        picking.button_validate()
        picking._suplein_email_auto("delivery_shipped")
        self.assertEqual(len(self._mails_de(picking)), 1)

        # Sin transportadora ni guía: renderiza limpio sin el bloque de seguimiento.
        order2 = self._crear_orden()
        picking2 = order2.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
        picking2 = self._validar_picking(picking2)
        self.assertTrue(picking2.suplein_email_shipped_sent)
        body2 = self._mails_de(picking2)[0].body_html or ""
        self.assertNotIn("Datos de seguimiento", body2)
        self.assertNotIn("Transportadora:", body2)
        self.assertNotIn("Número de guía:", body2)
        self.assertNotIn("puntos", body2.lower())

    # -- 3. Pedido Entregado (con puntos y CTA beneficios) ---------------
    def test_pedido_entregado_con_puntos_y_no_duplica(self):
        order = self._crear_orden()
        picking = self._validar_picking(
            order.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing"))
        picking.action_suplein_marcar_entregado()
        self.assertTrue(picking.suplein_entregado)
        self.assertTrue(picking.suplein_email_delivered_sent)
        mails = self._mails_de(picking)
        # 1 de En camino + 1 de Entregado
        self.assertEqual(len(mails), 2)
        delivered_mails = mails.filtered(lambda m: "fue entregado" in (m.subject or ""))
        self.assertEqual(len(delivered_mails), 1)
        mail = delivered_mails[0]
        self.assertEqual(
            mail.subject,
            "SUPLEIN: Tu pedido %s fue entregado — hora de entrenar" % order.name,
        )
        body = mail.body_html or ""
        self.assertIn("PEDIDO ENTREGADO", body)
        self.assertIn("AHORA EMPIEZA EL TRABAJO REAL", body)
        self.assertIn("Ganaste con este pedido", body)
        self.assertIn("Tu saldo total disponible", body)
        self.assertIn("12.000", body)
        self.assertIn("descuentos en tus próximas compras y productos exclusivos", body)
        self.assertIn("https://suplein.com/cuenta?tab=puntos", body)
        self.assertIn("IR A MI CUENTA Y VER BENEFICIOS", body)
        self.assertIn("https://wa.me/573246725262", body)
        self.assertIn("https://suplein.com", body)
        self.assertIn("contacto@suplein.com", body)
        self._assert_sin_prohibidos(body)

        # Sin duplicar.
        picking.action_suplein_marcar_entregado()
        picking._suplein_email_auto("delivery_delivered")
        self.assertEqual(len(self._mails_de(picking)), 2)

    # -- 4. Independencia entre SMS y Correo ----------------------------
    def test_sms_y_correo_independientes(self):
        # Apagar correo NO apaga SMS.
        self.rule_shipped.write({"active_sending": True, "email_active_sending": False})
        order1 = self._crear_orden()
        picking1 = self._validar_picking(
            order1.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing"))
        self.assertTrue(picking1.suplein_sms_shipped_sent)
        self.assertFalse(picking1.suplein_email_shipped_sent)
        self.assertEqual(len(self._mails_de(picking1)), 0)
        self.assertEqual(self.post.call_count, 1)

        # Apagar SMS NO apaga correo.
        self.rule_shipped.write({"active_sending": False, "email_active_sending": True})
        order2 = self._crear_orden()
        picking2 = self._validar_picking(
            order2.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing"))
        self.assertFalse(picking2.suplein_sms_shipped_sent)
        self.assertTrue(picking2.suplein_email_shipped_sent)
        self.assertEqual(len(self._mails_de(picking2)), 1)
        self.assertEqual(self.post.call_count, 1)

    # -- 5. Resiliencia: sin correo y fallo SMTP no bloquean ------------
    def test_sin_correo_ni_error_smtp_bloquean_operacion(self):
        # Cliente sin email: no bloquea ni marca enviado.
        order_sin = self._crear_orden(partner=self.partner_sin_email)
        self.assertEqual(order_sin.state, "sale")
        self.assertFalse(order_sin.suplein_email_received_sent)
        self.assertEqual(len(self._mails_de(order_sin)), 0)
        picking_sin = self._validar_picking(
            order_sin.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing"))
        picking_sin.action_suplein_marcar_entregado()
        self.assertTrue(picking_sin.suplein_entregado)
        self.assertFalse(picking_sin.suplein_email_shipped_sent)
        self.assertFalse(picking_sin.suplein_email_delivered_sent)

        # Error simulado en send_mail: jamás bloquea confirmar, validar ni entregar.
        with patch(SEND_MAIL, side_effect=RuntimeError("SMTP caido")):
            order_err = self._crear_orden()
            self.assertEqual(order_err.state, "sale")
            self.assertFalse(order_err.suplein_email_received_sent)
            picking_err = self._validar_picking(
                order_err.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing"))
            self.assertEqual(picking_err.state, "done")
            self.assertFalse(picking_err.suplein_email_shipped_sent)
            picking_err.action_suplein_marcar_entregado()
            self.assertTrue(picking_err.suplein_entregado)
            self.assertFalse(picking_err.suplein_email_delivered_sent)

    # -- 6. Seguridad SEC-01 e idempotencia de inicialización -----------
    def test_seguridad_y_defaults_idempotentes(self):
        for nombre in ("_enviar_correo_a_registro", "_aplica_correo_a", "_suplein_init_email_defaults"):
            with self.assertRaises(AccessError):
                get_public_method(self.Rule, nombre)
        with self.assertRaises(AccessError):
            get_public_method(self.env["sale.order"], "_compute_suplein_email_info")
        with self.assertRaises(AccessError):
            get_public_method(self.env["stock.picking"], "_compute_suplein_email_info")

        # Si el usuario apagó el correo o cambió el canal, _suplein_init_email_defaults no lo pisa.
        self.rule_shipped.write({"email_active_sending": False, "email_channel_scope": "web_only"})
        self.Rule._suplein_init_email_defaults()
        self.assertFalse(self.rule_shipped.email_active_sending)
        self.assertEqual(self.rule_shipped.email_channel_scope, "web_only")
