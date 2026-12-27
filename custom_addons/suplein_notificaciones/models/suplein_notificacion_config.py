# -*- coding: utf-8 -*-
"""Configuración del Centro Unificado de Notificaciones SUPLEIN (interruptor maestro y por evento)."""
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


class SupleinNotificacionConfig(models.Model):
    _name = "suplein.notificacion.config"
    _description = "Configuración de Notificaciones SUPLEIN"
    _rec_name = "name"

    name = fields.Char(
        string="Nombre",
        required=True,
        readonly=True,
        default="Centro de Notificaciones SUPLEIN",
    )
    active_notifications = fields.Boolean(
        string="Notificaciones activas",
        default=True,
        help="Interruptor maestro. Si se apaga, no se publicará ningún evento en Discuss.",
    )
    channel_id = fields.Many2one(
        "discuss.channel",
        string="Canal destino",
        domain="[('channel_type', '=', 'channel')]",
        ondelete="set null",
        help="Canal interno de Conversaciones donde se publican todas las notificaciones.",
    )
    stock_threshold = fields.Integer(
        string="Umbral stock crítico BQ",
        default=0,
        help="Unidades mínimas en BQ/Existencias para disparar alerta de stock crítico. "
             "0 = reutilizar el umbral configurado en Alertas de stock (o 2 por defecto), "
             "sin depender de que el envío por SMS esté encendido.",
    )

    # A. Ventas y Clientes
    notify_order_confirmed = fields.Boolean(string="Pedido confirmado", default=True)
    notify_order_review_409 = fields.Boolean(string="Pedido web en revisión (409)", default=True)
    notify_order_cancelled = fields.Boolean(string="Pedido confirmado cancelado", default=True)
    notify_premium_changed = fields.Boolean(string="Cambios de Suplein Premium", default=True)

    # B. Promociones y Catálogo
    notify_promo_activated = fields.Boolean(string="Promoción activada", default=True)
    notify_promo_expired = fields.Boolean(string="Promoción vencida", default=True)
    notify_promo_expiring_24h = fields.Boolean(string="Promoción por vencer (≤ 24 h)", default=True)

    # C. Mensajería y Recompra
    notify_msg_sent = fields.Boolean(string="SMS y correos automáticos enviados", default=True)
    notify_msg_failed_or_limit = fields.Boolean(
        string="Fallo de SMS/correo o tope diario LabsMobile", default=True
    )
    notify_recompra_daily_digest = fields.Boolean(
        string="Resumen diario de recompra (hitos 0d / 7d)", default=True
    )

    # D. Inventario y Vencimientos
    notify_stock_critical = fields.Boolean(
        string="Stock crítico y reposición en BQ/Existencias", default=True
    )
    notify_lots_expiring_digest = fields.Boolean(
        string="Resumen diario de lotes por vencer", default=True
    )

    # E. Embajadores y Comunidad
    notify_ambassador_order = fields.Boolean(
        string="Compra atribuida y comisión de embajador", default=True
    )
    notify_ambassador_redemption_unlocked = fields.Boolean(
        string="Canje mensual de embajador desbloqueado", default=True
    )
    notify_referral_converted = fields.Boolean(
        string="Bono de referido acreditado", default=True
    )
    notify_birthdays_daily_digest = fields.Boolean(
        string="Resumen diario de cumpleaños", default=True
    )

    # F. Salud del Sistema y Sincronización
    notify_outbox_error = fields.Boolean(
        string="Errores reiterados/definitivos en outbox (Medusa / Woo)", default=True
    )

    log_count = fields.Integer(string="Notificaciones registradas", compute="_compute_log_count")

    def _compute_log_count(self):
        total = self.env["suplein.notificacion.log"].sudo().search_count([])
        for rec in self:
            rec.log_count = total

    @api.constrains("stock_threshold")
    def _check_stock_threshold(self):
        for rec in self:
            if rec.stock_threshold < 0:
                raise ValidationError(_("El umbral de stock crítico no puede ser negativo."))

    @api.ondelete(at_uninstall=False)
    def _unlink_never(self):
        raise UserError(_("La configuración de notificaciones SUPLEIN no se puede eliminar."))

    def _check_manager_access(self):
        if not (
            self.env.su
            or self.env.user.has_group("base.group_system")
            or self.env.user.has_group("sales_team.group_sale_manager")
        ):
            raise AccessError(
                _("Solo administradores o gerentes de Ventas pueden gestionar las notificaciones SUPLEIN.")
            )

    @api.model
    def _get_singleton(self):
        """Devuelve la configuración única (creándola si no existe). Uso interno."""
        cfg = self.env.ref(
            "suplein_notificaciones.suplein_notificacion_config_main", raise_if_not_found=False
        )
        if cfg and cfg.exists():
            return cfg
        cfg = self.sudo().search([], order="id asc", limit=1)
        if cfg:
            return cfg
        return self.sudo().create({"name": "Centro de Notificaciones SUPLEIN"})

    @api.model
    def action_open_config(self):
        """Abre directamente el formulario único de configuración de Notificaciones SUPLEIN."""
        self._check_manager_access()
        cfg = self._get_singleton()
        return {
            "type": "ir.actions.act_window",
            "name": _("Notificaciones SUPLEIN"),
            "res_model": self._name,
            "res_id": cfg.id,
            "view_mode": "form",
            "target": "current",
        }

    def action_send_test_notification(self):
        """Envía una notificación de prueba al canal configurado para validar la bandeja."""
        self.ensure_one()
        self._check_manager_access()
        service = self.env["suplein.notificacion.service"]
        msg = service._notify(
            "test_ping",
            "Notificación de prueba del Centro SUPLEIN",
            [
                ("Ejecutada por", self.env.user.name),
                ("Estado maestro", "Activo" if self.active_notifications else "Apagado (prueba forzada)"),
                ("Canal", "# %s" % (self.channel_id.name or "SUPLEIN Notificaciones")),
            ],
            record=self,
            badge="[SISTEMA]",
            force=True,
        )
        if msg:
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("Notificación de prueba enviada"),
                    "message": _("Revisa el canal # %s en Conversaciones.", self.channel_id.name or "SUPLEIN Notificaciones"),
                    "type": "success",
                    "sticky": False,
                },
            }
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("No se pudo publicar la prueba"),
                "message": _("Revisa el registro del servidor para más detalles."),
                "type": "warning",
                "sticky": False,
            },
        }

    def action_sync_channel_members(self):
        """Sincroniza de forma idempotente los usuarios internos humanos en el canal."""
        self.ensure_one()
        self._check_manager_access()
        channel = self.env["suplein.notificacion.service"].sudo()._ensure_channel()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Miembros sincronizados"),
                "message": _(
                    "El canal # %(ch)s tiene %(n)s miembro(s) interno(s) activo(s).",
                    ch=channel.name,
                    n=len(channel.channel_partner_ids),
                ),
                "type": "success",
                "sticky": False,
            },
        }

    def action_open_logs(self):
        """Abre el historial reciente de notificaciones (solo lectura)."""
        self.ensure_one()
        self._check_manager_access()
        return {
            "type": "ir.actions.act_window",
            "name": _("Historial de notificaciones SUPLEIN"),
            "res_model": "suplein.notificacion.log",
            "view_mode": "list,form",
            "target": "current",
        }
