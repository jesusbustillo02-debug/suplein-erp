# -*- coding: utf-8 -*-
"""Seguimiento de recompra de suplementos.

`action_sync_from_sales()` solo LEE órdenes confirmadas (ORM, permisos del usuario, sin
sudo) y crea/actualiza registros de este modelo; nunca escribe en sale.order, sale.order.line,
res.partner, product.* ni stock.

Arrastre de servicios: cada seguimiento se enlaza con la compra anterior del mismo cliente y
producto. Si al momento de la nueva compra a esa compra anterior aún le quedaban servicios
(servicios_totales − días transcurridos × tomas diarias > 0), esos servicios se suman a la
nueva compra y la estimación (fin, fecha de contacto) se calcula sobre el total.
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

    # Compra anterior del mismo cliente y producto (por fecha_compra, id). La mantiene
    # _enlazar_compras_previas() al crear, modificar o borrar seguimientos.
    seguimiento_anterior_id = fields.Many2one(
        "suplein.reventa.seguimiento", string="Compra anterior", index=True, readonly=True,
        ondelete="set null", copy=False)
    servicios_comprados = fields.Float(
        string="Servicios comprados", compute="_compute_fechas", store=True, recursive=True,
        digits=(16, 2), help="Unidades compradas × servicios por unidad.")
    servicios_arrastrados = fields.Float(
        string="Servicios restantes de la compra anterior", compute="_compute_fechas", store=True,
        recursive=True, digits=(16, 2),
        help="Servicios que aún le quedaban al cliente de su compra anterior en la fecha de esta "
             "compra (0 si ya se le había acabado).")
    servicios_totales = fields.Float(
        string="Servicios disponibles", compute="_compute_fechas", store=True, recursive=True,
        digits=(16, 2), help="Servicios comprados + servicios restantes de la compra anterior.")
    dias_consumo_estimados = fields.Integer(
        string="Días de consumo estimados", compute="_compute_fechas", store=True, recursive=True)
    fecha_fin_estimada = fields.Date(string="Fin estimado", compute="_compute_fechas", store=True,
                                     recursive=True)
    fecha_contacto_sugerida = fields.Date(string="Contactar el", compute="_compute_fechas",
                                          store=True, recursive=True, index=True)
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
                 "product_id.suplein_daily_servings", "product_id.suplein_reorder_lead_days",
                 "seguimiento_anterior_id", "seguimiento_anterior_id.fecha_compra",
                 "seguimiento_anterior_id.servicios_totales")
    def _compute_fechas(self):
        for rec in self:
            tomas = max(0.1, rec.product_id.suplein_daily_servings or 0.0)
            comprados = (rec.unidades_compradas or 0.0) * (rec.product_id.suplein_servings_effective or 0)
            arrastrados = 0.0
            anterior = rec.seguimiento_anterior_id
            if anterior and anterior.fecha_compra and rec.fecha_compra:
                # Lo que quedaba de la compra anterior (con su propio arrastre) el día de esta compra.
                dias_transcurridos = max(0, (rec.fecha_compra - anterior.fecha_compra).days)
                arrastrados = max(0.0, anterior.servicios_totales - dias_transcurridos * tomas)
            servicios = comprados + arrastrados
            rec.servicios_comprados = comprados
            rec.servicios_arrastrados = arrastrados
            rec.servicios_totales = servicios
            dias = max(1, int(round(servicios / tomas)))
            rec.dias_consumo_estimados = dias
            if rec.fecha_compra:
                rec.fecha_fin_estimada = rec.fecha_compra + timedelta(days=dias)
                rec.fecha_contacto_sugerida = rec.fecha_fin_estimada - timedelta(
                    days=max(0, rec.product_id.suplein_reorder_lead_days or 0))
            else:
                rec.fecha_fin_estimada = rec.fecha_contacto_sugerida = False

    # ------------------------------------------------------------------
    # Cadena de compras (cliente + producto)
    # ------------------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records._enlazar_compras_previas()
        return records

    def write(self, vals):
        claves = {"partner_id", "product_id", "fecha_compra"}
        pares_previos = self._pares() if claves & set(vals) else set()
        res = super().write(vals)
        if pares_previos:
            self._enlazar_compras_previas(pares_previos | self._pares())
        return res

    def unlink(self):
        pares = self._pares()
        res = super().unlink()
        self._enlazar_compras_previas(pares)
        return res

    def _pares(self):
        return {(r.partner_id.id, r.product_id.id) for r in self if r.partner_id and r.product_id}

    @api.model
    def _enlazar_compras_previas(self, pares=None):
        """Enlaza cada seguimiento con la compra inmediatamente anterior del mismo cliente y
        producto (orden fecha_compra, id). Solo escribe cuando el enlace cambia (idempotente)."""
        pares = self._pares() if pares is None else pares
        if not pares:
            return 0
        todos = self.search([("partner_id", "in", list({p for p, _ in pares})),
                             ("product_id", "in", list({q for _, q in pares}))],
                            order="fecha_compra asc, id asc")
        anterior, cambios = {}, 0
        for rec in todos:
            clave = (rec.partner_id.id, rec.product_id.id)
            if clave not in pares:
                continue
            previo = anterior.get(clave, self.browse())
            if rec.seguimiento_anterior_id != previo:
                rec.seguimiento_anterior_id = previo
                cambios += 1
            anterior[clave] = rec
        return cambios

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
        # Autorreparación: garantiza la cadena de compras de todos los seguimientos.
        self.search([])._enlazar_compras_previas()
        recompras = self._detect_recompras()
        self.search([("estado", "in", ESTADOS_ABIERTOS)])._update_estados()
        return {"creados": len(nuevos), "existentes": len(existentes), "recompras": recompras}

    @api.model
    def _detect_recompras(self):
        """Marca como recompra_realizada los seguimientos abiertos que ya tienen una compra
        posterior del mismo cliente y producto: el seguimiento vigente pasa a ser el de la
        última compra, que incluye los servicios que aún quedaban de esta."""
        abiertos = self.search([("estado", "in", ESTADOS_ABIERTOS)])
        recompradas = self.search([("seguimiento_anterior_id", "in", abiertos.ids)]).seguimiento_anterior_id
        recompradas.write({"estado": "recompra_realizada"})
        return len(recompradas)

    @api.model
    def _cron_actualizar_reventa(self):
        self._sync_from_sales()
