# -*- coding: utf-8 -*-
"""18.0.1.2.0: enlaza los seguimientos existentes con su compra anterior (arrastre de
servicios), recalcula fechas y reajusta estados. Solo escribe en suplein.reventa.seguimiento."""
from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    Seg = env["suplein.reventa.seguimiento"]
    Seg.search([])._enlazar_compras_previas()
    Seg._detect_recompras()
    Seg.search([("estado", "in", ("pendiente", "por_vencer"))])._update_estados()
