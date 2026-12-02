# -*- coding: utf-8 -*-
"""18.0.1.4.0: el cron (noupdate) ahora también envía los avisos SMS; se actualiza su nombre.
El modo simulación de LabsMobile queda activo salvo que se configure explícitamente en "0"."""
from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    cron = env.ref("suplein_reventa.ir_cron_suplein_reventa_actualizar", raise_if_not_found=False)
    if cron:
        cron.name = "SUPLEIN: recalcular alertas de reventa y enviar avisos SMS (15/7/0 días)"
    icp = env["ir.config_parameter"]
    if not icp.get_param("suplein_reventa.labsmobile_dry_run"):
        icp.set_param("suplein_reventa.labsmobile_dry_run", "1")
