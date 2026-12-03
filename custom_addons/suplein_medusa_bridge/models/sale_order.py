# -*- coding: utf-8 -*-
"""Pedidos web de Medusa en Odoo (Fase 4) y ciclo de vida de Suplein Premium (Fase 3).

Regla de oro (CLAUDE.md §3.1, decisión 4): **solo** los pedidos que nacieron en Medusa
(`medusa_order_id` informado) pueden generar eventos de pedido hacia Medusa. Todo envío saliente
relacionado con órdenes pasa por `_suplein_medusa_notificar_estado`, que filtra con el helper
único `_suplein_es_pedido_medusa`. Además, una regla de registro limita al usuario técnico a leer
y escribir solo pedidos con `medusa_order_id`, y la cola de salida rechaza eventos `order.*` sin
ese id. Los pedidos manuales (WhatsApp / mostrador) jamás salen hacia Medusa.
"""
import logging

from odoo import Command, _, api, fields, models
from odoo.tools import float_compare
from odoo.tools.sql import index_exists

from ..order_payload import TOLERANCIA_COP
from .suplein_premium_activacion import SKU_PREMIUM

_logger = logging.getLogger(__name__)

MEDUSA_ORDER_UNIQUE_INDEX = "suplein_sale_order_medusa_order_id_uniq"
EVENT_TYPE_ESTADO_PEDIDO = "order.status.updated"
SKU_ENVIO = "SUPLEIN-ENVIO"
ENVIO_XMLID = "suplein_medusa_bridge.product_suplein_envio"
TEAM_WEB_XMLID = "suplein_medusa_bridge.crm_team_web"


class ErrorPedido(Exception):
    """El pedido no se puede crear (p. ej. SKU inexistente). Mensaje sin datos personales."""


class SaleOrder(models.Model):
    _inherit = "sale.order"

    medusa_order_id = fields.Char(string="ID de pedido en Medusa", copy=False, readonly=True, index=True,
                                  help="Solo los pedidos con este id nacieron en la tienda web y "
                                       "pueden informar su estado a Medusa.")
    medusa_display_id = fields.Char(string="N.º de pedido web", copy=False, readonly=True)
    medusa_coupon_code = fields.Char(string="Cupón web", copy=False, readonly=True)
    medusa_payment_ref = fields.Char(string="Referencia de pago", copy=False, readonly=True,
                                     help="Referencia del pago en Bold u otra pasarela.")

    def init(self):
        super().init()
        if not index_exists(self.env.cr, MEDUSA_ORDER_UNIQUE_INDEX):
            # SQL estático: un pedido de Medusa crea como máximo una orden en Odoo.
            self.env.cr.execute("""
                CREATE UNIQUE INDEX suplein_sale_order_medusa_order_id_uniq
                    ON sale_order (medusa_order_id)
                 WHERE medusa_order_id IS NOT NULL AND medusa_order_id != ''
            """)

    # ------------------------------------------------------------------
    # Regla de oro: helper único de aislamiento
    # ------------------------------------------------------------------
    def _suplein_es_pedido_medusa(self):
        """True solo si el pedido nació en Medusa. Único criterio para cualquier salida de pedidos."""
        self.ensure_one()
        return bool(self.medusa_order_id)

    def _suplein_medusa_notificar_estado(self, estado):
        """Encola `order.status.updated` para los pedidos web de `self` (los manuales se descartan
        aquí, sin excepción). Corre como el usuario técnico y nunca bloquea la operación."""
        web = self.filtered(lambda o: o._suplein_es_pedido_medusa())
        if not web:
            return 0
        Snapshot = self.env["suplein.medusa.customer.snapshot"]
        Outbox = Snapshot._entorno_puente("suplein.medusa.outbox")
        if Outbox is None:
            return 0
        datos = [(o.medusa_order_id, o.name) for o in web]
        try:
            with self.env.cr.savepoint():
                for medusa_id, nombre in datos:
                    prefijo = "order:%s:%s:" % (medusa_id, estado)
                    previos = Outbox.search_count([("dedupe_key", "=like", prefijo + "%")])
                    Outbox._encolar(EVENT_TYPE_ESTADO_PEDIDO, "%s%s" % (prefijo, previos + 1), {
                        "medusa_order_id": medusa_id, "odoo_order": nombre, "status": estado})
        except Exception as exc:  # noqa: BLE001 - jamás bloquea confirmar/cancelar/entregar
            _logger.warning("Puente Medusa: no se pudo encolar el estado de pedido (%s).", type(exc).__name__)
            return 0
        return len(datos)

    # ------------------------------------------------------------------
    # Confirmación / cancelación
    # ------------------------------------------------------------------
    def _action_confirm(self):
        # Antes de registrar los puntos de la compra: quien compra Premium ya gana con el
        # multiplicador Premium en esa misma orden. No escribe en la orden ni en sus líneas.
        self._suplein_premium_activar()
        res = super()._action_confirm()
        self._suplein_medusa_notificar_estado("confirmed")
        return res

    def _suplein_premium_activar(self):
        producto = self.env["product.product"].with_context(active_test=False).search(
            [("default_code", "=", SKU_PREMIUM)], limit=1)
        if not producto:
            return
        pendientes = []
        for order in self:
            cantidad = sum(order.order_line.filtered(lambda l: l.product_id == producto).mapped("product_uom_qty"))
            anios = int(cantidad)
            if anios > 0:
                pendientes.append((order.id, order.partner_id.commercial_partner_id.id, anios))
        if not pendientes:
            return
        # La vigencia la escribe el usuario técnico (permiso de escritura sobre contactos y la
        # bitácora); el vendedor no necesita derechos de edición de contactos ni sudo.
        Activacion = self.env["suplein.medusa.customer.snapshot"]._entorno_puente(
            "suplein.premium.activacion")
        if Activacion is None:
            _logger.error("Puente Medusa: falta el usuario técnico; no se activó Suplein Premium.")
            return
        for order_id, partner_id, anios in pendientes:
            Activacion._registrar(order_id, partner_id, anios)

    def _action_cancel(self):
        # Después de que suplein_puntos anule los puntos: la compra Premium cancelada deja de contar
        # y la vigencia se recalcula con las compras restantes. No escribe en la orden.
        res = super()._action_cancel()
        canceladas = self.filtered(lambda o: o.state == "cancel")
        if canceladas:
            Activacion = self.env["suplein.medusa.customer.snapshot"]._entorno_puente(
                "suplein.premium.activacion")
            if Activacion is None:
                _logger.error("Puente Medusa: falta el usuario técnico; no se revirtió Suplein Premium.")
            else:
                Activacion._revertir_por_ordenes(canceladas.ids)
            canceladas._suplein_medusa_notificar_estado("cancelled")
        return res

    # ------------------------------------------------------------------
    # Ingesta de pedidos web (corre como el usuario técnico)
    # ------------------------------------------------------------------
    @api.model
    def _suplein_impuestos_precio_final(self, taxes, cache=None):
        """Impuestos que no inflan el precio final cobrado en Medusa.

        Un impuesto con precio incluido se conserva. Uno excluido (p. ej. «19% IVA») se reemplaza
        por su gemelo con precio incluido (mismo tipo e importe) si existe en la compañía; si no,
        la línea queda sin ese impuesto («línea sin recargo»). Nunca se suma IVA encima."""
        cache = {} if cache is None else cache
        res = self.env["account.tax"]
        for tax in taxes:
            if tax.price_include:
                res |= tax
                continue
            if tax.id not in cache:
                cache[tax.id] = self.env["account.tax"].search([
                    ("company_id", "=", tax.company_id.id), ("type_tax_use", "=", tax.type_tax_use),
                    ("amount_type", "=", tax.amount_type), ("amount", "=", tax.amount), ("id", "!=", tax.id),
                ]).filtered("price_include")[:1]
            res |= cache[tax.id]
        return res

    @api.model
    def _suplein_medusa_crear_pedido(self, pedido, partner):
        """Crea y confirma la orden de un pedido web ya validado. Todo o nada: cualquier problema
        lanza ErrorPedido y la transacción del evento se revierte (no quedan pedidos parciales)."""
        company = self.env.company
        warehouse = self.env["stock.warehouse"].search(
            [("code", "=", "BQ"), ("company_id", "=", company.id)], limit=1)
        team = self.env.ref(TEAM_WEB_XMLID, raise_if_not_found=False)
        envio = self.env.ref(ENVIO_XMLID, raise_if_not_found=False)
        if not warehouse or not team or not envio:
            raise ErrorPedido("Falta la bodega BQ, el equipo Web o el producto SUPLEIN-ENVIO.")

        skus = sorted({item["sku"] for item in pedido["items"]})
        productos = {p.default_code: p for p in self.env["product.product"].search(
            [("default_code", "in", skus), ("sale_ok", "=", True)])}
        faltantes = [sku for sku in skus if sku not in productos]
        if faltantes:
            raise ErrorPedido("SKU inexistente o no vendible: %s" % ", ".join(faltantes[:10]))

        cache = {}
        lineas = []
        for item in pedido["items"]:
            product = productos[item["sku"]]
            taxes = product.taxes_id.filtered(lambda t: t.company_id == company)
            lineas.append(Command.create({
                "product_id": product.id,
                "product_uom_qty": item["quantity"],
                "price_unit": item["unit_price"],
                "discount": 0.0,
                "tax_id": [Command.set(self._suplein_impuestos_precio_final(taxes, cache).ids)],
            }))
        if pedido["shipping_total"] > 0:
            lineas.append(Command.create({
                "product_id": envio.id, "product_uom_qty": 1, "price_unit": pedido["shipping_total"],
                "discount": 0.0, "tax_id": [Command.clear()],
            }))

        display = pedido["display_id"]
        order = self.create({
            "partner_id": partner.id,
            "company_id": company.id,
            "warehouse_id": warehouse.id,
            "team_id": team.id,
            "medusa_order_id": pedido["medusa_order_id"],
            "medusa_display_id": display or False,
            "medusa_coupon_code": pedido["coupon_code"] or False,
            "medusa_payment_ref": pedido["payment_ref"] or False,
            "client_order_ref": ("Web #%s" % display) if display else False,
            "origin": "Medusa",
            "order_line": lineas,
        })
        if float_compare(abs(order.amount_total - pedido["total"]), TOLERANCIA_COP,
                         precision_rounding=order.currency_id.rounding) > 0:
            raise ErrorPedido(_("El total de la orden (%(odoo)s) no coincide con lo cobrado en Medusa "
                                "(%(medusa)s).", odoo=order.amount_total, medusa=pedido["total"]))
        order.action_confirm()
        if order.state != "sale":
            raise ErrorPedido("La orden no quedó confirmada.")
        # Las reservas de la entrega en BQ cambian el disponible web de esos SKUs.
        self.env["suplein.medusa.catalog.snapshot"]._sincronizar_desde_inventario(
            order.order_line.product_id.filtered(lambda p: p.product_tmpl_id.suplein_publicar_web).ids)
        return order
