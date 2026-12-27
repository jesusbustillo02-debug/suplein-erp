# -*- coding: utf-8 -*-
"""Bitácora ligera de notificaciones publicadas y control anti-duplicados (limpieza > 90 días)."""
import logging
from datetime import timedelta

from odoo import api, fields, models
from odoo.tools.sql import index_exists

_logger = logging.getLogger(__name__)

DEDUPE_UNIQUE_INDEX = "suplein_notificacion_log_dedupe_key_uniq"


class SupleinNotificacionLog(models.Model):
    _name = "suplein.notificacion.log"
    _description = "Historial de notificaciones SUPLEIN"
    _order = "create_date desc, id desc"
    _rec_name = "title"

    event_code = fields.Char(string="Evento", required=True, readonly=True, index=True)
    badge = fields.Char(string="Etiqueta", readonly=True)
    title = fields.Char(string="Título", required=True, readonly=True)
    dedupe_key = fields.Char(string="Clave anti-duplicado", readonly=True, index=True)
    res_model = fields.Char(string="Modelo origen", readonly=True)
    res_id = fields.Integer(string="ID origen", readonly=True)
    channel_id = fields.Many2one(
        "discuss.channel", string="Canal", readonly=True, ondelete="set null"
    )
    mail_message_id = fields.Many2one(
        "mail.message", string="Mensaje Discuss", readonly=True, ondelete="set null"
    )
    state = fields.Selection(
        [
            ("sent", "Publicada"),
            ("error", "Error"),
        ],
        string="Estado",
        required=True,
        default="sent",
        readonly=True,
        index=True,
    )
    error_summary = fields.Char(string="Detalle técnico", readonly=True)

    def init(self):
        super().init()
        if not index_exists(self.env.cr, DEDUPE_UNIQUE_INDEX):
            # SQL estático: evita duplicados incluso bajo peticiones concurrentes.
            self.env.cr.execute("""
                CREATE UNIQUE INDEX suplein_notificacion_log_dedupe_key_uniq
                    ON suplein_notificacion_log (dedupe_key)
                 WHERE dedupe_key IS NOT NULL AND dedupe_key != ''
            """)

    @api.model
    def _cron_cleanup_old_logs(self, days=90):
        """Elimina registros de historial con más de `days` días para mantener la tabla liviana."""
        days = max(1, int(days or 90))
        cutoff = fields.Datetime.now() - timedelta(days=days)
        old_logs = self.sudo().search([("create_date", "<", cutoff)])
        count = len(old_logs)
        if old_logs:
            old_logs.unlink()
            _logger.info("suplein_notificaciones: %s registros de historial (>%s días) limpiados.", count, days)
        return count
