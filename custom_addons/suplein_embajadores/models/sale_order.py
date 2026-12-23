# -*- coding: utf-8 -*-
"""Atribución de pedidos a embajadores y ciclo de vida de su comisión.

- Pedido manual: el vendedor elige el embajador; la comisión nace al confirmar.
- Pedido web: lo atribuye el puente al recibirlo (`_suplein_embajador_atribuir`).
- Entrega: `_suplein_embajador_entregado()` lo define `suplein_medusa_bridge`, dueño del estado de
  despacho. Sin el puente ninguna comisión se aprueba sola.
"""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from .suplein_embajador import GRUPO_GERENTE
from .suplein_embajador_comision import ESTADOS_COMISION, MOTIVO_CANCELADO

_logger = logging.getLogger(__name__)

# Marca interna: la atribución web crea la comisión con su propio origen.
CTX_ATRIBUCION = "suplein_embajador_atribucion"


class SaleOrder(models.Model):
    _inherit = "sale.order"

    suplein_ambassador_id = fields.Many2one(
        "suplein.embajador", string="Embajador", copy=False, tracking=True, index="btree_not_null",
        ondelete="restrict", domain="[('state', '=', 'active')]",
        help="Embajador que recomendó esta compra. La comisión se crea al confirmar y se aprueba al entregar.")
    suplein_ambassador_commission_id = fields.Many2one(
        "suplein.embajador.comision", string="Comisión de embajador", compute="_compute_suplein_ambassador_commission")
    suplein_ambassador_commission_state = fields.Selection(
        ESTADOS_COMISION, string="Estado de la comisión", compute="_compute_suplein_ambassador_commission")

    @api.depends("suplein_ambassador_id", "state")
    def _compute_suplein_ambassador_commission(self):
        Comision = self.env["suplein.embajador.comision"]
        por_pedido = {}
        if Comision.has_access("read"):
            por_pedido = {c.sale_order_id.id: c for c in Comision.search([("sale_order_id", "in", self.ids)])}
        for order in self:
            comision = por_pedido.get(order._origin.id, Comision)
            order.suplein_ambassador_commission_id = comision
            order.suplein_ambassador_commission_state = comision.state

    # ------------------------------------------------------------------
    # Base comisionable
    # ------------------------------------------------------------------
    def _suplein_embajador_base(self):
        """Suplementos físicos sin IVA, después de descuentos y canjes, en moneda de la compañía.

        Los servicios (envío, Suplein Premium, etc.) no suman. Las líneas negativas (canje de puntos,
        promociones, descuento global) sí restan aunque su producto sea un servicio."""
        self.ensure_one()
        base = sum(
            line.price_subtotal for line in self.order_line
            if not line.display_type and not line.is_downpayment
            and (line.product_id.type == "consu" or line.price_subtotal < 0))
        company = self.company_id
        return max(0.0, self.currency_id._convert(base, company.currency_id, company,
                                                  self.date_order or fields.Datetime.now()))

    # ------------------------------------------------------------------
    # Atribución
    # ------------------------------------------------------------------
    def _suplein_embajador_motivo_sin_comision(self, embajador):
        """Por qué este pedido no da comisión a `embajador` ('' si sí). Sin datos personales."""
        self.ensure_one()
        if embajador.state != "active":
            return _("el embajador no está activo")
        if embajador._suplein_es_auto_referido(self.partner_id):
            return _("el comprador es el mismo embajador (auto-referido)")
        return ""

    def _suplein_embajador_atribuir(self, embajador, origen):
        """Atribuye el pedido (web) a un embajador y crea su comisión. Un auto-referido no se
        atribuye: solo queda la nota. Devuelve la comisión (o vacío)."""
        self.ensure_one()
        if self._suplein_embajador_motivo_sin_comision(embajador):
            return self._suplein_embajador_registrar(origen, embajador)
        self.with_context(**{CTX_ATRIBUCION: True}).suplein_ambassador_id = embajador
        return self._suplein_embajador_registrar(origen)

    def _suplein_embajador_registrar(self, origen="manual", embajador=None):
        """Crea la comisión del pedido o actualiza la que exista sin aprobar. Idempotente."""
        self.ensure_one()
        Comision = self.env["suplein.embajador.comision"]
        embajador = embajador or self.suplein_ambassador_id
        comision = Comision._suplein_de_pedidos(self)
        if not embajador or comision.state in ("approved", "paid"):
            return comision
        motivo = self._suplein_embajador_motivo_sin_comision(embajador)
        # Una comisión que ya existe conserva su derecho aunque el embajador se pause después.
        ya_suya = comision.ambassador_id == embajador
        if motivo and not ya_suya:
            comision._suplein_rechazar(motivo)
            self._message_log(body=_("Sin comisión para %(quien)s: %(motivo)s.",
                                     quien=embajador.display_name, motivo=motivo))
            return Comision
        base = self._suplein_embajador_base()
        if comision:
            vals = {"commissionable_base_cop": base}
            if not ya_suya:
                vals.update(ambassador_id=embajador.id, commission_rate=embajador.commission_rate,
                            attribution_source=origen)
            if comision.state == "rejected" and not comision.rejected_by:
                # Se reabre lo que rechazó el sistema (pedido cancelado y vuelto a confirmar, cambio
                # de embajador). Un rechazo manual del gerente se respeta.
                vals.update(state="pending", rejection_reason=False)
            comision.write(vals)
        elif base > 0:
            comision = Comision._suplein_interno().create({
                "ambassador_id": embajador.id,
                "sale_order_id": self.id,
                "company_id": self.company_id.id,
                "attribution_source": origen,
                "commissionable_base_cop": base,
                "commission_rate": embajador.commission_rate,
            })
        self._suplein_embajador_aprobar_entregados()
        return comision

    def write(self, vals):
        Comision = self.env["suplein.embajador.comision"]
        # La marca de contexto solo vale para el usuario técnico: por RPC cualquiera puede enviarla.
        atribucion_web = self.env.context.get(CTX_ATRIBUCION) and Comision._suplein_operador_tecnico()
        if "suplein_ambassador_id" not in vals or atribucion_web:
            return super().write(vals)
        cambian = self.filtered(lambda o: o.suplein_ambassador_id.id != (vals["suplein_ambassador_id"] or False))
        comisiones = Comision._suplein_de_pedidos(cambian)
        cerradas = comisiones.filtered(lambda c: c.state in ("approved", "paid"))
        if cerradas:
            raise UserError(_("No se puede cambiar el embajador: la comisión de %s ya está aprobada o pagada.",
                              ", ".join(cerradas.sale_order_id.mapped("name"))))
        if comisiones.filtered(lambda c: c.attribution_source != "manual") and not (
                self.env.su or self.env.user.has_group(GRUPO_GERENTE)):
            raise AccessError(_("Esta venta llegó por el enlace o código de un embajador: solo un gerente de "
                                "Ventas puede reasignarla."))
        res = super().write(vals)
        con_comision = set(comisiones.sale_order_id.ids)
        for order in cambian.filtered(lambda o: o.state != "cancel"):
            if not order.suplein_ambassador_id:
                comisiones.filtered(lambda c: c.sale_order_id.id == order.id)._suplein_rechazar(
                    _("Embajador retirado del pedido"))
            elif order.state == "sale" or order.id in con_comision:
                order._suplein_embajador_registrar()
        return res

    # ------------------------------------------------------------------
    # Ciclo de vida
    # ------------------------------------------------------------------
    def _suplein_embajador_entregado(self):
        """¿El pedido quedó entregado al cliente? Lo implementa `suplein_medusa_bridge`."""
        self.ensure_one()
        return False

    def _suplein_embajador_aprobar_entregados(self):
        """Aprueba las comisiones pendientes de los pedidos confirmados y entregados de `self`."""
        listos = self.filtered(lambda o: o.suplein_ambassador_id and o.state in ("sale", "done")
                               and o._suplein_embajador_entregado())
        if listos:
            self.env["suplein.embajador.comision"]._suplein_de_pedidos(listos)._suplein_aprobar()
        return listos

    def _suplein_embajador_rechazar_cancelados(self):
        comisiones = self.env["suplein.embajador.comision"]._suplein_de_pedidos(self)
        comisiones._suplein_rechazar(MOTIVO_CANCELADO)
        for comision in comisiones.filtered(lambda c: c.state == "paid"):
            self.browse(comision.sale_order_id.id)._message_log(body=_(
                "Atención: se canceló este pedido, pero su comisión ya se pagó a %(quien)s en "
                "%(liq)s. El registro del pago se conserva; revisa si hay que descontarla.",
                quien=comision.ambassador_id.display_name, liq=comision.settlement_id.name))

    def _suplein_embajador_sin_bloquear(self, metodo, *args):
        """Ejecuta un paso de comisiones sin impedir jamás la venta, la entrega o la cancelación.
        Si falla queda en el log; el cuadre diario aprueba o rechaza lo que haya faltado."""
        # Fuera del try: un error de la operación principal no debe confundirse con uno de comisiones.
        self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                return metodo(*args)
        except Exception as exc:  # noqa: BLE001 - la operación principal manda
            _logger.error("Embajadores: falló %s (%s).", metodo.__name__, type(exc).__name__)
            return None

    def _action_confirm(self):
        res = super()._action_confirm()
        for order in self.filtered("suplein_ambassador_id"):
            order._suplein_embajador_sin_bloquear(order._suplein_embajador_registrar)
        return res

    def _action_cancel(self):
        res = super()._action_cancel()
        cancelados = self.filtered(lambda o: o.state == "cancel" and o.suplein_ambassador_id)
        if cancelados:
            cancelados._suplein_embajador_sin_bloquear(cancelados._suplein_embajador_rechazar_cancelados)
        return res
