# -*- coding: utf-8 -*-
"""Hooks de Embajadores y Comunidad (E): compras/comisiones, canje mensual y bono referido."""
from odoo import api, models

from .suplein_notificacion_service import fmt_cop


def _check_ambassador_redemption_unlocked(env, ambassadors):
    """Emite aviso único mensual cuando un embajador activo alcanza el umbral de canje."""
    if not ambassadors:
        return
    service = env["suplein.notificacion.service"]
    activos = ambassadors.sudo().filtered(lambda a: a.state == "active")
    for amb in activos:
        mes = amb._suplein_meses_actuales()[:1]
        if not mes or not mes.eligible_for_redemption:
            continue
        target = mes if mes.id else amb
        service._notify(
            "ambassador_redemption_unlocked",
            "Canje mensual desbloqueado: %s" % amb.display_name,
            [
                ("Embajador", amb.display_name),
                ("Mes", mes.period_label or mes.period_key),
                (
                    "Constancia alcanzada",
                    "%.1f %% (mínimo %.1f %%)" % (mes.score_percent, mes.threshold_percent),
                ),
            ],
            record=target,
            dedupe_key="ambassador_redemption_unlocked:%s:%s" % (amb.id, mes.period_key),
        )


class SupleinEmbajadorComision(models.Model):
    _inherit = "suplein.embajador.comision"

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        service = self.env["suplein.notificacion.service"]
        origenes = dict(self._fields["attribution_source"].selection)
        for rec in records:
            service._notify(
                "ambassador_order",
                "Nueva compra atribuida a embajador: %s" % rec.ambassador_id.display_name,
                [
                    ("Embajador", rec.ambassador_id.display_name),
                    ("Pedido", rec.sale_order_id.name or "-"),
                    ("Origen", origenes.get(rec.attribution_source, rec.attribution_source or "-")),
                    ("Comisión estimada", fmt_cop(rec.commission_amount_cop)),
                    ("Estado", "Pendiente de entrega"),
                ],
                record=rec.sale_order_id or rec,
                dedupe_key="ambassador_order:created:%s" % rec.id,
                extra_links=[{"label": "Ver comisión", "record": rec}] if rec.sale_order_id else None,
            )
        return records

    def write(self, vals):
        to_approve = (
            self.filtered(lambda c: c.state != "approved")
            if vals.get("state") == "approved"
            else self.browse()
        )
        res = super().write(vals)
        if to_approve:
            approved = to_approve.filtered(lambda c: c.state == "approved")
            service = self.env["suplein.notificacion.service"]
            for rec in approved:
                service._notify(
                    "ambassador_order",
                    "Comisión de embajador aprobada: %s" % rec.ambassador_id.display_name,
                    [
                        ("Embajador", rec.ambassador_id.display_name),
                        ("Pedido", rec.sale_order_id.name or "-"),
                        ("Comisión aprobada", fmt_cop(rec.commission_amount_cop)),
                        ("Estado", "Aprobada (lista para pago)"),
                    ],
                    record=rec,
                    dedupe_key="ambassador_order:approved:%s" % rec.id,
                    extra_links=[{"label": "Ver pedido", "record": rec.sale_order_id}]
                    if rec.sale_order_id
                    else None,
                )
            if approved:
                _check_ambassador_redemption_unlocked(self.env, approved.mapped("ambassador_id"))
        return res


class SupleinEmbajadorMes(models.Model):
    _inherit = "suplein.embajador.mes"

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        _check_ambassador_redemption_unlocked(self.env, records.mapped("ambassador_id"))
        return records

    def write(self, vals):
        res = super().write(vals)
        watch = ("stories_count", "collabs_count", "ondemand_count", "ondemand_requested")
        if any(f in vals for f in watch):
            _check_ambassador_redemption_unlocked(self.env, self.mapped("ambassador_id"))
        return res


class SupleinEmbajadorVisita(models.Model):
    _inherit = "suplein.embajador.visita"

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        _check_ambassador_redemption_unlocked(self.env, records.mapped("ambassador_id"))
        return records


class SupleinPuntosMisionLog(models.Model):
    _inherit = "suplein.puntos.mision.log"

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        service = self.env["suplein.notificacion.service"]
        for rec in records.filtered(lambda r: r.mission_type == "referral"):
            pts_txt = "+%s pts" % "{:,}".format(rec.points_awarded or 0).replace(",", ".")
            service._notify(
                "referral_converted",
                "Bono de referido acreditado: %s" % (rec.partner_id.name or str(rec.partner_id.id)),
                [
                    ("Referente", rec.partner_id.name or str(rec.partner_id.id)),
                    ("Puntos acreditados", pts_txt),
                    ("Motivo", rec.movimiento_id.motivo or "Primera compra entregada"),
                ],
                record=rec.movimiento_id or rec.partner_id,
                dedupe_key="referral_converted:%s" % rec.id,
                extra_links=[{"label": "Ver cliente", "record": rec.partner_id}]
                if rec.movimiento_id
                else None,
            )
        return records
