# -*- coding: utf-8 -*-
"""Hooks de Ventas y Clientes (A): pedido confirmado, revisión 409, cancelado y Suplein Premium."""
from odoo import api, models

from .suplein_notificacion_service import fmt_cop


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def _suplein_notif_channel_label(self):
        self.ensure_one()
        if self.medusa_order_id:
            return "Web (Medusa)"
        origen = ((self.origin or "") + " " + (self.source_id.name or "")).lower()
        if "woo" in origen:
            return "WooCommerce"
        if "whatsapp" in origen or "builderbot" in origen:
            return "WhatsApp"
        return "Mostrador / Manual"

    def _action_confirm(self):
        res = super()._action_confirm()
        service = self.env["suplein.notificacion.service"]
        Mov = self.env["suplein.puntos.movimiento"].sudo()
        for order in self.filtered(lambda o: o.state == "sale"):
            partner = order.partner_id
            city = order.partner_shipping_id.city or partner.city or "Sin ciudad"
            channel_label = order._suplein_notif_channel_label()
            lines = [
                ("Pedido", order.name),
                ("Cliente", partner.name or "Sin cliente"),
                ("Ciudad", city),
                ("Canal", channel_label),
                ("Total", fmt_cop(order.amount_total)),
            ]
            compra = Mov.search(
                [("sale_order_id", "=", order.id), ("tipo", "=", "compra")], limit=1
            )
            if compra and compra.puntos > 0:
                lines.append(
                    ("Puntos acreditados", "+%s pts" % "{:,}".format(compra.puntos).replace(",", "."))
                )
            service._notify(
                "order_confirmed",
                "Nuevo pedido confirmado: %s" % order.name,
                lines,
                record=order,
                dedupe_key="order_confirmed:%s" % order.id,
            )
        return res

    def _action_cancel(self):
        confirmed_ids = set(self.filtered(lambda o: o.state in ("sale", "done")).ids)
        res = super()._action_cancel()
        if not confirmed_ids:
            return res
        service = self.env["suplein.notificacion.service"]
        Mov = self.env["suplein.puntos.movimiento"].sudo()
        for order in self.filtered(lambda o: o.id in confirmed_ids and o.state == "cancel"):
            lines = [
                ("Pedido", order.name),
                ("Cliente", order.partner_id.name or "Sin cliente"),
                ("Canal", order._suplein_notif_channel_label()),
                ("Total", fmt_cop(order.amount_total)),
            ]
            movs = Mov.search(
                [("sale_order_id", "=", order.id), ("tipo", "in", ("anulacion", "reverso"))]
            )
            anulados = sum(m.puntos for m in movs if m.tipo == "anulacion")
            devueltos = sum(m.puntos for m in movs if m.tipo == "reverso")
            if anulados:
                lines.append(
                    ("Puntos de compra anulados", "%s pts" % "{:,}".format(anulados).replace(",", "."))
                )
            if devueltos:
                lines.append(
                    ("Puntos de canje devueltos", "+%s pts" % "{:,}".format(devueltos).replace(",", "."))
                )
            service._notify(
                "order_cancelled",
                "Pedido confirmado cancelado: %s" % order.name,
                lines,
                record=order,
            )
        return res


class SupleinMedusaEvento(models.Model):
    _inherit = "suplein.medusa.evento"

    def _suplein_notify_revision(self):
        service = self.env["suplein.notificacion.service"]
        for rec in self.filtered(lambda e: e.state == "revision"):
            target = rec.sale_order_id or rec
            extra_links = [{"label": "Ver evento Medusa", "record": rec}] if rec.sale_order_id else None
            lines = [
                ("Tipo de evento", rec.event_type or "-"),
                ("ID evento", rec.event_id or "-"),
                ("Motivo", rec.error_summary or "Requiere revisión manual (HTTP 409)"),
            ]
            if rec.sale_order_id:
                lines.append(("Pedido", rec.sale_order_id.name))
            if rec.partner_id:
                lines.append(("Cliente", rec.partner_id.name))
            ref = rec.sale_order_id.name if rec.sale_order_id else (rec.event_id or str(rec.id))
            service._notify(
                "order_review_409",
                "Pedido / evento web requiere revisión (409): %s" % ref,
                lines,
                record=target,
                dedupe_key="order_review_409:%s" % rec.id,
                extra_links=extra_links,
            )

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records._suplein_notify_revision()
        return records

    def write(self, vals):
        entering = (
            self.filtered(lambda e: e.state != "revision")
            if vals.get("state") == "revision"
            else self.browse()
        )
        res = super().write(vals)
        if entering:
            entering._suplein_notify_revision()
        return res


class ResPartner(models.Model):
    _inherit = "res.partner"

    def write(self, vals):
        watch = ("suplein_es_premium", "suplein_premium_desde", "suplein_premium_hasta")
        track = any(f in vals for f in watch) and not self.env.context.get("suplein_notif_premium_guard")
        before = {}
        if track:
            # Solo entidades comerciales para evitar eco en direcciones hijas sincronizadas.
            for partner in self.filtered(lambda p: p.commercial_partner_id == p):
                before[partner.id] = (bool(partner.suplein_es_premium), partner.suplein_premium_hasta)
        target = self.with_context(suplein_notif_premium_guard=True) if track else self
        res = super(ResPartner, target).write(vals)
        if track and before:
            self._suplein_notify_premium_changes(before)
        return res

    def _suplein_notify_premium_changes(self, before):
        service = self.env["suplein.notificacion.service"]
        for partner in self.filtered(lambda p: p.id in before):
            old_prem, old_hasta = before[partner.id]
            new_prem, new_hasta = bool(partner.suplein_es_premium), partner.suplein_premium_hasta
            accion = None
            if not old_prem and new_prem:
                accion = "Activada"
            elif old_prem and not new_prem:
                accion = "Vencida / Desactivada"
            elif old_prem and new_prem and new_hasta and (not old_hasta or new_hasta > old_hasta):
                accion = "Renovada / Extendida"
            elif old_prem and new_prem and old_hasta and new_hasta and new_hasta < old_hasta:
                accion = "Vigencia ajustada"
            if not accion:
                continue
            vigencia = new_hasta.strftime("%d/%m/%Y") if new_hasta else "Sin fecha de vencimiento"
            service._notify(
                "premium_changed",
                "Suplein Premium %s: %s" % (accion.lower(), partner.name or str(partner.id)),
                [
                    ("Cliente", partner.name or str(partner.id)),
                    ("Acción", accion),
                    ("Vigencia hasta", vigencia),
                ],
                record=partner,
            )
