# -*- coding: utf-8 -*-
"""18.0.1.3.0: deja un "Número de servicios" coherente en los productos existentes
(30 en almacenables sin valor, 0 en servicios y no almacenables) y recalcula fechas, avisos
y alertas de los seguimientos. Solo escribe campos suplein_* de producto y
suplein.reventa.seguimiento; no toca precios, lotes ni inventario."""
from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {"active_test": False})
    Tmpl = env["product.template"]
    Tmpl.search([("type", "=", "consu"), ("is_storable", "=", True),
                 ("suplein_servings_per_unit", "<=", 0)]).write({"suplein_servings_per_unit": 30})
    sin_seguimiento = Tmpl.search(["|", ("type", "!=", "consu"), ("is_storable", "=", False),
                                   ("suplein_servings_per_unit", "!=", 0)])
    sin_seguimiento.write({"suplein_servings_per_unit": 0})
    env["product.product"].search([("product_tmpl_id", "in", sin_seguimiento.ids),
                                   ("suplein_servings_per_unit_variant", "!=", 0)]).write(
        {"suplein_servings_per_unit_variant": 0})

    Seg = env["suplein.reventa.seguimiento"]
    todos = Seg.search([])
    for fname in ("servicios_comprados", "servicios_arrastrados", "servicios_totales",
                  "dias_consumo_estimados", "fecha_fin_estimada", "fecha_aviso_15d",
                  "fecha_aviso_7d", "fecha_aviso_0d"):
        env.add_to_compute(Seg._fields[fname], todos)
    todos.flush_recordset()
    todos.filtered(lambda r: r.estado in ("pendiente", "por_vencer"))._update_estados()
    todos._refrescar_alertas()

    # El cron es noupdate: se renombra aquí porque ya no sincroniza ventas, solo recalcula.
    cron = env.ref("suplein_reventa.ir_cron_suplein_reventa_actualizar", raise_if_not_found=False)
    if cron:
        cron.name = "SUPLEIN: recalcular días restantes, alertas y estado de reventa"
