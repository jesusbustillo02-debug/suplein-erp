# -*- coding: utf-8 -*-
"""Historial de SMS. Nadie tiene permiso de crear, escribir ni borrar: solo los métodos privados
de envío escriben (con sudo acotado a este modelo), para que el historial no se pueda falsear."""
from odoo import api, fields, models

LOG_STATES = [("pending", "Pendiente"), ("sent", "Enviado"),
              ("dry_run", "Simulado"), ("failed", "Fallido")]

# Textos fijos: nunca se guarda la respuesta cruda de la API, excepciones ni credenciales.
ERRORES = {
    "telefono_invalido": "Teléfono no válido",
    "sin_credenciales": "LabsMobile sin configurar",
    "tope_diario": "Tope diario de SMS alcanzado",
    "error_red": "No hubo respuesta válida de LabsMobile",
    "rechazado": "LabsMobile rechazó el mensaje",
}


class SupleinSmsLog(models.Model):
    _name = "suplein.sms.log"
    _description = "Historial de SMS"
    _order = "id desc"
    _rec_name = "phone"

    partner_id = fields.Many2one("res.partner", string="Contacto", readonly=True, index=True,
                                 ondelete="set null")
    phone = fields.Char(string="Teléfono", readonly=True)
    campaign_id = fields.Many2one("suplein.sms.campaign", string="Campaña", readonly=True,
                                  index=True, ondelete="restrict")
    template_id = fields.Many2one("suplein.sms.template", string="Plantilla", readonly=True,
                                  ondelete="set null")
    origin = fields.Selection([("manual", "Manual"), ("campaign", "Campaña"),
                               ("stock_alert", "Alerta de stock"),
                               ("auto", "Mensaje automático"),
                               ("internal_order_alert", "Alerta interna de pedido")], string="Origen",
                              required=True, readonly=True)
    body = fields.Text(string="Texto", readonly=True)
    state = fields.Selection(LOG_STATES, string="Estado", required=True, readonly=True,
                             default="pending", index=True)
    date_sent = fields.Datetime(string="Fecha de envío", readonly=True, index=True)
    error = fields.Char(string="Error", readonly=True)
    user_id = fields.Many2one("res.users", string="Responsable", readonly=True, index=True)

    @api.model
    def _vals_resultado(self, res):
        """Convierte la respuesta de `_send_sms` en valores del historial."""
        if res["ok"]:
            state, error = ("dry_run" if res["dry_run"] else "sent"), False
        else:
            state, error = "failed", ERRORES.get(res["error"], "Error de envío")
        return {"state": state, "error": error, "date_sent": fields.Datetime.now()}
