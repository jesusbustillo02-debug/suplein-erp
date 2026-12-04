# -*- coding: utf-8 -*-
"""Bitácora de activaciones de Suplein Premium por orden de venta.

- Una activación **vigente** por orden (índice único parcial `WHERE revertida IS NOT TRUE`):
  confirmar dos veces la misma orden nunca extiende la membresía dos veces.
- Cancelar la orden marca su activación como revertida y **recalcula** la vigencia del cliente
  reproduciendo, por fecha de compra, las activaciones que siguen vigentes a partir del estado
  previo a la primera. Así cancelar una compra antigua con extensiones posteriores deja
  exactamente la vigencia que pagan las compras restantes. Si la orden se vuelve a confirmar,
  se registra una activación nueva.
- Guarda la vigencia anterior y la nueva para auditoría. La escribe el usuario técnico del puente;
  de una activación solo puede cambiar la marca de revertida (una vez) y nadie la borra.
"""
from dateutil.relativedelta import relativedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError
from odoo.tools.sql import index_exists

from .res_partner import hoy_colombia

SKU_PREMIUM = "SUPLEIN-PREMIUM-ANUAL"
ORDEN_VIGENTE_UNIQUE_INDEX = "suplein_premium_activacion_orden_vigente_uniq"
CAMPOS_REVERSION = {"revertida", "revertida_at"}


def aplicar_compra(desde, hasta, fecha, anios):
    """Vigencia resultante de comprar `anios` años de Premium en `fecha`.

    Sin membresía vigente en esa fecha: de `fecha` a `fecha + anios`. Vigente: se conserva `desde`
    y se suma a `hasta`. Devuelve (desde, hasta, tipo)."""
    vigente = bool(hasta) and hasta >= fecha and (not desde or desde <= fecha)
    if vigente:
        return desde or fecha, hasta + relativedelta(years=anios), "extension"
    return fecha, fecha + relativedelta(years=anios), "activacion"


class SupleinPremiumActivacion(models.Model):
    _name = "suplein.premium.activacion"
    _description = "Activación / extensión de Suplein Premium por orden de venta"
    _order = "id desc"
    _rec_name = "sale_order_id"

    partner_id = fields.Many2one("res.partner", string="Cliente", required=True, readonly=True,
                                 index=True, ondelete="restrict")
    sale_order_id = fields.Many2one("sale.order", string="Orden de venta", required=True, readonly=True,
                                    index=True, ondelete="restrict")
    fecha = fields.Date(string="Fecha de compra", required=True, readonly=True,
                        default=lambda self: hoy_colombia(),
                        help="Día (hora de Colombia) en que se confirmó la orden.")
    anios = fields.Integer(string="Años", required=True, readonly=True, default=1)
    tipo = fields.Selection([("activacion", "Activación"), ("extension", "Extensión")],
                            string="Tipo", required=True, readonly=True)
    premium_anterior = fields.Boolean(string="Premium antes", readonly=True,
                                      help="Nivel Premium del cliente antes de esta compra.")
    desde_anterior = fields.Date(string="Desde (anterior)", readonly=True)
    hasta_anterior = fields.Date(string="Hasta (anterior)", readonly=True)
    desde_nuevo = fields.Date(string="Desde (nuevo)", required=True, readonly=True)
    hasta_nuevo = fields.Date(string="Hasta (nuevo)", required=True, readonly=True)
    revertida = fields.Boolean(string="Revertida", readonly=True, default=False, index=True,
                               help="La orden se canceló: esta compra ya no cuenta para la vigencia.")
    revertida_at = fields.Datetime(string="Revertida el", readonly=True)

    _sql_constraints = [
        ("anios_positivos", "CHECK(anios > 0)", "Los años de membresía deben ser positivos."),
    ]

    def init(self):
        super().init()
        # La restricción anterior (una activación por orden, revertida o no) se sustituye por un
        # índice parcial que permite reactivar una orden cancelada y vuelta a confirmar. SQL estático.
        self.env.cr.execute("""
            ALTER TABLE suplein_premium_activacion
                DROP CONSTRAINT IF EXISTS suplein_premium_activacion_sale_order_unique
        """)
        if not index_exists(self.env.cr, ORDEN_VIGENTE_UNIQUE_INDEX):
            self.env.cr.execute("""
                CREATE UNIQUE INDEX suplein_premium_activacion_orden_vigente_uniq
                    ON suplein_premium_activacion (sale_order_id)
                 WHERE revertida IS NOT TRUE
            """)

    def write(self, vals):
        # Bitácora inmutable: solo se marca como revertida, una vez.
        if set(vals) - CAMPOS_REVERSION or (
                "revertida" in vals and not vals["revertida"] and any(self.mapped("revertida"))):
            raise AccessError(_("Las activaciones de Suplein Premium no se modifican."))
        return super().write(vals)

    # ------------------------------------------------------------------
    @api.model
    def _registrar(self, order_id, partner_id, anios, hoy=None):
        """Activa o extiende la membresía del cliente comercial. Idempotente por orden."""
        if self.search_count([("sale_order_id", "=", order_id), ("revertida", "=", False)]):
            return self.browse()
        hoy = hoy or hoy_colombia()
        partner = self.env["res.partner"].browse(partner_id)
        desde, hasta = partner.suplein_premium_desde, partner.suplein_premium_hasta
        nuevo_desde, nuevo_hasta, tipo = aplicar_compra(desde, hasta, hoy, anios)
        registro = self.create({
            "partner_id": partner.id, "sale_order_id": order_id, "fecha": hoy, "anios": anios,
            "tipo": tipo, "premium_anterior": partner.suplein_es_premium,
            "desde_anterior": desde, "hasta_anterior": hasta,
            "desde_nuevo": nuevo_desde, "hasta_nuevo": nuevo_hasta,
        })
        partner._suplein_premium_escribir_vigencia(
            {"suplein_premium_desde": nuevo_desde, "suplein_premium_hasta": nuevo_hasta})
        return registro

    @api.model
    def _revertir_por_ordenes(self, order_ids):
        """Revierte (una sola vez) las activaciones de órdenes canceladas y recalcula la vigencia."""
        activas = self.search([("sale_order_id", "in", list(order_ids)), ("revertida", "=", False)])
        if not activas:
            return self.browse()
        activas.write({"revertida": True, "revertida_at": fields.Datetime.now()})
        for partner in activas.partner_id:
            self._recalcular_vigencia(partner)
        return activas

    @api.model
    def _recalcular_vigencia(self, partner):
        """Vigencia = estado previo a la primera activación + compras no revertidas, en orden."""
        historial = self.search([("partner_id", "=", partner.id)], order="id asc")
        if not historial:
            return
        base = historial[0]
        desde, hasta = base.desde_anterior, base.hasta_anterior
        for act in historial.filtered(lambda a: not a.revertida):
            desde, hasta, _tipo = aplicar_compra(desde, hasta, act.fecha, act.anios)
        vals = {"suplein_premium_desde": desde or False, "suplein_premium_hasta": hasta or False}
        if not desde and not hasta:
            # Sin fechas, el nivel vuelve a su valor manual previo (p. ej. un Premium de cortesía).
            vals["suplein_es_premium"] = base.premium_anterior
        partner._suplein_premium_escribir_vigencia(vals)
