# -*- coding: utf-8 -*-
"""Visitas por `/e/<slug>`: una fila por visitante y día (hora de Colombia), sin datos personales.

`visitor_hash` lo calcula la tienda (hash diario); aquí nunca llega la IP. Las repeticiones del
mismo día solo suman `hits`, así el conteo de visitas son visitantes únicos."""
from datetime import datetime

import pytz
from psycopg2.errors import UniqueViolation

from odoo import api, fields, models

SUPLEIN_TZ = "America/Bogota"


def hoy_colombia():
    return datetime.now(pytz.timezone(SUPLEIN_TZ)).date()


class SupleinEmbajadorVisita(models.Model):
    _name = "suplein.embajador.visita"
    _description = "Visita por enlace de embajador"
    _order = "visited_at desc, id desc"
    _rec_name = "ambassador_id"

    ambassador_id = fields.Many2one("suplein.embajador", string="Embajador", required=True, readonly=True,
                                    index=True, ondelete="cascade")
    visited_at = fields.Datetime(string="Primera entrada", required=True, readonly=True,
                                 default=fields.Datetime.now, index=True)
    visit_date = fields.Date(string="Día", required=True, readonly=True, default=lambda self: hoy_colombia())
    landing_path = fields.Char(string="Página de entrada", readonly=True)
    visitor_hash = fields.Char(string="Visitante (anónimo)", required=True, readonly=True)
    hits = fields.Integer(string="Entradas", default=1, readonly=True)
    converted = fields.Boolean(string="Compró", default=False, readonly=True)
    sale_order_id = fields.Many2one("sale.order", string="Pedido", readonly=True, index="btree_not_null",
                                    ondelete="set null")

    _sql_constraints = [
        ("visitante_dia_unique", "UNIQUE(ambassador_id, visitor_hash, visit_date)",
         "La visita de este visitante ya está registrada hoy."),
    ]

    @api.model
    def _suplein_registrar(self, embajador, visitor_hash, landing_path):
        """Registra la visita. Devuelve (visita, True si es la primera del visitante hoy)."""
        hoy = hoy_colombia()
        clave = [("ambassador_id", "=", embajador.id), ("visitor_hash", "=", visitor_hash),
                 ("visit_date", "=", hoy)]
        visita = self.search(clave, limit=1)
        if not visita:
            try:
                with self.env.cr.savepoint():
                    return self.create({"ambassador_id": embajador.id, "visitor_hash": visitor_hash,
                                        "visit_date": hoy, "landing_path": landing_path}), True
            except UniqueViolation:
                # Otra petición simultánea ya la registró; puede no ser visible en esta transacción.
                visita = self.search(clave, limit=1)
        if visita:
            visita.hits += 1
        return visita, False

    @api.model
    def _suplein_convertir(self, embajador, visitor_hash, order):
        """Marca como convertida la última visita sin pedido de ese visitante."""
        visita = self.search([("ambassador_id", "=", embajador.id), ("visitor_hash", "=", visitor_hash),
                              ("converted", "=", False)], limit=1) if visitor_hash else self.browse()
        if visita:
            visita.write({"converted": True, "sale_order_id": order.id})
        return visita
