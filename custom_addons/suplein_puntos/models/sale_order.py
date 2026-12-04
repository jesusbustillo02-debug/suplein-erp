# -*- coding: utf-8 -*-
"""Integración de puntos con sale.order.

- Acumulación: al confirmar se registra el movimiento de compra (idempotente) sobre la base
  elegible: líneas de productos físicos (no servicio) menos el descuento por puntos.
- Canje (solo cotizaciones en borrador/enviadas): descuento en COP = floor(puntos × 60 / 100),
  limitado por el saldo y por el tope por margen de cada línea (15 % si margen > 30 %, si no 10 %).
  Las líneas de servicio (membresía, descuento por puntos, envío) no cuentan para el tope.
  Se registra una redención ligada a la orden y una línea de descuento sin impuestos.
- Al cancelar la orden (o anular el canje en borrador) se devuelve exactamente lo canjeado; al
  cancelar también se anulan los puntos que ganó la compra (una sola vez por orden).
Las órdenes históricas ya confirmadas no pasan por ningún hook de este archivo salvo que se
cancelen: entonces solo se crean movimientos nuevos (nunca se reescriben los existentes).
"""
from odoo import api, fields, models
from odoo.exceptions import UserError

ESTADOS_COTIZACION = ("draft", "sent")


def fmt_cop(valor):
    return "$ " + "{:,.0f}".format(valor or 0).replace(",", ".")


class SaleOrder(models.Model):
    _inherit = "sale.order"

    suplein_puntos_saldo_cliente = fields.Integer(
        string="Saldo de puntos del cliente", related="partner_id.commercial_partner_id.suplein_puntos_saldo")
    suplein_puntos_canje_id = fields.Many2one(
        "suplein.puntos.movimiento", string="Canje de puntos", compute="_compute_suplein_puntos_canje")
    suplein_puntos_canje_vigente = fields.Boolean(compute="_compute_suplein_puntos_canje")

    def _compute_suplein_puntos_canje(self):
        for order in self:
            order.suplein_puntos_canje_id, order.suplein_puntos_canje_vigente = order._suplein_puntos_canje()

    def _suplein_puntos_canje(self):
        """(redención de la orden, ¿vigente?) leído siempre de la base, nunca de la caché."""
        self.ensure_one()
        Mov = self.env["suplein.puntos.movimiento"]
        if not self.id:
            return Mov, False
        movs = Mov.search([("sale_order_id", "=", self.id), ("tipo", "in", ("redencion", "reverso"))])
        canje = movs.filtered(lambda m: m.tipo == "redencion")[:1]
        return canje, bool(canje) and not movs.filtered(lambda m: m.tipo == "reverso")

    # ------------------------------------------------------------------
    # Cálculo del tope por margen
    # ------------------------------------------------------------------
    @api.model
    def _suplein_producto_descuento(self):
        return self.env.ref("suplein_puntos.product_suplein_puntos_descuento", raise_if_not_found=False) \
            or self.env["product.product"]

    @staticmethod
    def _suplein_es_servicio(product):
        return product.type == "service"

    def _suplein_puntos_base_compra(self):
        """Monto (moneda de la orden) que genera puntos: valor pagado de las líneas de productos
        físicos (no servicio) menos la línea de descuento por puntos. Excluye membresía
        (SUPLEIN-PREMIUM-ANUAL), envíos y demás servicios. Nunca negativo."""
        self.ensure_one()
        descuento = self._suplein_producto_descuento()
        base = 0.0
        for line in self.order_line:
            if line.display_type or not line.product_id:
                continue
            if line.product_id == descuento or not self._suplein_es_servicio(line.product_id):
                base += line.price_total
        return max(0.0, base)

    def _suplein_puntos_topes(self):
        """Tope de descuento por línea. Margen = (subtotal sin IVA − costo) / subtotal sin IVA,
        con costo = standard_price × cantidad. Margen > umbral (30 %) -> tope alto (15 %);
        margen <= umbral, sin costo o sin datos -> tope bajo (10 %). El tope se aplica sobre el
        valor neto de la línea con impuestos (lo realmente pagado, ya con cupones o descuentos de
        línea) y se redondea hacia abajo. Las líneas de servicio no cuentan."""
        self.ensure_one()
        company = self.company_id
        descuento = self._suplein_producto_descuento()
        fecha = self.date_order or fields.Datetime.now()
        filas = []
        for line in self.order_line:
            if (line.display_type or not line.product_id or line.product_id == descuento
                    or self._suplein_es_servicio(line.product_id)
                    or line.price_subtotal <= 0 or line.price_total <= 0):
                continue
            qty = line.product_uom._compute_quantity(line.product_uom_qty, line.product_id.uom_id)
            costo = company.currency_id._convert(
                line.product_id.with_company(company).standard_price * qty, self.currency_id, company, fecha)
            margen = ((line.price_subtotal - costo) / line.price_subtotal * 100) if costo > 0 else None
            alto = margen is not None and round(margen, 4) > company.suplein_canje_umbral_margen
            pct = company.suplein_canje_tope_alto if alto else company.suplein_canje_tope_bajo
            filas.append({
                "line": line,
                "producto": line.product_id.with_context(display_default_code=True).display_name,
                "valor": line.price_total,
                "costo": costo,
                "margen": margen,
                "pct": pct,
                "tope": int(line.price_total * pct / 100),
            })
        return filas, sum(f["tope"] for f in filas)

    def _suplein_puntos_resumen_canje(self):
        """Puntos máximos canjeables = min(saldo, puntos que caben en el tope por margen)."""
        self.ensure_one()
        Mov = self.env["suplein.puntos.movimiento"]
        company = self.company_id
        filas, tope_cop = self._suplein_puntos_topes()
        saldo = max(0, self.partner_id.commercial_partner_id.suplein_puntos_saldo)
        max_tope = Mov._cop_a_puntos_max(tope_cop, company)
        maximo = min(saldo, max_tope)
        return {"filas": filas, "tope_cop": tope_cop, "saldo": saldo, "max_por_tope": max_tope,
                "max_puntos": self._suplein_puntos_normalizar(maximo)}

    def _suplein_puntos_normalizar(self, puntos):
        """Menor cantidad de puntos que da el mismo descuento (no se cobran puntos sin valor)."""
        company = self.company_id
        valor = self.env["suplein.puntos.movimiento"]._puntos_a_cop(puntos, company)
        if valor <= 0 or not company.suplein_canje_cop:
            return 0
        return -(-valor * company.suplein_canje_puntos // company.suplein_canje_cop)

    # ------------------------------------------------------------------
    # Canje y reverso
    # ------------------------------------------------------------------
    def _suplein_puntos_canjear(self, puntos):
        """Canjea hasta `puntos` (recortados al saldo y al tope). Devuelve (movimiento, recortado)."""
        self.ensure_one()
        if self.state not in ESTADOS_COTIZACION:
            raise UserError("Solo se pueden canjear puntos en cotizaciones (borrador o enviadas).")
        if self._suplein_puntos_canje()[0]:
            raise UserError("Esta orden ya tiene un canje de puntos registrado (solo se permite uno por orden).")
        if (puntos or 0) <= 0:
            raise UserError("Indica cuántos puntos canjear (mayor que cero).")
        descuento = self._suplein_producto_descuento()
        if not descuento:
            raise UserError("Falta el producto de descuento por puntos; actualiza el módulo suplein_puntos.")
        Mov = self.env["suplein.puntos.movimiento"]
        # Bloquea al cliente antes de leer su saldo: el máximo se calcula sobre el saldo vigente.
        Mov._suplein_bloquear_clientes([self.partner_id.commercial_partner_id.id])
        info = self._suplein_puntos_resumen_canje()
        if info["max_puntos"] <= 0:
            raise UserError("No hay puntos canjeables: saldo %s puntos, tope por margen %s." % (
                info["saldo"], fmt_cop(info["tope_cop"])))
        aplicados = self._suplein_puntos_normalizar(min(puntos, info["max_puntos"]))
        valor = Mov._puntos_a_cop(aplicados, self.company_id)
        mov = Mov._suplein_crear_interno({
            "partner_id": self.partner_id.commercial_partner_id.id,
            "sale_order_id": self.id,
            "company_id": self.company_id.id,
            "tipo": "redencion",
            "puntos": aplicados,
            "monto_cop": valor,
            "motivo": "Canje en %s" % self.name,
        })
        self.env["sale.order.line"].create({
            "order_id": self.id,
            "product_id": descuento.id,
            "name": "Descuento por canje de %s puntos SUPLEIN" % aplicados,
            "product_uom_qty": 1,
            "price_unit": -valor,
            "tax_id": [(5, 0, 0)],
            "sequence": 9999,
        })
        return mov, aplicados < puntos

    def _suplein_puntos_revertir_canje(self, quitar_linea=False):
        """Devuelve exactamente los puntos canjeados en cada orden (una sola vez)."""
        Mov = self.env["suplein.puntos.movimiento"]
        descuento = self._suplein_producto_descuento()
        revertidos = Mov
        for order in self.filtered(lambda o: o._suplein_puntos_canje()[1]):
            canje = order._suplein_puntos_canje()[0]
            revertidos |= Mov._suplein_crear_interno({
                "partner_id": canje.partner_id.id,
                "sale_order_id": order.id,
                "company_id": canje.company_id.id,
                "tipo": "reverso",
                "puntos": -canje.puntos,
                "monto_cop": canje.monto_cop,
                "motivo": "Reverso del canje de %s" % order.name,
            })
            if quitar_linea and order.state in ESTADOS_COTIZACION:
                order.order_line.filtered(lambda l: l.product_id == descuento).unlink()
        return revertidos

    def _suplein_puntos_anular_compra(self):
        """Descuenta exactamente los puntos ganados por la compra de cada orden, una sola vez
        (índice único por orden). Crea movimientos nuevos; nunca modifica la compra original."""
        Mov = self.env["suplein.puntos.movimiento"]
        if not self.ids:
            return Mov
        compras = Mov.search([("tipo", "=", "compra"), ("sale_order_id", "in", self.ids),
                              ("puntos", ">", 0)])
        ya = set(Mov.search([("tipo", "=", "anulacion"),
                             ("sale_order_id", "in", self.ids)]).sale_order_id.ids)
        return Mov._suplein_crear_interno([{
            "partner_id": compra.partner_id.id,
            "sale_order_id": compra.sale_order_id.id,
            "company_id": compra.company_id.id,
            "tipo": "anulacion",
            "puntos": -compra.puntos,
            "monto_cop": compra.monto_cop,
            "motivo": "Anulación de puntos por cancelación de %s" % compra.sale_order_id.name,
        } for compra in compras if compra.sale_order_id.id not in ya])

    def action_suplein_puntos_canjear(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": "Canjear puntos SUPLEIN",
            "res_model": "suplein.puntos.canje.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_order_id": self.id},
        }

    def action_suplein_puntos_anular_canje(self):
        self.ensure_one()
        if self.state not in ESTADOS_COTIZACION:
            raise UserError("El canje solo se anula en cotizaciones; si la orden ya se confirmó, cancélala.")
        self._suplein_puntos_revertir_canje(quitar_linea=True)
        return True

    # ------------------------------------------------------------------
    # Hooks
    # ------------------------------------------------------------------
    def _suplein_puntos_check_descuento(self):
        """La línea de descuento por puntos debe coincidir con el canje vigente de la orden."""
        descuento = self._suplein_producto_descuento()
        for order in self:
            total = -sum(order.order_line.filtered(lambda l: l.product_id == descuento).mapped("price_total"))
            canje, vigente = order._suplein_puntos_canje()
            esperado = canje.monto_cop if vigente else 0
            if order.currency_id.compare_amounts(total, esperado) != 0:
                raise UserError(
                    "%s: el descuento por puntos (%s) no coincide con el canje registrado (%s). "
                    "Anula el canje y vuelve a canjear." % (order.name, fmt_cop(total), fmt_cop(esperado)))

    def _action_confirm(self):
        """Tras confirmar, registra el movimiento de compra (idempotente). No escribe en la orden;
        las órdenes ya confirmadas (históricas) no pasan por aquí."""
        self._suplein_puntos_check_descuento()
        res = super()._action_confirm()
        orders = self.filtered(lambda o: o.company_id.suplein_puntos_auto)
        if orders:
            self.env["suplein.puntos.movimiento"]._registrar_compras(orders)
        return res

    def _action_cancel(self):
        res = super()._action_cancel()
        canceladas = self.filtered(lambda o: o.state == "cancel")
        canceladas._suplein_puntos_revertir_canje()
        canceladas._suplein_puntos_anular_compra()
        return res

    def copy_data(self, default=None):
        # Una copia no hereda el descuento por puntos (no tiene canje registrado).
        vals_list = super().copy_data(default=default)
        descuento = self._suplein_producto_descuento()
        if descuento:
            for vals in vals_list:
                if vals.get("order_line"):
                    vals["order_line"] = [cmd for cmd in vals["order_line"]
                                          if not (isinstance(cmd, (list, tuple)) and len(cmd) > 2
                                                  and isinstance(cmd[2], dict)
                                                  and cmd[2].get("product_id") == descuento.id)]
        return vals_list
