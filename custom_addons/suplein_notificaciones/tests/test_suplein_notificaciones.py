# -*- coding: utf-8 -*-
"""Suite completa de pruebas del Centro Unificado de Notificaciones SUPLEIN."""
from datetime import date, datetime, timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged

from odoo.addons.suplein_notificaciones.models.suplein_notificacion_service import (
    CHANNEL_NAME,
    fmt_cop,
    hoy_colombia,
)


@tagged("post_install", "-at_install")
class TestSupleinNotificaciones(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.service = cls.env["suplein.notificacion.service"]
        cls.Config = cls.env["suplein.notificacion.config"]
        cls.Log = cls.env["suplein.notificacion.log"]
        cls.State = cls.env["suplein.notificacion.state"]
        cls.cfg = cls.Config._get_singleton()
        cls.channel = cls.service._ensure_channel()

        # Producto almacenable aislado para pruebas (sin interferir con catálogo real)
        cls.product = cls.env["product.product"].create(
            {
                "name": "Proteina Test Notif",
                "default_code": "TST-NOTIF-PROT-01",
                "type": "consu",
                "is_storable": True,
                "list_price": 120000.0,
                "standard_price": 70000.0,
                "sale_ok": True,
            }
        )
        cls.partner = cls.env["res.partner"].create(
            {
                "name": "Cliente Prueba Notif",
                "city": "Barranquilla",
                "phone": "3001112233",
            }
        )
        cls.bq_loc = cls.service._get_bq_stock_location()

    def _channel_messages(self, since_id=0):
        return self.env["mail.message"].sudo().search(
            [
                ("model", "=", "discuss.channel"),
                ("res_id", "=", self.channel.id),
                ("id", ">", since_id),
            ],
            order="id asc",
        )

    def _last_msg_id(self):
        last = self.env["mail.message"].sudo().search(
            [("model", "=", "discuss.channel"), ("res_id", "=", self.channel.id)],
            order="id desc",
            limit=1,
        )
        return last.id if last else 0

    def _create_order(self, partner=None, product=None, qty=1.0, price=120000.0, **extra):
        vals = {
            "partner_id": (partner or self.partner).id,
            "order_line": [
                (
                    0,
                    0,
                    {
                        "product_id": (product or self.product).id,
                        "product_uom_qty": qty,
                        "price_unit": price,
                        "tax_id": [(5, 0, 0)],
                    },
                )
            ],
        }
        vals.update(extra)
        return self.env["sale.order"].create(vals)

    # ------------------------------------------------------------------
    # 1. Canal idempotente, miembros humanos y limpieza stock_sms
    # ------------------------------------------------------------------
    def test_01_channel_idempotent_and_human_members_only(self):
        ch1 = self.service._ensure_channel()
        ch2 = self.service._ensure_channel()
        self.assertEqual(ch1, ch2)
        self.assertEqual(ch1.name, CHANNEL_NAME)
        self.assertEqual(ch1.channel_type, "channel")
        self.assertEqual(ch1.group_public_id, self.env.ref("base.group_user"))
        self.assertFalse(ch1.group_ids, "No debe tener auto-suscripción masiva que meta cuentas técnicas")

        member_partners = ch1.channel_partner_ids
        admin = self.env.ref("base.user_admin")
        self.assertIn(admin.partner_id, member_partners)

        # Excluye cuentas técnicas y portal
        medusa_user = self.env.ref("suplein_medusa_bridge.user_medusa_bridge", raise_if_not_found=False)
        if medusa_user:
            self.assertNotIn(medusa_user.partner_id, member_partners)
        wa_user = self.env.ref("suplein_whatsapp_orders.user_whatsapp_orders", raise_if_not_found=False)
        if wa_user:
            self.assertNotIn(wa_user.partner_id, member_partners)

        portal_user = self.env["res.users"].create(
            {
                "name": "Portal Test Notif",
                "login": "portal_test_notif@example.com",
                "groups_id": [(6, 0, [self.env.ref("base.group_portal").id])],
            }
        )
        self.service._ensure_channel()
        self.assertNotIn(portal_user.partner_id, ch1.channel_partner_ids)

        # Verificar desactivación de stock_move_sms_validation
        if "stock_move_sms_validation" in self.env["res.company"]._fields:
            self.assertFalse(self.env.company.stock_move_sms_validation)

    # ------------------------------------------------------------------
    # 2. XSS escaping (SEC-01) y permisos mínimos
    # ------------------------------------------------------------------
    def test_02_xss_escaping_and_permissions(self):
        evil_name = '<script>alert("xss")</script> & <img src=x onerror=alert(1)>'
        evil_partner = self.env["res.partner"].create({"name": evil_name, "city": "<b>BQ</b>"})
        since = self._last_msg_id()
        msg = self.service._notify(
            "order_confirmed",
            "Pedido de %s" % evil_name,
            [("Cliente", evil_name), ("Ciudad", evil_partner.city)],
            record=evil_partner,
        )
        self.assertTrue(msg)
        body = str(msg.body)
        self.assertNotIn("<script>", body)
        self.assertNotIn("<img", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertIn("/odoo/res.partner/%s" % evil_partner.id, body)
        self.assertEqual(len(self._channel_messages(since)), 1)

        # Permisos mínimos: usuario portal no puede leer configuración ni log
        portal_user = self.env["res.users"].create(
            {
                "name": "Portal Sec Test",
                "login": "portal_sec_notif@example.com",
                "groups_id": [(6, 0, [self.env.ref("base.group_portal").id])],
            }
        )
        with self.assertRaises(AccessError):
            self.Config.with_user(portal_user).search([])
        with self.assertRaises(AccessError):
            self.Log.with_user(portal_user).search([])

    # ------------------------------------------------------------------
    # 3. Interruptor maestro e interruptores individuales
    # ------------------------------------------------------------------
    def test_03_master_and_per_event_switches(self):
        since = self._last_msg_id()
        self.cfg.active_notifications = False
        res = self.service._notify("order_confirmed", "No debe salir", [("Test", "1")])
        self.assertFalse(res)
        self.assertFalse(self._channel_messages(since))

        # Test manual forzado sí funciona aunque maestro esté apagado
        action = self.cfg.action_send_test_notification()
        self.assertEqual(action["params"]["type"], "success")
        self.assertEqual(len(self._channel_messages(since)), 1)

        # Prender maestro, apagar solo order_confirmed
        self.cfg.write({"active_notifications": True, "notify_order_confirmed": False})
        since2 = self._last_msg_id()
        self.assertFalse(self.service._notify("order_confirmed", "Apagado", [("A", "1")]))
        self.assertTrue(self.service._notify("order_cancelled", "Encendido", [("A", "2")]))
        msgs = self._channel_messages(since2)
        self.assertEqual(len(msgs), 1)
        self.assertIn("Encendido", str(msgs.body))

    # ------------------------------------------------------------------
    # 4. Anti-duplicados y aislamiento total de errores
    # ------------------------------------------------------------------
    def test_04_dedupe_and_error_isolation(self):
        since = self._last_msg_id()
        m1 = self.service._notify(
            "promo_expiring_24h", "Aviso único", [("SKU", "TST-1")], dedupe_key="test:dedupe:unique:1"
        )
        m2 = self.service._notify(
            "promo_expiring_24h", "Aviso único", [("SKU", "TST-1")], dedupe_key="test:dedupe:unique:1"
        )
        self.assertTrue(m1)
        self.assertFalse(m2)
        self.assertEqual(len(self._channel_messages(since)), 1)

        # Forzar fallo interno del despachador durante sale.order.action_confirm()
        order = self._create_order()
        with patch.object(
            type(self.service),
            "_post_to_channel",
            side_effect=RuntimeError("Fallo simulado Discuss"),
        ):
            order.action_confirm()
        self.assertEqual(order.state, "sale", "Un fallo en notificaciones jamás puede abortar la venta")

    # ------------------------------------------------------------------
    # 5. Pedido confirmado, cancelado, revisión 409 y Suplein Premium
    # ------------------------------------------------------------------
    def test_05_sales_review_and_premium_flows(self):
        # Pedido confirmado
        since = self._last_msg_id()
        order = self._create_order(origin="WhatsApp - BuilderBot", price=120000.0)
        order.action_confirm()
        msgs = self._channel_messages(since)
        self.assertTrue(any("[PEDIDO]" in str(m.body) and order.name in str(m.body) for m in msgs))
        order_msg = msgs.filtered(lambda m: "Nuevo pedido confirmado" in str(m.body))[:1]
        self.assertTrue(order_msg)
        self.assertIn("WhatsApp", str(order_msg.body))
        self.assertIn(fmt_cop(120000), str(order_msg.body))
        self.assertIn("/odoo/sale.order/%s" % order.id, str(order_msg.body))

        # Pedido confirmado -> cancelado
        since = self._last_msg_id()
        order._action_cancel()
        msgs = self._channel_messages(since)
        self.assertTrue(any("Pedido confirmado cancelado" in str(m.body) and order.name in str(m.body) for m in msgs))

        # Borrador cancelado NO debe notificar
        since = self._last_msg_id()
        draft_order = self._create_order()
        draft_order._action_cancel()
        self.assertFalse(
            self._channel_messages(since).filtered(lambda m: "Pedido confirmado cancelado" in str(m.body))
        )

        # Revisión 409 en suplein.medusa.evento
        since = self._last_msg_id()
        ev = self.env["suplein.medusa.evento"].create(
            {
                "event_id": "evt-test-409-notif",
                "event_type": "order.created",
                "state": "revision",
                "error_summary": "Canje web excede saldo disponible",
            }
        )
        msgs = self._channel_messages(since)
        self.assertEqual(len(msgs), 1)
        self.assertIn("[REVISIÓN 409]", str(msgs.body))
        self.assertIn("/odoo/suplein.medusa.evento/%s" % ev.id, str(msgs.body))

        # Cambios de Suplein Premium (activación, renovación, vencimiento)
        prem_partner = self.env["res.partner"].create({"name": "Cliente Premium Test"})
        since = self._last_msg_id()
        hoy = hoy_colombia()
        prem_partner.write(
            {
                "suplein_premium_desde": hoy,
                "suplein_premium_hasta": hoy + timedelta(days=365),
            }
        )
        msgs = self._channel_messages(since)
        self.assertEqual(len(msgs), 1, "Activación con alineación interna no debe duplicar")
        self.assertIn("[PREMIUM]", str(msgs.body))
        self.assertIn("Activada", str(msgs.body))

        since = self._last_msg_id()
        prem_partner.write({"suplein_premium_hasta": hoy + timedelta(days=730)})
        msgs = self._channel_messages(since)
        self.assertEqual(len(msgs), 1)
        self.assertIn("Renovada", str(msgs.body))

        since = self._last_msg_id()
        prem_partner.write({"suplein_es_premium": False})
        msgs = self._channel_messages(since)
        self.assertEqual(len(msgs), 1)
        self.assertIn("Vencida / Desactivada", str(msgs.body))

    # ------------------------------------------------------------------
    # 6. Promociones: activada, por vencer en 24h y caducada
    # ------------------------------------------------------------------
    def test_06_promos_activated_expiring_24h_and_expired(self):
        base_now = datetime(2030, 6, 1, 12, 0, 0)
        promo_prod = self.env["product.product"].create(
            {
                "name": "Creatina Promo Notif",
                "default_code": "TST-PROMO-01",
                "type": "consu",
                "is_storable": True,
                "list_price": 100000.0,
                "suplein_promo_price": 80000.0,
                "suplein_promo_start_date": base_now + timedelta(hours=2),
                "suplein_promo_end_date": base_now + timedelta(hours=20),
            }
        )
        # Paso 1: programada -> registra estado sin publicar
        since = self._last_msg_id()
        self.service._check_promos(product_ids=[promo_prod.id], now=base_now)
        self.assertFalse(self._channel_messages(since))

        # Paso 2: pasa a activa y le quedan 18 h -> promo_activated + promo_expiring_24h
        since = self._last_msg_id()
        t_active = base_now + timedelta(hours=2)
        self.service._check_promos(product_ids=[promo_prod.id], now=t_active)
        msgs = self._channel_messages(since)
        bodies = [str(m.body) for m in msgs]
        self.assertTrue(any("Promoción activada" in b and "-20% OFF" in b for b in bodies))
        self.assertTrue(any("Promoción por vencer" in b for b in bodies))

        # Re-ejecutar dentro de las 24h no debe duplicar ninguno
        since = self._last_msg_id()
        self.service._check_promos(product_ids=[promo_prod.id], now=t_active + timedelta(hours=2))
        self.assertFalse(self._channel_messages(since))

        # Paso 3: vence -> promo_expired
        since = self._last_msg_id()
        t_expired = base_now + timedelta(hours=21)
        self.service._check_promos(product_ids=[promo_prod.id], now=t_expired)
        msgs = self._channel_messages(since)
        self.assertEqual(len(msgs), 1)
        self.assertIn("Promoción vencida", str(msgs.body))
        self.assertIn(fmt_cop(100000), str(msgs.body))

    # ------------------------------------------------------------------
    # 7. Stock crítico y reposición en BQ/Existencias
    # ------------------------------------------------------------------
    def test_07_stock_critical_and_replenished(self):
        self.cfg.stock_threshold = 3
        stock_prod = self.env["product.product"].create(
            {
                "name": "BCAA Stock Test",
                "default_code": "TST-STK-01",
                "type": "consu",
                "is_storable": True,
                "list_price": 90000.0,
            }
        )
        Quant = self.env["stock.quant"].sudo()
        # Stock inicial suficiente (5 uds) -> baseline 'ok', sin notificación
        Quant._update_available_quantity(stock_prod, self.bq_loc, 5.0)
        since = self._last_msg_id()
        self.service._check_stock_critical(product_ids=[stock_prod.id])
        self.assertFalse(self._channel_messages(since))

        # Baja a 1 ud (< 3) -> dispara stock_critical una sola vez
        Quant._update_available_quantity(stock_prod, self.bq_loc, -4.0)
        since = self._last_msg_id()
        self.service._check_stock_critical(product_ids=[stock_prod.id])
        msgs = self._channel_messages(since)
        self.assertEqual(len(msgs), 1)
        self.assertIn("[STOCK]", str(msgs.body))
        self.assertIn("Stock crítico", str(msgs.body))

        # Repetir en estado bajo -> no duplica
        since = self._last_msg_id()
        self.service._check_stock_critical(product_ids=[stock_prod.id])
        self.assertFalse(self._channel_messages(since))

        # Reponer a 6 uds (>= 3) -> aviso breve de reposición
        Quant._update_available_quantity(stock_prod, self.bq_loc, 5.0)
        since = self._last_msg_id()
        self.service._check_stock_critical(product_ids=[stock_prod.id])
        msgs = self._channel_messages(since)
        self.assertEqual(len(msgs), 1)
        self.assertIn("Stock repuesto", str(msgs.body))

    # ------------------------------------------------------------------
    # 8. Mensajería (SMS fallido, tope diario, outbox Medusa / Woo)
    # ------------------------------------------------------------------
    def test_08_sms_errors_daily_limit_and_outbox_errors(self):
        # Fallo SMS normal en suplein.sms.log
        since = self._last_msg_id()
        sms_log = self.env["suplein.sms.log"].sudo().create(
            {
                "phone": "573001112233",
                "origin": "auto",
                "body": "Prueba fallo",
                "state": "failed",
                "error": "LabsMobile rechazó el mensaje",
                "partner_id": self.partner.id,
            }
        )
        msgs = self._channel_messages(since)
        self.assertEqual(len(msgs), 1)
        self.assertIn("[SMS/CORREO]", str(msgs.body))
        self.assertIn("/odoo/suplein.sms.log/%s" % sms_log.id, str(msgs.body))

        # Tope diario con anti-duplicado diario
        since = self._last_msg_id()
        self.env["suplein.sms.log"].sudo().create(
            {
                "phone": "573001112233",
                "origin": "auto",
                "body": "Prueba tope 1",
                "state": "failed",
                "error": "Tope diario de SMS alcanzado",
            }
        )
        self.env["suplein.sms.log"].sudo().create(
            {
                "phone": "573001112234",
                "origin": "auto",
                "body": "Prueba tope 2",
                "state": "failed",
                "error": "Tope diario de SMS alcanzado",
            }
        )
        msgs = self._channel_messages(since)
        self.assertEqual(len(msgs), 1, "El aviso de tope diario debe deduplicarse por día")
        self.assertIn("Tope diario", str(msgs.body))

        # Outbox Medusa: falla reiterada (intento 3) y error definitivo (intento 12 -> descartado)
        outbox_m = self.env["suplein.medusa.outbox"].sudo()._encolar(
            "catalog.sku.updated", "test:outbox:medusa:1", {"sku": "TST-NOTIF-PROT-01"}
        )
        since = self._last_msg_id()
        outbox_m._registrar_fallo(1, "HTTP 502", 502)
        outbox_m._registrar_fallo(2, "HTTP 502", 502)
        self.assertFalse(self._channel_messages(since), "Primeros 2 intentos no deben spamear")
        outbox_m._registrar_fallo(3, "HTTP 502", 502)
        outbox_m._registrar_fallo(4, "HTTP 502", 502)
        msgs = self._channel_messages(since)
        self.assertEqual(len(msgs), 1, "Falla reiterada debe avisar solo una vez")
        self.assertIn("[SISTEMA]", str(msgs.body))
        self.assertIn("Outbox Medusa", str(msgs.body))

        since = self._last_msg_id()
        outbox_m._registrar_fallo(12, "HTTP 502", 502)
        msgs = self._channel_messages(since)
        self.assertEqual(len(msgs), 1)
        self.assertIn("Error definitivo", str(msgs.body))

        # Outbox WooCommerce: falla reiterada en intento 3
        outbox_w = self.env["suplein.woo.outbox"].sudo().create(
            {"product_tmpl_id": self.product.product_tmpl_id.id, "motivo": "test"}
        )
        since = self._last_msg_id()
        outbox_w._registrar_fallo("HTTP 500", [], {})
        outbox_w._registrar_fallo("HTTP 500", [], {})
        self.assertFalse(self._channel_messages(since))
        outbox_w._registrar_fallo("HTTP 500", [], {})
        outbox_w._registrar_fallo("HTTP 500", [], {})
        msgs = self._channel_messages(since)
        self.assertEqual(len(msgs), 1)
        self.assertIn("Outbox WooCommerce", str(msgs.body))

        # Correo automático enviado (msg_sent) y fallido (msg_failed_or_limit)
        mail_partner = self.env["res.partner"].create(
            {"name": "Cliente Correo Test", "email": "correo_notif_test@example.com"}
        )
        mail_order = self._create_order(partner=mail_partner)
        rule = self.env["suplein.sms.auto.rule"]._get_rule("sale_confirmed")
        if rule and rule.email_template_id:
            rule.sudo().write({"email_active_sending": True, "email_channel_scope": "all"})
            since = self._last_msg_id()
            mail_ok = self.env["mail.mail"].sudo().create({"subject": "OK", "state": "sent"})
            with patch.object(type(rule.email_template_id), "send_mail", return_value=mail_ok.id):
                sent = rule._enviar_correo_a_registro(mail_order, mail_partner, es_web=False)
            self.assertTrue(sent)
            msgs = self._channel_messages(since)
            self.assertEqual(len(msgs), 1)
            self.assertIn("Correo automático enviado", str(msgs.body))

            since = self._last_msg_id()
            mail_err = self.env["mail.mail"].sudo().create({"subject": "ERR", "state": "exception"})
            with patch.object(type(rule.email_template_id), "send_mail", return_value=mail_err.id):
                sent_err = rule._enviar_correo_a_registro(mail_order, mail_partner, es_web=False)
            self.assertFalse(sent_err)
            msgs = self._channel_messages(since)
            self.assertEqual(len(msgs), 1)
            self.assertIn("Fallo al enviar correo automático", str(msgs.body))

    # ------------------------------------------------------------------
    # 9. Embajadores (compra, aprobación, canje mensual) y Referidos
    # ------------------------------------------------------------------
    def test_09_ambassadors_and_referrals(self):
        amb_partner = self.env["res.partner"].create(
            {"name": "Embajador Test Notif", "email": "amb_notif@example.com"}
        )
        emb = self.env["suplein.embajador"].create(
            {
                "partner_id": amb_partner.id,
                "display_name_public": "AmbNotif",
                "slug": "amb-notif-test",
                "coupon_code": "AMBNOTIF",
                "commission_rate": 10.0,
            }
        )
        emb.action_aprobar()

        # Compra atribuida a embajador
        since = self._last_msg_id()
        order = self._create_order(suplein_ambassador_id=emb.id, price=150000.0)
        order.action_confirm()
        msgs = self._channel_messages(since)
        amb_msgs = msgs.filtered(lambda m: "[EMBAJADOR]" in str(m.body))
        self.assertEqual(len(amb_msgs), 1)
        self.assertIn(fmt_cop(15000), str(amb_msgs.body))

        # Aprobar comisión -> notifica aprobación
        comision = self.env["suplein.embajador.comision"].sudo().search(
            [("sale_order_id", "=", order.id)], limit=1
        )
        self.assertTrue(comision)
        since = self._last_msg_id()
        comision._suplein_aprobar()
        msgs = self._channel_messages(since)
        self.assertTrue(any("Comisión de embajador aprobada" in str(m.body) for m in msgs))

        # Desbloqueo de canje mensual (>= 80%): único por mes
        mes = emb._suplein_mes_editable()
        since = self._last_msg_id()
        # Subir historias + collabs + visitas/ondemand para superar 80%
        self.env.company.write(
            {
                "suplein_amb_stories_target": 1,
                "suplein_amb_stories_weight": 90.0,
                "suplein_amb_collabs_target": 1,
                "suplein_amb_collabs_weight": 10.0,
                "suplein_amb_visits_weight": 0.0,
                "suplein_amb_orders_base_weight": 0.0,
                "suplein_amb_redemption_threshold": 80.0,
            }
        )
        mes.write({"stories_count": 1})
        msgs = self._channel_messages(since)
        unlock_msgs = msgs.filtered(lambda m: "Canje mensual desbloqueado" in str(m.body))
        self.assertEqual(len(unlock_msgs), 1)

        # Otra actividad en el mismo mes NO debe duplicar el aviso mensual
        since = self._last_msg_id()
        mes.write({"collabs_count": 1})
        self.assertFalse(
            self._channel_messages(since).filtered(lambda m: "Canje mensual desbloqueado" in str(m.body))
        )

        # Bono de referido acreditado
        ref_partner = self.env["res.partner"].create({"name": "Referente Test Notif"})
        mov = self.env["suplein.puntos.movimiento"]._suplein_crear_interno(
            {
                "partner_id": ref_partner.id,
                "company_id": self.env.company.id,
                "tipo": "ajuste",
                "puntos": 5000,
                "motivo": "Referido: primera compra entregada (S99999)",
            }
        )
        since = self._last_msg_id()
        self.env["suplein.puntos.mision.log"].sudo().create(
            {
                "partner_id": ref_partner.id,
                "mission_key": "referral:test_notif_999",
                "mission_type": "referral",
                "points_awarded": 5000,
                "movimiento_id": mov.id,
            }
        )
        msgs = self._channel_messages(since)
        self.assertEqual(len(msgs), 1)
        self.assertIn("[REFERIDO]", str(msgs.body))
        self.assertIn("5.000 pts", str(msgs.body))

    # ------------------------------------------------------------------
    # 10. Resúmenes diarios (con datos y verificando silencio si vacíos)
    # ------------------------------------------------------------------
    def test_10_daily_digests_and_empty_silence(self):
        # A. Recompra: fecha vacía lejana -> NO publica
        empty_day = date(2099, 1, 15)
        since = self._last_msg_id()
        self.assertFalse(self.service._send_recompra_daily_digest(hoy=empty_day))
        self.assertFalse(self._channel_messages(since))

        # Crear seguimiento cuyo hito 0d cae exactamente en empty_day
        self.product.product_tmpl_id.suplein_servings_per_unit = 30
        seg = self.env["suplein.reventa.seguimiento"].create(
            {
                "partner_id": self.partner.id,
                "product_id": self.product.id,
                "fecha_compra": empty_day - timedelta(days=30),
                "unidades_compradas": 1.0,
            }
        )
        self.assertEqual(seg.fecha_aviso_0d, empty_day)
        since = self._last_msg_id()
        msg = self.service._send_recompra_daily_digest(hoy=empty_day)
        self.assertTrue(msg)
        self.assertIn("[RECOMPRA]", str(msg.body))
        self.assertIn("/odoo/suplein.reventa.seguimiento/%s" % seg.id, str(msg.body))

        # B. Lotes por vencer: aislar lotes existentes en alerta dentro de la transacción de prueba
        Lot = self.env["stock.lot"].sudo()
        live_alert_lots = Lot.search(
            [("estado_vencimiento", "in", ("vencido", "alerta_15d", "alerta_30d", "alerta_60d"))]
        )
        if live_alert_lots:
            live_alert_lots.write({"expiration_date": False})
        since = self._last_msg_id()
        self.assertFalse(self.service._send_lots_expiring_digest(hoy=empty_day))
        self.assertFalse(self._channel_messages(since))

        # Crear lote con vencimiento en 10 días y stock > 0
        lot_prod = self.env["product.product"].create(
            {
                "name": "PreEntreno Lote Test",
                "default_code": "TST-LOT-01",
                "type": "consu",
                "is_storable": True,
                "tracking": "lot",
                "use_expiration_date": True,
            }
        )
        lot = Lot.create(
            {
                "name": "LOTE-TEST-10D",
                "product_id": lot_prod.id,
                "company_id": self.env.company.id,
                "expiration_date": fields.Datetime.now() + timedelta(days=10),
            }
        )
        self.env["stock.quant"].sudo()._update_available_quantity(
            lot_prod, self.bq_loc, 4.0, lot_id=lot
        )
        since = self._last_msg_id()
        msg = self.service._send_lots_expiring_digest(hoy=empty_day)
        self.assertTrue(msg)
        self.assertIn("[LOTES]", str(msg.body))
        self.assertIn("LOTE-TEST-10D", str(msg.body))
        self.assertIn("/odoo/stock.lot/%s" % lot.id, str(msg.body))

        # C. Cumpleaños: limpiar posibles cumpleaños del día elegido en esta transacción
        bday_day = date(2099, 7, 19)
        existing_bday = self.env["res.partner"].sudo().search([("suplein_birthday", "!=", False)]).filtered(
            lambda p: (p.suplein_birthday.month, p.suplein_birthday.day) == (bday_day.month, bday_day.day)
        )
        if existing_bday:
            existing_bday.write({"suplein_birthday": False})

        since = self._last_msg_id()
        self.assertFalse(self.service._send_birthdays_daily_digest(hoy=bday_day))
        self.assertFalse(self._channel_messages(since))

        bday_partner = self.env["res.partner"].create(
            {
                "name": "Cumpleanero Test",
                "suplein_birthday": date(1995, 7, 19),
                "mobile": "3009998877",
            }
        )
        since = self._last_msg_id()
        msg = self.service._send_birthdays_daily_digest(hoy=bday_day)
        self.assertTrue(msg)
        self.assertIn("[CUMPLEAÑOS]", str(msg.body))
        self.assertIn("Cumpleanero Test", str(msg.body))
        self.assertIn("/odoo/res.partner/%s" % bday_partner.id, str(msg.body))

    # ------------------------------------------------------------------
    # 11. Limpieza automática de logs > 90 días
    # ------------------------------------------------------------------
    def test_11_cleanup_old_logs(self):
        log_old = self.Log.sudo().create(
            {
                "event_code": "order_confirmed",
                "title": "Viejo",
                "dedupe_key": "test:old:log:cleanup",
                "state": "sent",
            }
        )
        self.env.cr.execute(
            "UPDATE suplein_notificacion_log SET create_date = %s WHERE id = %s",
            (fields.Datetime.now() - timedelta(days=100), log_old.id),
        )
        removed = self.Log._cron_cleanup_old_logs(days=90)
        self.assertGreaterEqual(removed, 1)
        self.assertFalse(log_old.exists())
