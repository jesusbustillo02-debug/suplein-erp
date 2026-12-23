# -*- coding: utf-8 -*-
"""Embajadores entre Odoo y Medusa.

Salida: `ambassador.updated`, con la foto completa del embajador, cada vez que cambia algo que la
tienda usa. Se encola como el usuario técnico, solo si difiere de la última foto encolada, y nunca
bloquea la operación; el cron diario cuadra lo demás (alias que vencen, cambio de correo o enlace).

Entrada (firmada con HMAC, como el usuario técnico): postulación, visita, cambio de usuario
y resumen para /cuenta. El resumen solo cubre pedidos web (ir.rule): un pedido manual jamás sale de Odoo.
"""
import json
import logging
from datetime import timedelta

from psycopg2.errors import UniqueViolation

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
from odoo.tools import email_normalize

from odoo.addons.suplein_embajadores.models.suplein_embajador import codigo_desde, slug_desde

from .res_partner import BRIDGE_GROUP_XMLID

_logger = logging.getLogger(__name__)

EVENT_TYPE_EMBAJADOR = "ambassador.updated"
CAMPOS_PUBLICADOS = frozenset({"state", "slug", "coupon_code", "display_name_public", "discount_percent",
                               "commission_rate"})
MAX_COMISIONES_RECIENTES = 20


def _iso(valor):
    """Datetime UTC de Odoo -> ISO 8601 con Z (o None)."""
    return valor.strftime("%Y-%m-%dT%H:%M:%SZ") if valor else None


class SupleinEmbajador(models.Model):
    _inherit = "suplein.embajador"

    medusa_customer_id = fields.Char(related="partner_id.medusa_customer_id", string="ID de cliente en Medusa")

    # ------------------------------------------------------------------
    # Salida: ambassador.updated
    # ------------------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        embajadores = super().create(vals_list)
        embajadores.filtered(lambda e: e.state != "pending")._suplein_medusa_publicar()
        return embajadores

    def write(self, vals):
        res = super().write(vals)
        if CAMPOS_PUBLICADOS & set(vals):
            self._suplein_medusa_publicar()
        return res

    def _suplein_medusa_payload(self):
        self.ensure_one()
        alias = self._suplein_alias_vigentes()
        return {
            "ambassador_id": self.id,
            "medusa_customer_id": self.medusa_customer_id or None,
            "email": email_normalize(self.partner_id.email or "") or None,
            "slug": self.slug or None,
            "previous_slugs": sorted({a.old_slug for a in alias if a.old_slug} - {self.slug}),
            "coupon_code": self.coupon_code or None,
            "previous_coupon_codes": sorted({a.old_coupon_code for a in alias if a.old_coupon_code}
                                            - {self.coupon_code}),
            "display_name": self.display_name_public or (self.slug and "@" + self.slug) or None,
            "state": self.state,
            "commission_rate": self.commission_rate,
            "discount_percent": self.discount_percent,
        }

    def _suplein_medusa_publicar(self, forzar=False):
        """Encola la foto de cada embajador que cambió. Nunca bloquea. Devuelve cuántos encoló."""
        Embajador = self.env["suplein.medusa.customer.snapshot"]._entorno_puente(self._name)
        if not self.ids or Embajador is None:
            return 0
        # Fuera del try: un dato inválido del usuario debe fallar aquí, no perderse en el aviso.
        self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                return sum(rec._suplein_medusa_encolar(forzar) for rec in Embajador.browse(self.ids))
        except Exception as exc:  # noqa: BLE001 - jamás bloquea aprobar, pausar o editar
            _logger.warning("Puente Medusa: no se pudo encolar el embajador (%s); el cron diario lo "
                            "cuadrará.", type(exc).__name__)
            return 0

    def _suplein_medusa_encolar(self, forzar=False):
        self.ensure_one()
        Outbox = self.env["suplein.medusa.outbox"]
        prefijo = "ambassador:%s:r" % self.id
        anteriores = Outbox.search([("event_type", "=", EVENT_TYPE_EMBAJADOR),
                                    ("dedupe_key", "=like", prefijo + "%")], order="id desc")
        ultimo = json.loads(anteriores[0].payload_json) if anteriores else {}
        revision = ultimo.pop("revision", 0) + 1
        payload = self._suplein_medusa_payload()
        if payload == ultimo and not forzar:
            return False
        evento = Outbox._encolar(EVENT_TYPE_EMBAJADOR, "%s%s" % (prefijo, revision),
                                 dict(payload, revision=revision))
        obsoletos = anteriores.filtered(lambda e: e.state in ("pendiente", "error") and e != evento)
        if obsoletos:
            obsoletos.write({"state": "descartado", "next_retry_at": False,
                             "last_error": "Reemplazado por la revisión %s" % revision})
        return True

    def action_reenviar_medusa(self):
        self._suplein_check_gerente()
        self._suplein_medusa_publicar(forzar=True)
        return True

    @api.model
    def _cron_publicar_medusa(self):
        """Cuadre diario: encola solo a quienes su foto cambió (p. ej. venció un alias)."""
        return self.search([("state", "!=", "pending")])._suplein_medusa_publicar()

    # ------------------------------------------------------------------
    # Entrada: postulación (evento ambassador.applied)
    # ------------------------------------------------------------------
    @api.model
    def _suplein_medusa_postular(self, partner, solicitud):
        """Crea o actualiza la solicitud. Nunca cambia a un embajador ya aprobado.

        :returns: (embajador, resultado sin datos personales)
        """
        vals = {campo: solicitud[campo] for campo in ("instagram_handle", "tiktok_handle", "city",
                                                      "whatsapp_phone", "notes") if solicitud[campo]}
        if solicitud["display_name"]:
            vals["display_name_public"] = solicitud["display_name"]
        embajador = self.search([("partner_id", "=", partner.id)], limit=1)
        if embajador.state in ("active", "paused"):
            return embajador, "Ya es embajador (id %s); la solicitud no cambia nada" % embajador.id
        # Usuario propuesto: solo si está libre; si no, lo define quien aprueba.
        propuesta = slug_desde(solicitud["desired_slug"] or solicitud["instagram_handle"]
                               or solicitud["tiktok_handle"])
        if propuesta and not embajador._suplein_motivo_slug(propuesta) \
                and not embajador._suplein_motivo_codigo(codigo_desde(propuesta)):
            vals["slug"] = propuesta
        nota = "" if vals.get("slug") or embajador.slug else "; usuario por definir"
        if not embajador:
            embajador = self.create(dict(vals, partner_id=partner.id))
            return embajador, "Solicitud de embajador creada (id %s%s)" % (embajador.id, nota)
        embajador.write(dict(vals, state="pending"))
        return embajador, "Solicitud de embajador actualizada (id %s%s)" % (embajador.id, nota)

    # ------------------------------------------------------------------
    # Entrada: consultas firmadas (status HTTP, cuerpo)
    # ------------------------------------------------------------------
    @api.model
    def _api_registrar_visita(self, datos):
        embajador = self._suplein_resolver(slug=datos["slug"])[0]
        if not embajador:
            return 404, {"ok": False, "error": "ambassador_not_found"}
        nueva = self.env["suplein.embajador.visita"]._suplein_registrar(
            embajador, datos["visitor_hash"], datos["landing_path"])[1]
        return 200, {"ok": True, "slug": embajador.slug, "coupon_code": embajador.coupon_code, "unique": nueva}

    def _suplein_proximo_cambio_usuario(self):
        """Fecha desde la que puede volver a cambiar de usuario, o False si ya puede."""
        self.ensure_one()
        if not self.slug_changed_at:
            return False
        proximo = self.slug_changed_at + timedelta(days=self.env.company.suplein_embajador_cooldown_dias)
        return proximo if proximo > fields.Datetime.now() else False

    @api.model
    def _api_resumen(self, datos):
        """Resumen para /cuenta (solo lectura). Las ventas son únicamente las de pedidos web: la
        ir.rule del usuario técnico oculta las comisiones de pedidos manuales."""
        if datos["medusa_customer_id"]:
            dominio = [("partner_id.medusa_customer_id", "=", datos["medusa_customer_id"])]
        else:
            dominio = [("partner_id.email_normalized", "=", datos["email"]),
                       ("partner_id.medusa_customer_id", "!=", False)]
        embajador = self.search(dominio, limit=2)
        if len(embajador) != 1:
            return 200, {"ok": True, "is_ambassador": False}
        publico = embajador._suplein_medusa_payload()
        proximo = embajador._suplein_proximo_cambio_usuario()
        comisiones = self.env["suplein.embajador.comision"].search(
            [("ambassador_id", "=", embajador.id)], order="create_date desc, id desc",
            limit=MAX_COMISIONES_RECIENTES)
        resumen = {
            "ok": True,
            "is_ambassador": True,
            **{campo: publico[campo] for campo in ("state", "slug", "coupon_code", "display_name",
                                                   "commission_rate", "discount_percent")},
            "can_change_username": embajador.state == "active" and not proximo,
            "next_username_change_at": _iso(proximo),
            "stats": {
                "visits": embajador.total_visits,
                "orders": embajador.total_orders,
                "conversion_rate": round(embajador.conversion_rate, 2),
                "pending_cop": round(embajador.commission_pending_cop),
                "approved_cop": round(embajador.commission_approved_cop),
                "paid_cop": round(embajador.commission_paid_cop),
            },
            # Sin datos del comprador: solo la referencia del pedido.
            "recent_commissions": [{
                "date": _iso(c.create_date),
                "order_ref": c.sale_order_id.medusa_display_id or c.sale_order_id.name,
                "source": c.attribution_source,
                "base_cop": round(c.commissionable_base_cop),
                "rate": c.commission_rate,
                "commission_cop": round(c.commission_amount_cop),
                "state": c.state,
            } for c in comisiones],
        }
        if embajador.state == "active":
            resumen["monthly_score"] = embajador._suplein_medusa_constancia()
        return 200, resumen

    def _suplein_medusa_constancia(self):
        """Constancia del mes en curso (hora de Colombia) para /cuenta. No escribe: si el equipo aún no
        ha registrado nada este mes, se calcula en memoria con las visitas y compras."""
        self.ensure_one()
        mes = self._suplein_meses_actuales()
        criterios = mes._suplein_criterios()
        for criterio in criterios.values():
            criterio["points"] = round(criterio["points"], 2)
        return {
            "period": mes.period_key,
            "period_label": mes.period_label,
            "score_percent": mes.score_percent,
            "threshold_percent": mes.threshold_percent,
            "eligible_for_redemption": mes.eligible_for_redemption,
            "redemption_state": mes.redemption_state,
            "ondemand_requested": mes.ondemand_requested,
            "criteria": criterios,
        }

    @api.model
    def _api_cambiar_usuario(self, datos):
        """Cambio de usuario desde /cuenta. Repetir la misma petición es inofensivo."""
        embajador = self.search([("partner_id.medusa_customer_id", "=", datos["medusa_customer_id"])], limit=1)
        if not embajador:
            return 404, {"ok": False, "error": "ambassador_not_found"}
        if embajador.state != "active":
            return 409, {"ok": False, "error": "not_active"}
        slug = self._suplein_normalizar_slug(datos["slug"])
        if slug != embajador.slug:
            motivo = embajador._suplein_motivo_slug(slug) or embajador._suplein_motivo_codigo(codigo_desde(slug))
            if motivo:
                return (409 if motivo == "taken" else 400), {"ok": False, "error": "slug_%s" % motivo}
            proximo = embajador._suplein_proximo_cambio_usuario()
            if proximo:
                return 429, {"ok": False, "error": "cooldown", "next_change_at": _iso(proximo)}
            vals = {"slug": slug, "slug_changed_at": fields.Datetime.now()}
            if embajador.display_name_public == "@%s" % embajador.slug:
                vals["display_name_public"] = "@%s" % slug
            try:
                with self.env.cr.savepoint():
                    embajador.write(vals)
            except (UniqueViolation, ValidationError):
                return 409, {"ok": False, "error": "slug_taken"}  # otro lo tomó al mismo tiempo
        payload = embajador._suplein_medusa_payload()
        return 200, {"ok": True, "slug": payload["slug"], "coupon_code": payload["coupon_code"],
                     "display_name": payload["display_name"], "previous_slugs": payload["previous_slugs"],
                     "next_change_at": _iso(embajador._suplein_proximo_cambio_usuario())}


class SupleinEmbajadorMes(models.Model):
    _inherit = "suplein.embajador.mes"

    @api.model
    def _suplein_dominio_comision_web(self):
        return [("suplein_es_web", "=", True)]


class SupleinEmbajadorComision(models.Model):
    _inherit = "suplein.embajador.comision"

    # Guardado en la comisión para que el puntaje mensual sea igual para todos: un vendedor no puede leer
    # los pedidos de otros, así que no serviría filtrar por el pedido.
    suplein_es_web = fields.Boolean(string="Pedido web", compute="_compute_suplein_es_web", store=True)

    @api.depends("sale_order_id.medusa_order_id")
    def _compute_suplein_es_web(self):
        for comision in self:
            comision.suplein_es_web = bool(comision.sale_order_id.medusa_order_id)

    @api.model
    def _suplein_operador_tecnico(self):
        """El usuario del puente escribe con sus propios permisos (ir.rule: solo pedidos web)."""
        return self.env.user.has_group(BRIDGE_GROUP_XMLID)
