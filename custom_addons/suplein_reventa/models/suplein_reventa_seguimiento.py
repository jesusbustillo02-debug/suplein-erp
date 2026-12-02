# -*- coding: utf-8 -*-
"""Seguimiento de recompra de suplementos.

`action_sync_from_sales()` solo LEE órdenes confirmadas (ORM, permisos del usuario, sin
sudo) y crea/actualiza registros de este modelo; nunca escribe en sale.order, sale.order.line,
res.partner, product.* ni stock.
"""
from datetime import timedelta

from odoo import api, fields, models

ESTADOS_ABIERTOS = ("pendiente", "por_vencer")


class SupleinReventaSeguimiento(models.Model):
    _name = "suplein.reventa.seguimiento"
    _description = "Seguimiento de reventa SUPLEIN"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "fecha_contacto_sugerida asc, id desc"

    partner_id = fields.Many2one("res.partner", string="Cliente", required=True, index=True,
                                 tracking=True, ondelete="restrict")
    product_id = fields.Many2one("product.product", string="Producto", required=True, index=True,
                                 ondelete="restrict")
    sale_order_id = fields.Many2one("sale.order", string="Orden de venta", index=True,
                                    ondelete="set null", readonly=True)
    sale_order_line_id = fields.Many2one("sale.order.line", string="Línea de venta", index=True,
                                         ondelete="set null", readonly=True, copy=False)
    company_id = fields.Many2one("res.company", string="Compañía", required=True,
                                 default=lambda self: self.env.company)
    user_id = fields.Many2one("res.users", string="Responsable", tracking=True,
                              default=lambda self: self.env.user)
    fecha_compra = fields.Date(string="Fecha de compra", required=True,
                               default=fields.Date.context_today)
    unidades_compradas = fields.Float(string="Unidades compradas", default=1.0,
                                      digits="Product Unit of Measure")

    servicios_por_unidad = fields.Integer(related="product_id.suplein_servings_effective",
                                          string="Servicios por unidad")
    tomas_diarias = fields.Float(related="product_id.suplein_daily_servings")
    dias_anticipacion = fields.Integer(related="product_id.suplein_reorder_lead_days")

    dias_consumo_estimados = fields.Integer(
        string="Días de consumo estimados", compute="_compute_fechas", store=True)
    fecha_fin_estimada = fields.Date(string="Fin estimado", compute="_compute_fechas", store=True)
    fecha_contacto_sugerida = fields.Date(string="Contactar el", compute="_compute_fechas",
                                          store=True, index=True)
    dias_restantes = fields.Integer(string="Días restantes", compute="_compute_dias_restantes",
                                    help="Días hasta el fin estimado respecto a hoy (negativo = ya se agotó).")
    estado = fields.Selection([
        ("pendiente", "Pendiente"),
        ("por_vencer", "Por vencer"),
        ("contactado", "Contactado"),
        ("recompra_realizada", "Recompra realizada"),
        ("descartado", "Descartado"),
    ], string="Estado", default="pendiente", required=True, tracking=True, index=True)
    notas = fields.Text(string="Notas")

    _sql_constraints = [
        ("sale_order_line_unique", "unique(sale_order_line_id)",
         "Ya existe un seguimiento para esta línea de venta."),
    ]

    @api.depends("partner_id", "product_id", "fecha_compra")
    def _compute_display_name(self):
        for rec in self:
            rec.display_name = " / ".join(filter(None, [
                rec.partner_id.display_name, rec.product_id.default_code or rec.product_id.name]))

    @api.depends("fecha_compra", "unidades_compradas", "product_id.suplein_servings_per_unit_variant",
                 "product_id.product_tmpl_id.suplein_servings_per_unit",
                 "product_id.suplein_daily_servings", "product_id.suplein_reorder_lead_days")
    def _compute_fechas(self):
        for rec in self:
            servicios = (rec.unidades_compradas or 0.0) * (rec.product_id.suplein_servings_effective or 0)
            dias = max(1, int(round(servicios / max(0.1, rec.product_id.suplein_daily_servings or 0.0))))
            rec.dias_consumo_estimados = dias
            if rec.fecha_compra:
                rec.fecha_fin_estimada = rec.fecha_compra + timedelta(days=dias)
                rec.fecha_contacto_sugerida = rec.fecha_fin_estimada - timedelta(
                    days=max(0, rec.product_id.suplein_reorder_lead_days or 0))
            else:
                rec.fecha_fin_estimada = rec.fecha_contacto_sugerida = False

    @api.depends("fecha_fin_estimada")
    def _compute_dias_restantes(self):
        hoy = fields.Date.context_today(self)
        for rec in self:
            rec.dias_restantes = (rec.fecha_fin_estimada - hoy).days if rec.fecha_fin_estimada else 0

    # ------------------------------------------------------------------
    # Acciones de estado
    # ------------------------------------------------------------------
    def action_marcar_contactado(self):
        self.filtered(lambda r: r.estado in ESTADOS_ABIERTOS).write({"estado": "contactado"})
        return True

    def action_marcar_recompra(self):
        self.filtered(lambda r: r.estado != "recompra_realizada").write({"estado": "recompra_realizada"})
        return True

    def action_descartar(self):
        self.write({"estado": "descartado"})
        return True

    def action_reabrir(self):
        self.write({"estado": "pendiente"})
        self._update_estados()
        return True

    def _update_estados(self):
        """pendiente -> por_vencer cuando dias_restantes <= dias_anticipacion."""
        hoy = fields.Date.context_today(self)
        abiertos = self.filtered(lambda r: r.estado in ESTADOS_ABIERTOS and r.fecha_fin_estimada)
        vencen = abiertos.filtered(lambda r: (r.fecha_fin_estimada - hoy).days <= (r.dias_anticipacion or 0))
        (vencen.filtered(lambda r: r.estado == "pendiente")).write({"estado": "por_vencer"})
        (abiertos - vencen).filtered(lambda r: r.estado == "por_vencer").write({"estado": "pendiente"})
        return len(vencen)

    # ------------------------------------------------------------------
    # Sincronización desde ventas (idempotente, solo lectura de ventas)
    # ------------------------------------------------------------------
    @api.model
    def _sale_lines_domain(self):
        return [
            ("order_id.state", "=", "sale"),
            ("order_id.company_id", "=", self.env.company.id),
            ("display_type", "=", False),
            ("product_id.type", "=", "consu"),
            ("product_id.is_storable", "=", True),
            ("product_uom_qty", ">", 0),
        ]

    @api.model
    def action_sync_from_sales(self):
        """Botón: el cliente web ejecuta como acción lo que devuelve, así que se responde
        con una notificación (un dict de conteos provocaría un error en la interfaz)."""
        res = self._sync_from_sales()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "Seguimientos sincronizados",
                "message": "%(creados)s nuevos, %(existentes)s ya existentes, "
                           "%(recompras)s recompras detectadas." % res,
                "type": "success",
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }

    @api.model
    def _sync_from_sales(self):
        lines = self.env["sale.order.line"].search(self._sale_lines_domain())
        existentes = self.search([("sale_order_line_id", "in", lines.ids)])
        ya = set(existentes.mapped("sale_order_line_id").ids)
        vals_list = []
        for line in lines:
            if line.id in ya:
                continue
            order = line.order_id
            vals_list.append({
                "partner_id": order.partner_id.commercial_partner_id.id,
                "product_id": line.product_id.id,
                "sale_order_id": order.id,
                "sale_order_line_id": line.id,
                "company_id": order.company_id.id,
                "user_id": order.user_id.id or self.env.user.id,
                "fecha_compra": fields.Date.context_today(self, order.date_order),
                "unidades_compradas": line.product_uom_qty,
            })
        nuevos = self.create(vals_list) if vals_list else self.browse()
        recompras = self._detect_recompras()
        self.search([("estado", "in", ESTADOS_ABIERTOS)])._update_estados()
        return {"creados": len(nuevos), "existentes": len(existentes), "recompras": recompras}

    @api.model
    def _detect_recompras(self):
        """Marca como recompra_realizada los seguimientos abiertos del mismo cliente y
        producto para los que existe una compra posterior."""
        abiertos = self.search([("estado", "in", ESTADOS_ABIERTOS)])
        todos = self.search([("partner_id", "in", abiertos.partner_id.ids),
                             ("product_id", "in", abiertos.product_id.ids)])
        ultimas = {}
        for rec in todos:
            key = (rec.partner_id.id, rec.product_id.id)
            ultimas[key] = max(ultimas.get(key, rec.fecha_compra), rec.fecha_compra)
        recompradas = abiertos.filtered(
            lambda r: ultimas.get((r.partner_id.id, r.product_id.id), r.fecha_compra) > r.fecha_compra)
        recompradas.write({"estado": "recompra_realizada"})
        return len(recompradas)

    @api.model
    def _cron_actualizar_reventa(self):
        self._sync_from_sales()
