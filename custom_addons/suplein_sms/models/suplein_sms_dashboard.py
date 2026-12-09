# -*- coding: utf-8 -*-
from odoo import api, fields, models


class SupleinSmsDashboard(models.TransientModel):
    _name = "suplein.sms.dashboard"
    _description = "Resumen de métricas de SMS"

    sent_count = fields.Integer(string="Total enviados", readonly=True)
    dry_run_count = fields.Integer(string="Simulados", readonly=True)
    failed_count = fields.Integer(string="Fallidos", readonly=True)
    pending_count = fields.Integer(string="Pendientes", readonly=True)
    success_rate = fields.Float(string="Tasa de éxito (%)", readonly=True, digits=(5, 1))
    today_used = fields.Integer(string="SMS reales hoy", readonly=True)
    daily_limit = fields.Integer(string="Tope diario", readonly=True)
    dry_run_mode = fields.Boolean(string="Modo simulación", readonly=True)

    @api.model
    def _metricas(self):
        conteo = dict(self.env["suplein.sms.log"]._read_group([], ["state"], ["__count"]))
        enviados, simulados = conteo.get("sent", 0), conteo.get("dry_run", 0)
        fallidos = conteo.get("failed", 0)
        intentos = enviados + simulados + fallidos
        usados, tope = self.env["suplein.sms.campaign"]._cupo_hoy()
        return {
            "sent_count": enviados,
            "dry_run_count": simulados,
            "failed_count": fallidos,
            "pending_count": conteo.get("pending", 0),
            "success_rate": 100.0 * (enviados + simulados) / intentos if intentos else 0.0,
            "today_used": min(usados, tope),
            "daily_limit": tope,
            "dry_run_mode": self.env["suplein.labsmobile.service"]._get_config()["dry_run"],
        }

    @api.model
    def action_open(self):
        self.env["suplein.sms.campaign"]._check_manager()
        record = self.create(self._metricas())
        return {"type": "ir.actions.act_window", "name": "Resumen SMS", "res_model": self._name,
                "res_id": record.id, "views": [(False, "form")], "view_mode": "form",
                "target": "current"}
