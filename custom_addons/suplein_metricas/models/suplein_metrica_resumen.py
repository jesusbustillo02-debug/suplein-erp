# -*- coding: utf-8 -*-
"""Resumen de métricas comerciales y operativas de SUPLEIN.

`action_refresh_metrics()` solo LEE ventas, clientes, productos y stock con el ORM
(respetando los permisos del usuario, sin sudo ni SQL crudo) y escribe los resultados
únicamente en el propio registro de métricas.
"""
from odoo import api, fields, models


class SupleinMetricaResumen(models.Model):
    _name = "suplein.metrica.resumen"
    _description = "Resumen de métricas SUPLEIN"
    _order = "fecha_calculo desc, id desc"

    name = fields.Char(string="Nombre", required=True, default="Tablero SUPLEIN")
    fecha_calculo = fields.Datetime(string="Última actualización", readonly=True)
    company_id = fields.Many2one("res.company", string="Compañía", required=True,
                                 default=lambda self: self.env.company)
    currency_id = fields.Many2one(related="company_id.currency_id", string="Moneda")
    ubicacion_id = fields.Many2one(
        "stock.location", string="Ubicación de stock", required=True,
        domain="[('usage', '=', 'internal')]",
        default=lambda self: self._default_ubicacion(),
        help="Se suman sus existencias y las de sus sububicaciones (por defecto BQ/Existencias).")

    # Ventas
    ingresos_confirmados = fields.Monetary(string="Ingresos confirmados", readonly=True)
    ordenes_confirmadas = fields.Integer(string="Órdenes confirmadas", readonly=True)
    ordenes_borrador = fields.Integer(string="Órdenes en borrador", readonly=True)
    ordenes_canceladas = fields.Integer(string="Órdenes canceladas", readonly=True)
    ordenes_totales = fields.Integer(string="Órdenes totales", readonly=True)
    ticket_promedio = fields.Monetary(string="Ticket promedio", readonly=True)
    unidades_vendidas = fields.Float(string="Unidades vendidas", readonly=True,
                                     digits="Product Unit of Measure")

    # Clientes
    clientes_total = fields.Integer(string="Clientes registrados", readonly=True)
    clientes_con_telefono = fields.Integer(string="Clientes con teléfono +57", readonly=True)
    clientes_con_direccion = fields.Integer(string="Clientes con dirección o ciudad", readonly=True)

    # Inventario
    unidades_stock = fields.Float(string="Unidades en stock", readonly=True,
                                  digits="Product Unit of Measure")
    valor_inventario = fields.Monetary(string="Valoración de inventario", readonly=True,
                                       help="Suma de cantidad × costo (standard_price) en la ubicación.")
    variantes_con_stock = fields.Integer(string="Variantes con stock", readonly=True)

    @api.model
    def _default_ubicacion(self):
        wh = self.env["stock.warehouse"].search(
            [("code", "=", "BQ"), ("company_id", "=", self.env.company.id)], limit=1)
        if not wh:
            wh = self.env["stock.warehouse"].search([("company_id", "=", self.env.company.id)], limit=1)
        return wh.lot_stock_id

    # ------------------------------------------------------------------
    # Cálculo (solo lectura de los datos de origen)
    # ------------------------------------------------------------------
    def _compute_ventas(self):
        self.ensure_one()
        SaleOrder = self.env["sale.order"]
        base = [("company_id", "=", self.company_id.id)]
        conteo = dict(SaleOrder._read_group(base, ["state"], ["__count"]))
        confirmadas = SaleOrder._read_group(base + [("state", "=", "sale")], [], ["amount_total:sum"])
        ingresos = confirmadas[0][0] or 0.0
        n_conf = conteo.get("sale", 0)
        unidades = self.env["sale.order.line"]._read_group(
            [("order_id.company_id", "=", self.company_id.id), ("order_id.state", "=", "sale"),
             ("display_type", "=", False)], [], ["product_uom_qty:sum"])[0][0] or 0.0
        return {
            "ingresos_confirmados": ingresos,
            "ordenes_confirmadas": n_conf,
            "ordenes_borrador": conteo.get("draft", 0) + conteo.get("sent", 0),
            "ordenes_canceladas": conteo.get("cancel", 0),
            "ordenes_totales": sum(conteo.values()),
            "ticket_promedio": ingresos / n_conf if n_conf else 0.0,
            "unidades_vendidas": unidades,
        }

    def _compute_clientes(self):
        self.ensure_one()
        Partner = self.env["res.partner"]
        base = [("customer_rank", ">", 0), ("company_id", "in", [self.company_id.id, False])]
        return {
            "clientes_total": Partner.search_count(base),
            "clientes_con_telefono": Partner.search_count(
                base + ["|", ("mobile", "=like", "+57 %"), ("phone", "=like", "+57 %")]),
            "clientes_con_direccion": Partner.search_count(
                base + ["|", ("street", "!=", False), ("city", "!=", False)]),
        }

    def _compute_inventario(self):
        self.ensure_one()
        quants = self.env["stock.quant"].search([
            ("location_id", "child_of", self.ubicacion_id.id),
            ("company_id", "=", self.company_id.id),
            ("product_id.is_storable", "=", True),
        ])
        positivos = quants.filtered(lambda q: q.quantity > 0)
        return {
            "unidades_stock": sum(quants.mapped("quantity")),
            "valor_inventario": sum(q.quantity * q.product_id.standard_price for q in quants),
            "variantes_con_stock": len(positivos.product_id),
        }

    def action_refresh_metrics(self):
        for rec in self:
            vals = {"fecha_calculo": fields.Datetime.now()}
            vals.update(rec._compute_ventas())
            vals.update(rec._compute_clientes())
            vals.update(rec._compute_inventario())
            rec.write(vals)
        return True
