# -*- coding: utf-8 -*-
"""Pedidos vistos desde la cuenta del cliente (Fase 2A): historial, entrega real y referidos.

El usuario técnico sigue sin ver pedidos manuales (ir.rule «solo pedidos web»). La única lectura
de ventas manuales es `_suplein_ordenes_cliente`: sudo acotado a `search` sobre los pedidos de un
contacto concreto, para uso interno (método privado, no invocable por RPC). Aquí nada escribe en
pedidos ni encola eventos `order.*`.
"""
import logging

from psycopg2 import OperationalError

from odoo import api, models

_logger = logging.getLogger(__name__)

ESTADOS_CONFIRMADOS = ("sale", "done")
ESTADOS_HISTORIAL = ESTADOS_CONFIRMADOS + ("cancel",)
# Estado de seguimiento -> `status` del historial del cliente.
ESTADOS_CLIENTE = {"confirmado": "confirmed", "preparando": "packing", "despachado": "shipped",
                   "entregado": "delivered", "cancelado": "cancelled"}


def _iso(valor):
    """Datetime UTC de Odoo -> ISO 8601 con Z (o None)."""
    return valor.strftime("%Y-%m-%dT%H:%M:%SZ") if valor else None


class SaleOrder(models.Model):
    _inherit = "sale.order"

    # ------------------------------------------------------------------
    # Lectura interna
    # ------------------------------------------------------------------
    @api.model
    def _suplein_ordenes_cliente(self, partner, estados=None, limit=None):
        """Pedidos (web y manuales) de `partner` y sus direcciones, del más reciente al más antiguo.

        sudo indispensable: ni el puente (solo ve pedidos web) ni un vendedor con «solo mis
        documentos» verían todas las compras del cliente. Quien llama solo lee."""
        dominio = [("partner_id", "child_of", partner.ids)]
        if estados:
            dominio.append(("state", "in", list(estados)))
        return self.sudo().search(dominio, order="date_order desc, id desc", limit=limit)

    def _suplein_es_venta_migrada(self):
        """Venta histórica importada de Odoo Online: cerrada, con su referencia original y, por
        diseño de la migración, sin ningún despacho (no pudo marcarse «entregada» en Odoo)."""
        self.ensure_one()
        return bool(self.locked and not self.medusa_order_id and not self.picking_ids
                    and self.client_order_ref and self.client_order_ref == self.name)

    def _suplein_entregado_real(self):
        """True si el cliente ya recibió el pedido: despachos marcados «Entregado» o venta migrada."""
        self.ensure_one()
        return self.state in ESTADOS_CONFIRMADOS and (
            self.suplein_web_status == "entregado" or self._suplein_es_venta_migrada())

    # ------------------------------------------------------------------
    # Historial para /cuenta
    # ------------------------------------------------------------------
    def _suplein_lineas_cliente(self):
        """Productos comprados, sin líneas técnicas (notas, envío, descuento por puntos, anticipos
        ni descuentos globales)."""
        self.ensure_one()
        tecnicos = self._suplein_producto_descuento() | (
            self.env.ref("suplein_medusa_bridge.product_suplein_envio", raise_if_not_found=False)
            or self.env["product.product"])
        return self.order_line.filtered(lambda l: (
            not l.display_type and l.product_id and l.product_id not in tecnicos
            and not l.is_downpayment and l.product_uom_qty > 0 and l.price_total >= 0
            and not ("is_delivery" in l._fields and l.is_delivery)))

    def _suplein_historial_payload(self):
        """Solo datos aptos para el cliente: sin costos, márgenes, vendedor ni notas internas."""
        self.ensure_one()
        entregado = self._suplein_entregado_real()
        status = "delivered" if entregado else ESTADOS_CLIENTE.get(self.suplein_web_status, "confirmed")
        entregas = [f for f in self._suplein_despachos().mapped("suplein_entregado_at") if f]
        items = []
        for line in self._suplein_lineas_cliente():
            product = line.product_id.with_context(
                display_default_code=False, lang=self.company_id.partner_id.lang or None)
            qty = line.product_uom_qty
            items.append({
                "sku": product.default_code or None,
                "name": product.display_name,
                "qty": int(qty) if float(qty).is_integer() else qty,
                "unit_price_cop": round(line.price_total / qty),
            })
        return {
            "order_ref": self.name,
            "medusa_order_id": self.medusa_order_id or None,
            "medusa_display_id": self.medusa_display_id or None,
            "source": "web" if self._suplein_es_pedido_medusa() else "store",
            "date_order": _iso(self.date_order),
            "status": status,
            "total_cop": round(self.amount_total),
            "carrier": self.suplein_web_transportadora or None,
            "tracking_number": self.suplein_web_numero_guia or None,
            "delivered_at": _iso(max(entregas)) if entregado and entregas else None,
            "items": items,
        }

    # ------------------------------------------------------------------
    # Referidos
    # ------------------------------------------------------------------
    def _suplein_referidos_al_entregar(self):
        """Tras un cambio de entrega: acredita al referente la primera compra entregada de su amigo.

        Un fallo nunca impide marcar la entrega, salvo un conflicto de concurrencia: ese se
        propaga para que Odoo reintente la operación completa y no se pierda el premio."""
        pedidos = self.filtered(lambda o: o.state in ESTADOS_CONFIRMADOS and (
            o.partner_id | o.partner_id.commercial_partner_id).suplein_referred_by_id)
        if not pedidos:
            return
        Log = self.env["suplein.medusa.customer.snapshot"]._entorno_puente("suplein.puntos.mision.log")
        if Log is None:
            _logger.error("Puente Medusa: falta el usuario técnico; referidos sin acreditar.")
            return
        # Fuera del try: un error de la entrega no debe confundirse con uno del premio.
        self.env.flush_all()
        for order_id in pedidos.ids:
            try:
                with self.env.cr.savepoint():
                    Log._suplein_acreditar_referido(order_id)
            except OperationalError:
                raise
            except Exception as exc:  # noqa: BLE001 - la entrega manda
                _logger.error("Puente Medusa: referido del pedido id=%s sin acreditar (%s).",
                              order_id, type(exc).__name__)
