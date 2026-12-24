# -*- coding: utf-8 -*-
"""Foto del estado de cliente publicado en Medusa y encolado incremental (Fase 3).

Solo para contactos con `medusa_customer_id`. Por contacto guarda lo último que se encoló:
Premium (sí/no), vigencia (`premium_until`) y saldo de puntos de su entidad comercial. Si alguno
cambia, encola `customer.state.updated` en `suplein.medusa.outbox` con payload mínimo (sin nombre,
correo, teléfono ni dirección):
    {"medusa_customer_id", "is_premium", "premium_until", "points_balance", "revision"}

Todo corre como el usuario técnico del puente (sin sudo). Los disparadores en línea (cambio de
Premium, de enlace o movimiento de puntos) nunca bloquean la operación que los origina: ante un
fallo se registra y el cron diario hace el cuadre completo.
"""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import AccessError

from .res_partner import hoy_colombia

_logger = logging.getLogger(__name__)

EVENT_TYPE_CLIENTE = "customer.state.updated"
BRIDGE_USER_XMLID = "suplein_medusa_bridge.user_medusa_bridge"


class SupleinMedusaCustomerSnapshot(models.Model):
    _name = "suplein.medusa.customer.snapshot"
    _description = "Foto del estado de cliente publicado en Medusa (Premium y puntos)"
    _order = "id desc"
    _rec_name = "medusa_customer_id"

    partner_id = fields.Many2one("res.partner", string="Contacto", required=True, readonly=True,
                                 index=True, ondelete="cascade")
    medusa_customer_id = fields.Char(string="ID de cliente en Medusa", required=True, readonly=True)
    is_premium = fields.Boolean(string="Premium publicado", readonly=True)
    premium_until = fields.Date(string="Premium hasta (publicado)", readonly=True)
    points_balance = fields.Integer(string="Saldo de puntos publicado", readonly=True)
    revision = fields.Integer(string="Revisión", readonly=True, default=0)
    last_outbox_id = fields.Many2one("suplein.medusa.outbox", string="Último evento encolado",
                                     readonly=True, ondelete="set null")
    last_change_at = fields.Datetime(string="Último cambio encolado", readonly=True)

    _sql_constraints = [
        ("partner_unique", "UNIQUE(partner_id)", "Ya existe una foto de estado para este contacto."),
    ]

    # ------------------------------------------------------------------
    @api.model
    def _entorno_puente(self, modelo=None):
        """Modelo en un entorno limpio del usuario técnico (sin sudo ni contexto heredado)."""
        bridge_user = self.env.ref(BRIDGE_USER_XMLID, raise_if_not_found=False)
        if not bridge_user:
            return None
        env = self.env(user=bridge_user.id, su=False,
                       context={"allowed_company_ids": [bridge_user.company_id.id]})
        return env[modelo or self._name]

    @api.model
    def _estado_cliente(self, partner):
        comercial = partner.commercial_partner_id
        premium = bool(comercial.suplein_es_premium)
        hasta = comercial.suplein_premium_hasta if premium else False
        return premium, hasta or False, int(comercial.suplein_puntos_saldo or 0)

    @api.model
    def _sincronizar_clientes(self, partner_ids=None):
        """Encola el estado de los contactos enlazados cuyo Premium, vigencia o saldo cambió.

        :param partner_ids: contactos afectados (se amplía a los enlazados de su misma entidad
            comercial); None = todos los contactos enlazados.
        """
        Partner = self.env["res.partner"]
        dominio = [("medusa_customer_id", "!=", False)]
        if partner_ids is not None:
            base = Partner.with_context(active_test=False).browse(partner_ids).exists()
            if not base:
                return {"encolados": 0, "sin_cambio": 0}
            dominio += ["|", ("id", "in", base.ids),
                        ("commercial_partner_id", "in", base.commercial_partner_id.ids)]
        enlazados = Partner.search(dominio)
        fotos = {f.partner_id.id: f for f in self.search([("partner_id", "in", enlazados.ids)])}
        stats = {"encolados": 0, "sin_cambio": 0}
        for partner in enlazados:
            premium, hasta, saldo = self._estado_cliente(partner)
            foto = fotos.get(partner.id)
            if (foto and foto.medusa_customer_id == partner.medusa_customer_id
                    and foto.is_premium == premium and (foto.premium_until or False) == hasta
                    and foto.points_balance == saldo):
                stats["sin_cambio"] += 1
                continue
            self._encolar_cambio(foto, partner, premium, hasta, saldo)
            stats["encolados"] += 1
        if stats["encolados"]:
            _logger.info("Puente Medusa: clientes, %s estados encolados, %s sin cambio.",
                         stats["encolados"], stats["sin_cambio"])
        return stats

    @api.model
    def _encolar_cambio(self, foto, partner, premium, hasta, saldo):
        medusa_id = partner.medusa_customer_id
        # La revisión sigue a la cuenta web, no al contacto: si el id de Medusa pasa de un contacto
        # provisional al histórico (enlace por teléfono), Medusa debe recibir una revisión mayor.
        revision = max(self.search([("medusa_customer_id", "=", medusa_id)]).mapped("revision")
                       + [foto.revision if foto else 0]) + 1
        hasta_iso = fields.Date.to_string(hasta) if hasta else None
        payload = {
            "medusa_customer_id": medusa_id,
            "is_premium": premium,
            "premium_until": hasta_iso,
            "points_balance": saldo,
            "revision": revision,
        }
        dedupe_key = "customer:%s:r%s:p%s:u%s:b%s" % (
            medusa_id, revision, int(premium), (hasta_iso or "none").replace("-", ""), saldo)
        Outbox = self.env["suplein.medusa.outbox"]
        evento = Outbox._encolar(EVENT_TYPE_CLIENTE, dedupe_key, payload)
        obsoletos = Outbox.search([
            ("event_type", "=", EVENT_TYPE_CLIENTE),
            ("state", "in", ("pendiente", "error")),
            ("dedupe_key", "=like", "customer:%s:r%%" % medusa_id),
            ("id", "!=", evento.id),
        ])
        if obsoletos:
            obsoletos.write({"state": "descartado", "next_retry_at": False,
                             "last_error": "Reemplazado por la revisión %s" % revision})
        vals = {
            "medusa_customer_id": medusa_id, "is_premium": premium, "premium_until": hasta,
            "points_balance": saldo, "revision": revision, "last_outbox_id": evento.id,
            "last_change_at": fields.Datetime.now(),
        }
        if foto:
            foto.write(vals)
        else:
            self.create(dict(vals, partner_id=partner.id))
        return evento

    # ------------------------------------------------------------------
    # Disparadores
    # ------------------------------------------------------------------
    @api.model
    def _sincronizar_desde_evento(self, partner_ids):
        """Disparo en línea (cambio de Premium/enlace o movimiento de puntos). Nunca bloquea."""
        if not partner_ids:
            return False
        Snapshot = self._entorno_puente()
        if Snapshot is None:
            return False
        try:
            with self.env.cr.savepoint():
                return Snapshot._sincronizar_clientes(list(partner_ids))
        except Exception as exc:  # noqa: BLE001 - jamás debe impedir una venta o un movimiento
            _logger.warning("Puente Medusa: no se pudo encolar el estado de cliente (%s); "
                            "el cron diario lo cuadrará.", type(exc).__name__)
            return False

    @api.model
    def _cron_premium_y_clientes(self):
        """Cron diario: retira/activa Premium según la vigencia y cuadra el estado de todos los
        contactos enlazados con Medusa. Corre como el usuario técnico."""
        Snapshot = self._entorno_puente()
        if Snapshot is None:
            _logger.warning("Puente Medusa: falta el usuario técnico; cron de Premium omitido.")
            return {"omitido": True}
        # La vigencia Premium se alinea con el usuario del cron (o el admin del botón): incluye
        # clientes de mostrador no enlazados, que el usuario técnico ya no puede escribir (SEC-12).
        Partner = self.env["res.partner"]
        hoy = hoy_colombia()
        con_vigencia = Partner.search(["|", ("suplein_premium_desde", "!=", False),
                                       ("suplein_premium_hasta", "!=", False)])
        cambiados = con_vigencia._suplein_premium_alinear(hoy)
        stats = Snapshot._sincronizar_clientes()
        stats.update({"omitido": False, "premium_actualizados": len(cambiados)})
        if cambiados:
            _logger.info("Puente Medusa: Premium alineado en %s contactos por vigencia.", len(cambiados))
        return stats

    @api.model
    def _accion_sincronizar_manual(self):
        """Botón «Sincronizar clientes a outbox» (solo administradores)."""
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Solo un administrador puede forzar la sincronización de clientes."))
        stats = self._cron_premium_y_clientes()
        if stats.get("omitido"):
            mensaje, tipo = _("Sincronización omitida: falta el usuario técnico."), "warning"
        else:
            mensaje = _("%(enc)s clientes encolados, %(sin)s sin cambios, %(prem)s Premium alineados.",
                        enc=stats["encolados"], sin=stats["sin_cambio"], prem=stats["premium_actualizados"])
            tipo = "success"
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": _("Clientes → cola de salida Medusa"), "message": mensaje,
                       "type": tipo, "sticky": False},
        }
