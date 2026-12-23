# -*- coding: utf-8 -*-
"""Pedidos web de Medusa en Odoo (Fase 4) y ciclo de vida de Suplein Premium (Fase 3).

Regla de oro (CLAUDE.md §3.1, decisión 4): **solo** los pedidos que nacieron en Medusa
(`medusa_order_id` informado) pueden generar eventos de pedido hacia Medusa. Todo envío saliente
relacionado con órdenes pasa por `_suplein_medusa_sincronizar_estado`, que filtra con el helper
único `_suplein_es_pedido_medusa`. Además, una regla de registro limita al usuario técnico a leer
y escribir solo pedidos con `medusa_order_id`, y la cola de salida rechaza eventos `order.*` sin
ese id. Los pedidos manuales (WhatsApp / mostrador) jamás salen hacia Medusa.
"""
import json
import logging

from odoo import Command, _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import float_compare
from odoo.tools.sql import index_exists

from ..order_payload import PAGO_CAPTURADO, PAGO_PENDIENTE, TOLERANCIA_COP, total_productos
from .suplein_medusa_evento import RevisionManual
from .suplein_premium_activacion import SKU_PREMIUM

_logger = logging.getLogger(__name__)


def formato_cop(valor):
    """12000 -> «$12.000» (separador de miles colombiano)."""
    return "$" + "{:,.0f}".format(valor).replace(",", ".")

MEDUSA_ORDER_UNIQUE_INDEX = "suplein_sale_order_medusa_order_id_uniq"
EVENT_TYPE_ESTADO_PEDIDO = "order.status.updated"
TEAM_WEB_XMLID = "suplein_medusa_bridge.crm_team_web"
# Vendedor de los pedidos web: así aparecen con el filtro por defecto «Mis pedidos» de Ventas.
VENDEDOR_WEB_XMLID = "base.user_admin"
ESTADOS_WEB = [("recibido", "Recibido"), ("confirmado", "Confirmado"), ("preparando", "Preparando"),
               ("despachado", "Despachado"), ("entregado", "Entregado"), ("cancelado", "Cancelado")]
# Estado de la casilla de seguimiento -> valor de `status` en `order.status.updated`.
ESTADOS_API = {"recibido": "received", "confirmado": "confirmed", "preparando": "preparing",
               "despachado": "shipped", "entregado": "delivered", "cancelado": "cancelled"}
# Un evento nuevo solo si cambia algo de esto (updated_at y revision no cuentan).
CAMPOS_COMPARADOS = ("status", "carrier", "tracking_number", "delivered_at", "odoo_order")


def _iso(valor):
    """Datetime UTC de Odoo -> ISO 8601 con Z (o None)."""
    return valor.strftime("%Y-%m-%dT%H:%M:%SZ") if valor else None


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
    # Sin valor por defecto: los pedidos existentes (manuales e históricos) no se reescriben.
    medusa_payment_status = fields.Selection(
        [(PAGO_PENDIENTE, "Pendiente por confirmar pago"), (PAGO_CAPTURADO, "Pago confirmado")],
        string="Estado del pago web", copy=False, readonly=True, index=True, tracking=True,
        help="Pendiente: el pedido web llegó sin pago capturado y queda en cotización hasta que Medusa "
             "informe el pago o alguien confirme la orden en Ventas tras verificarlo.")
    suplein_web_status = fields.Selection(
        ESTADOS_WEB, string="Estado de seguimiento web", compute="_compute_suplein_web_status",
        help="Lo que ve el cliente en la casilla de seguimiento de la tienda web.")
    suplein_web_transportadora = fields.Char(string="Transportadora", compute="_compute_suplein_web_status")
    suplein_web_numero_guia = fields.Char(string="Número de guía", compute="_compute_suplein_web_status")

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

    # ------------------------------------------------------------------
    # Estado de seguimiento web (Fase 5). No almacenado: no reescribe pedidos históricos.
    # ------------------------------------------------------------------
    def _suplein_despachos(self):
        """Salidas del pedido que cuentan para el seguimiento (sin las canceladas)."""
        self.ensure_one()
        return self.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing" and p.state != "cancel").sorted("id")

    @api.depends("state", "picking_ids.state", "picking_ids.suplein_entregado",
                 "picking_ids.suplein_transportadora", "picking_ids.suplein_numero_guia")
    def _compute_suplein_web_status(self):
        for order in self:
            despachos = order._suplein_despachos() if order.id else self.env["stock.picking"]
            if order.state == "cancel":
                estado = "cancelado"
            elif order.state != "sale":
                estado = "recibido"
            elif despachos and all(p.state == "done" for p in despachos):
                estado = "entregado" if all(despachos.mapped("suplein_entregado")) else "despachado"
            elif any(p.state in ("assigned", "done") for p in despachos):
                estado = "preparando"
            else:
                estado = "confirmado"
            con_guia = despachos.filtered(lambda p: p.suplein_transportadora or p.suplein_numero_guia)[-1:]
            order.suplein_web_status = estado
            order.suplein_web_transportadora = con_guia.suplein_transportadora or False
            order.suplein_web_numero_guia = con_guia.suplein_numero_guia or False

    def _suplein_medusa_estado_payload(self):
        """Payload de `order.status.updated` (sin datos personales del cliente)."""
        self.ensure_one()
        entregas = self._suplein_despachos().mapped("suplein_entregado_at")
        entregado_at = max(entregas) if entregas and self.suplein_web_status == "entregado" else False
        return {
            "medusa_order_id": self.medusa_order_id,
            "odoo_order": self.name,
            "status": ESTADOS_API[self.suplein_web_status],
            "carrier": self.suplein_web_transportadora or None,
            "tracking_number": self.suplein_web_numero_guia or None,
            "delivered_at": _iso(entregado_at),
        }

    # ------------------------------------------------------------------
    # Salida hacia Medusa: única vía para eventos de pedido
    # ------------------------------------------------------------------
    def _suplein_medusa_sincronizar_estado(self):
        """Encola `order.status.updated` si cambió el estado, la transportadora, la guía o la fecha
        de entrega de algún pedido **web** de `self`. Los pedidos manuales se descartan aquí con el
        helper único, sin excepción. Corre como el usuario técnico y nunca bloquea la operación.

        :returns: número de eventos encolados.
        """
        web_ids = self.filtered(lambda o: o.id and o._suplein_es_pedido_medusa()).ids
        if not web_ids:
            return 0
        Outbox = self.env["suplein.medusa.customer.snapshot"]._entorno_puente("suplein.medusa.outbox")
        if Outbox is None:
            return 0
        encolados = 0
        try:
            with self.env.cr.savepoint():
                for order in Outbox.env["sale.order"].browse(web_ids):
                    if order._suplein_medusa_encolar_si_cambio(Outbox):
                        encolados += 1
        except Exception as exc:  # noqa: BLE001 - jamás bloquea confirmar/cancelar/entregar
            _logger.warning("Puente Medusa: no se pudo encolar el estado de pedido (%s).", type(exc).__name__)
            return 0
        return encolados

    def _suplein_medusa_encolar_si_cambio(self, Outbox):
        self.ensure_one()
        payload = self._suplein_medusa_estado_payload()
        prefijo = "order:%s:r" % self.medusa_order_id
        anteriores = Outbox.search([("event_type", "=", EVENT_TYPE_ESTADO_PEDIDO),
                                    ("dedupe_key", "=like", prefijo + "%")], order="id desc")
        if anteriores:
            ultimo = json.loads(anteriores[0].payload_json)
            if all(ultimo.get(k) == payload[k] for k in CAMPOS_COMPARADOS):
                return False
        revision = len(anteriores) + 1
        payload.update({"revision": revision, "updated_at": _iso(fields.Datetime.now())})
        evento = Outbox._encolar(EVENT_TYPE_ESTADO_PEDIDO, "%s%s:%s" % (prefijo, revision, payload["status"]),
                                 payload)
        # Medusa solo necesita la última foto del pedido: las revisiones aún no enviadas caducan.
        obsoletos = anteriores.filtered(lambda e: e.state in ("pendiente", "error") and e != evento)
        if obsoletos:
            obsoletos.write({"state": "descartado", "next_retry_at": False,
                             "last_error": "Reemplazado por la revisión %s" % revision})
        return True

    @api.model
    def _cron_suplein_estado_pedidos_web(self):
        """Cuadre periódico: pedidos web abiertos cuyo estado cambió por una vía sin disparador
        (p. ej. una reserva hecha por el planificador). Corre como el usuario técnico."""
        Order = self.env["suplein.medusa.customer.snapshot"]._entorno_puente("sale.order")
        if Order is None:
            return 0
        abiertos = Order.search([("medusa_order_id", "!=", False), ("state", "=", "sale")])
        abiertos = abiertos.filtered(lambda o: o.suplein_web_status != "entregado")
        return abiertos._suplein_medusa_sincronizar_estado()

    # ------------------------------------------------------------------
    # Confirmación / cancelación
    # ------------------------------------------------------------------
    def _action_confirm(self):
        # Confirmar un pedido web pendiente de pago (desde Medusa o en Ventas tras verificarlo)
        # equivale a dar el pago por confirmado.
        pendientes = self.filtered(lambda o: o.medusa_payment_status == PAGO_PENDIENTE)
        if pendientes:
            pendientes.write({"medusa_payment_status": PAGO_CAPTURADO})
        # Antes de registrar los puntos de la compra: quien compra Premium ya gana con el
        # multiplicador Premium en esa misma orden. No escribe en la orden ni en sus líneas.
        self._suplein_premium_activar()
        res = super()._action_confirm()
        self._suplein_medusa_sincronizar_estado()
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
            canceladas._suplein_medusa_sincronizar_estado()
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
    def _suplein_medusa_productos(self, items):
        """{sku: producto vendible} de los SKUs pedidos (los inexistentes o no vendibles no aparecen)."""
        skus = sorted({item["sku"] for item in items})
        return {p.default_code: p for p in self.env["product.product"].search(
            [("default_code", "in", skus), ("sale_ok", "=", True)])}

    @api.model
    def _suplein_medusa_vals_lineas(self, items, productos):
        """Comandos de línea con el precio final cobrado y sin IVA encima (compartido por el pedido
        real y el virtual de la cotización, para que ambos den exactamente el mismo tope)."""
        company = self.env.company
        cache = {}
        lineas = []
        for item in items:
            product = productos.get(item["sku"])
            if not product:
                continue
            taxes = product.taxes_id.filtered(lambda t: t.company_id == company)
            lineas.append(Command.create({
                "product_id": product.id,
                "product_uom_qty": item["quantity"],
                "price_unit": item["unit_price"],
                "discount": 0.0,
                "tax_id": [Command.set(self._suplein_impuestos_precio_final(taxes, cache).ids)],
            }))
        return lineas

    @api.model
    def _suplein_medusa_pedido_virtual(self, partner, items):
        """Pedido en memoria (`new()`, no se guarda) para cotizar puntos con las reglas de
        suplein_puntos. Los SKUs desconocidos o no vendibles no suman tope (criterio conservador)."""
        return self.new({
            "partner_id": partner.id,
            "company_id": self.env.company.id,
            "order_line": self._suplein_medusa_vals_lineas(items, self._suplein_medusa_productos(items)),
        })

    # ------------------------------------------------------------------
    # Canje de puntos (Fase 6)
    # ------------------------------------------------------------------
    def _suplein_puntos_resumen_canje(self):
        """Las reservas activas de carritos web (salvo la del carrito de este canje, contexto
        `suplein_cart_id`) no están disponibles: aplica a canjes web y a los hechos en Odoo."""
        info = super()._suplein_puntos_resumen_canje()
        partner = self.partner_id.commercial_partner_id
        Reserva = self.env["suplein.medusa.customer.snapshot"]._entorno_puente("suplein.medusa.points.reservation")
        if not partner or Reserva is None:
            return info
        reservado = Reserva._puntos_reservados(partner.id, self.env.context.get("suplein_cart_id"))
        if reservado:
            saldo = max(0, info["saldo"] - reservado)
            info.update(saldo=saldo, reservado=reservado,
                        max_puntos=self._suplein_puntos_normalizar(min(saldo, info["max_por_tope"])))
        return info

    def _suplein_medusa_canjear_estricto(self, pedido):
        """Canje web sin recortes silenciosos: o se aplica exactamente lo cobrado en Medusa, o el
        evento queda en revisión (RevisionManual) y no se crea nada."""
        self.ensure_one()
        puntos, descuento, cart_id = pedido["points_redeemed"], pedido["points_discount_cop"], pedido["cart_id"]
        Mov = self.env["suplein.puntos.movimiento"]
        partner = self.partner_id.commercial_partner_id
        self.env["suplein.medusa.points.lock"]._bloquear(partner.id)
        if (self._suplein_puntos_normalizar(puntos) != puntos
                or Mov._puntos_a_cop(puntos, self.company_id) != descuento):
            raise RevisionManual("Canje web: %s puntos no equivalen a %s COP con la tasa vigente; "
                                 "no se recorta." % (puntos, int(descuento)))
        Reserva = self.env["suplein.medusa.points.reservation"]
        reserva = Reserva.browse()
        if cart_id:
            reservas = Reserva.search([("cart_id", "=", cart_id), ("state", "in", ("activa", "consumida"))])
            if reservas.filtered(lambda r: r.state == "consumida"):
                raise RevisionManual("Canje web: la reserva del carrito ya se usó en otra orden; no se aplica.")
            reserva = reservas.filtered(lambda r: r.state == "activa")[:1]
            if reserva and (reserva.partner_id != partner or reserva.points_reserved != puntos):
                raise RevisionManual("Canje web: la reserva del carrito no coincide con el canje cobrado; no se aplica.")
        info = self.with_context(suplein_cart_id=cart_id or False)._suplein_puntos_resumen_canje()
        if puntos > info["max_puntos"]:
            motivo = "el saldo disponible" if puntos > info["saldo"] else "el tope por margen del pedido"
            raise RevisionManual("Canje web de %s puntos excede %s (máximo %s); no se recorta."
                                 % (puntos, motivo, info["max_puntos"]))
        try:
            mov, recortado = self.with_context(suplein_cart_id=cart_id or False)._suplein_puntos_canjear(puntos)
        except UserError as exc:
            raise RevisionManual("Canje web rechazado por las reglas de puntos; no se aplica.") from exc
        if recortado or -mov.puntos != puntos or mov.monto_cop != descuento:
            raise RevisionManual("Canje web: las reglas de puntos recortarían el canje; no se aplica.")
        if reserva:
            reserva.write({"state": "consumida", "order_id": self.id})
        return mov

    def _suplein_medusa_confirmar_web(self):
        """Confirma un pedido web (pago capturado). `action_confirm` dispara además los puntos de la
        compra, Suplein Premium, la entrega y el registro en reventa (`suplein_reventa`)."""
        self.ensure_one()
        self.action_confirm()
        if self.state != "sale":
            raise ErrorPedido("La orden no quedó confirmada.")
        # Las reservas de la entrega cambian el disponible web de esos SKUs.
        self.env["suplein.medusa.catalog.snapshot"]._sincronizar_desde_inventario(
            self.order_line.product_id.filtered(lambda p: p.product_tmpl_id.suplein_publicar_web).ids)
        return self

    def _suplein_medusa_registrar_reventa(self):
        """Garantiza el registro en el panel de reventa de un pedido web confirmado (idempotente:
        un seguimiento por línea, nunca duplica). Cubre reintentos y pedidos confirmados antes de
        tener `Número de servicios`. Devuelve los seguimientos del pedido."""
        self.ensure_one()
        Seguimiento = self.env["suplein.reventa.seguimiento"]
        if self.state == "sale":
            Seguimiento._registrar_desde_ordenes(self)
        return Seguimiento.search([("sale_order_id", "=", self.id)])

    def _suplein_medusa_reentrega(self, pedido):
        """El mismo pedido de Medusa llega con otro `event_id`. Nunca crea otra orden.

        - Pendiente de pago en cotización + `captured`: confirma esta misma orden (si el total cobrado
          sigue cuadrando) y la registra en reventa.
        - Pendiente de pago pero ya cancelada en Odoo + `captured`: revisión manual (cobro sin orden).
        - Cualquier otro caso: no hace nada salvo asegurar el registro en reventa (idempotente).

        :returns: resumen sin datos personales para el evento.
        """
        self.ensure_one()
        capturado = pedido["payment_status"] == PAGO_CAPTURADO
        if capturado and self.medusa_payment_status == PAGO_PENDIENTE:
            if self.state == "cancel":
                raise RevisionManual("Pago capturado en Medusa para %s, que ya estaba cancelada en Odoo; "
                                     "revisar manualmente." % self.name)
            if float_compare(abs(self.amount_total - total_productos(pedido)), TOLERANCIA_COP,
                             precision_rounding=self.currency_id.rounding) > 0:
                raise RevisionManual("Pago capturado para %s por un total distinto al de la cotización; "
                                     "no se confirma." % self.name)
            self._suplein_medusa_confirmar_web()
            reventa = len(self._suplein_medusa_registrar_reventa())
            return "Pago confirmado: orden %s confirmada (reventa: %s)" % (self.name, reventa)
        reventa = len(self._suplein_medusa_registrar_reventa())
        estado = ("pendiente por confirmar pago" if self.medusa_payment_status == PAGO_PENDIENTE
                  and self.state in ("draft", "sent") else self.state)
        return "Pedido ya registrado (%s, %s; reventa: %s); no se duplica" % (self.name, estado, reventa)

    # ------------------------------------------------------------------
    # Embajadores
    # ------------------------------------------------------------------
    def _suplein_medusa_atribuir_embajador(self, pedido):
        """Atribuye el pedido por el código usado o, si no es de un embajador, por el enlace."""
        self.ensure_one()
        embajador, origen = self.env["suplein.embajador"]._suplein_resolver(
            slug=pedido["ambassador_slug"], coupon_code=pedido["coupon_code"])
        if not embajador:
            return
        self._suplein_embajador_atribuir(embajador, origen)
        if self.suplein_ambassador_id:
            self.env["suplein.embajador.visita"]._suplein_convertir(
                embajador, pedido["ambassador_visitor_hash"], self)

    def _suplein_embajador_entregado(self):
        self.ensure_one()
        return self.suplein_web_status == "entregado"

    def _suplein_embajador_al_entregar(self):
        """Tras un cambio de entrega: los pedidos web los procesa el usuario técnico; los manuales,
        quien opera. Nunca bloquea la entrega. No envía nada a Medusa."""
        con_embajador = self.filtered("suplein_ambassador_id")
        web = con_embajador.filtered(lambda o: o._suplein_es_pedido_medusa())
        Puente = self.env["suplein.medusa.customer.snapshot"]._entorno_puente("sale.order") if web else None
        if Puente is not None:
            con_embajador -= web
            web = Puente.browse(web.ids)
            web._suplein_embajador_sin_bloquear(web._suplein_embajador_aprobar_entregados)
        if con_embajador:
            con_embajador._suplein_embajador_sin_bloquear(con_embajador._suplein_embajador_aprobar_entregados)

    @api.model
    def _suplein_medusa_vendedor_web(self):
        """Vendedor de los pedidos web: el Administrador (`base.user_admin`). Solo lee `res.users`
        (derecho normal de un usuario interno), sin sudo. Si no existe, está archivado o es de
        portal, el pedido no se bloquea: queda con el usuario técnico y se avisa en el log."""
        vendedor = self.env.ref(VENDEDOR_WEB_XMLID, raise_if_not_found=False)
        if not vendedor or not vendedor.active or vendedor.share:
            _logger.warning("Vendedor web %s no disponible; el pedido queda con el usuario técnico.",
                            VENDEDOR_WEB_XMLID)
            return self.env.user
        return vendedor

    @api.model
    def _suplein_medusa_crear_pedido(self, pedido, partner):
        """Crea la orden de un pedido web ya validado y la confirma si el pago está capturado; si
        está pendiente la deja en cotización. Todo o nada: cualquier problema lanza ErrorPedido y la
        transacción del evento se revierte (no quedan pedidos parciales)."""
        company = self.env.company
        warehouse = self.env["stock.warehouse"].search(
            [("code", "=", "BQ"), ("company_id", "=", company.id)], limit=1)
        team = self.env.ref(TEAM_WEB_XMLID, raise_if_not_found=False)
        if not warehouse or not team:
            raise ErrorPedido("Falta la bodega BQ o el equipo Web.")
        vendedor = self._suplein_medusa_vendedor_web()

        productos = self._suplein_medusa_productos(pedido["items"])
        faltantes = sorted({item["sku"] for item in pedido["items"]} - set(productos))
        if faltantes:
            raise ErrorPedido("SKU inexistente o no vendible: %s" % ", ".join(faltantes[:10]))

        # Solo productos (y, más abajo, el descuento por puntos): el domicilio no es venta de
        # SUPLEIN y queda únicamente como nota informativa en el chatter.
        lineas = self._suplein_medusa_vals_lineas(pedido["items"], productos)

        display = pedido["display_id"]
        # Sin aviso de «te asignaron» al vendedor: queda como seguidor, sin correo.
        order = self.with_context(mail_auto_subscribe_no_notify=True).create({
            "partner_id": partner.id,
            "company_id": company.id,
            "warehouse_id": warehouse.id,
            "team_id": team.id,
            "user_id": vendedor.id,
            "medusa_order_id": pedido["medusa_order_id"],
            "medusa_display_id": display or False,
            "medusa_coupon_code": pedido["coupon_code"] or False,
            "medusa_payment_ref": pedido["payment_ref"] or False,
            "medusa_payment_status": pedido["payment_status"],
            "client_order_ref": ("Web #%s" % display) if display else False,
            "origin": "Medusa",
            "order_line": lineas,
        })
        if pedido.get("points_redeemed"):
            order._suplein_medusa_canjear_estricto(pedido)
        esperado = total_productos(pedido)
        if float_compare(abs(order.amount_total - esperado), TOLERANCIA_COP,
                         precision_rounding=order.currency_id.rounding) > 0:
            raise ErrorPedido(_("El total de la orden (%(odoo)s) no coincide con lo cobrado en Medusa "
                                "sin domicilio (%(medusa)s).", odoo=order.amount_total, medusa=esperado))
        if pedido["shipping_total"] > 0:
            # Nota interna (sin notificar a nadie): el usuario técnico no tiene correo de remitente.
            order._message_log(body=_(
                "Domicilio cobrado en Medusa: %(envio)s COP (informativo; no hace parte del total de "
                "esta venta). Total cobrado en la web: %(total)s COP.",
                envio=formato_cop(pedido["shipping_total"]), total=formato_cop(pedido["total"])))
        order._suplein_embajador_sin_bloquear(order._suplein_medusa_atribuir_embajador, pedido)
        if pedido["payment_status"] == PAGO_PENDIENTE:
            # Queda en cotización: sin entrega, sin puntos de compra ni Premium hasta el pago. El
            # canje (si lo hay) ya quedó aplicado a esta cotización: si el pago no llega, cancelarla
            # devuelve los puntos (suplein_puntos), así no pueden gastarse dos veces mientras tanto.
            return order
        return order._suplein_medusa_confirmar_web()
