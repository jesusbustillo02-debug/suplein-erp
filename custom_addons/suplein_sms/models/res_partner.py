# -*- coding: utf-8 -*-
from odoo import _, fields, models
from odoo.exceptions import AccessError


class ResPartner(models.Model):
    _inherit = "res.partner"

    suplein_sms_opt_out = fields.Boolean(
        string="No recibir SMS promocionales", default=False, copy=False, tracking=True)

    def _suplein_sms_msisdn(self):
        """Móvil colombiano normalizado (573XXXXXXXXX) o None."""
        self.ensure_one()
        svc = self.env["suplein.labsmobile.service"]
        return svc.normalize_phone_co(self.mobile) or svc.normalize_phone_co(self.phone)

    def _suplein_sms_bloqueado(self):
        self.ensure_one()
        return bool(self.suplein_sms_opt_out or self.commercial_partner_id.suplein_sms_opt_out
                    or ("phone_sanitized_blacklisted" in self._fields and self.phone_sanitized_blacklisted))

    def action_suplein_sms_wizard(self):
        self.ensure_one()
        if not self.env.user.has_group("sales_team.group_sale_salesman"):
            raise AccessError(_("No tiene permiso para enviar SMS."))
        return {
            "type": "ir.actions.act_window",
            "name": _("Enviar SMS"),
            "res_model": "suplein.sms.send.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_partner_id": self.id},
        }
