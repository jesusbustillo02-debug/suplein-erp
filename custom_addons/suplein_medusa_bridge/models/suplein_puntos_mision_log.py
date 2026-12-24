# -*- coding: utf-8 -*-
"""Misiones de puntos, referidos y regalo de cumpleaños (Fase 2A).

- Cada premio es una fila de `suplein.puntos.mision.log` con su movimiento (tipo `ajuste`) en el
  libro de puntos. `UNIQUE(partner_id, mission_key)` hace imposible cobrar dos veces lo mismo.
- `partner_id` es siempre la entidad comercial: la dueña del saldo. Dos contactos web de la misma
  entidad no cobran la misma misión dos veces.
- Concurrencia: se bloquea al cliente con `suplein.medusa.points.lock` antes de revisar y pagar;
  dos reclamos simultáneos chocan por serialización y el segundo se reintenta ya con el primero.
- Los montos y enlaces se editan en Ajustes → Ventas (`suplein.mission.*`). Una misión en 0 puntos
  queda desactivada. Cambiarlos no toca lo ya pagado.
- El saldo nuevo sale hacia Medusa como `customer.state.updated` al crear el movimiento.
"""
import calendar
import logging
import threading

from psycopg2.errors import UniqueViolation

from odoo import _, api, fields, models
from odoo.exceptions import AccessError

from .res_partner import hoy_colombia
from .sale_order_cliente import ESTADOS_CONFIRMADOS

_logger = logging.getLogger(__name__)

PARAMETRO = "suplein.mission."
# Mismos valores que data/suplein_misiones_data.xml; se usan si alguien borra el parámetro.
VALORES_DEFECTO = {
    "profile_points": 2000,
    "wa_channel_points": 1000,
    "wa_channel_url": "https://whatsapp.com/channel/0029Vb6w6292phHN7U3HZ81G",
    "wa_channel_code": "CANALSUPLEIN",
    "ig_follow_points": 1000,
    "ig_url": "https://www.instagram.com/suplein.co/",
    "google_review_points": 1500,
    "google_review_url": "https://g.page/r/CaoW8AIPLj41EBM/review",
    "referral_points": 5000,
    "birthday_points": 3000,
}
# Misión -> (parámetro de puntos, parámetro del enlace, motivo del movimiento)
MISIONES = {
    "profile_complete": ("profile_points", None, "Misión: perfil completo"),
    "wa_channel": ("wa_channel_points", "wa_channel_url", "Misión: canal de WhatsApp"),
    "ig_follow": ("ig_follow_points", "ig_url", "Misión: seguir en Instagram"),
    "google_review": ("google_review_points", "google_review_url", "Misión: reseña en Google"),
    "referral": ("referral_points", None, "Referido: primera compra entregada"),
    "birthday": ("birthday_points", None, "Regalo de cumpleaños"),
}
# Las demás se acreditan solas (entrega del pedido del amigo / cron de cumpleaños).
RECLAMABLES = ("profile_complete", "wa_channel", "ig_follow", "google_review")


def normalizar_codigo(valor):
    """' canal suplein ' -> 'CANALSUPLEIN'."""
    return "".join((valor or "").split()).upper()


class SupleinPuntosMisionLog(models.Model):
    _name = "suplein.puntos.mision.log"
    _description = "Misión de puntos acreditada"
    _order = "id desc"
    _rec_name = "mission_key"

    partner_id = fields.Many2one("res.partner", string="Cliente", required=True, readonly=True, index=True,
                                 ondelete="restrict")
    mission_key = fields.Char(string="Clave", required=True, readonly=True,
                              help="Identifica el premio: una fila por cliente y clave.")
    mission_type = fields.Selection(
        [("profile_complete", "Perfil completo"), ("wa_channel", "Canal de WhatsApp"),
         ("ig_follow", "Instagram"), ("google_review", "Reseña en Google"), ("referral", "Referido"),
         ("birthday", "Cumpleaños")], string="Misión", required=True, readonly=True, index=True)
    points_awarded = fields.Integer(string="Puntos", required=True, readonly=True)
    movimiento_id = fields.Many2one("suplein.puntos.movimiento", string="Movimiento", required=True,
                                    readonly=True, ondelete="restrict")
    claimed_at = fields.Datetime(string="Acreditada el", required=True, readonly=True,
                                 default=fields.Datetime.now)

    _sql_constraints = [
        ("partner_mission_unique", "UNIQUE(partner_id, mission_key)", "El cliente ya cobró esta misión."),
        ("points_positivos", "CHECK(points_awarded > 0)", "Una misión acreditada debe dar puntos."),
    ]

    def write(self, vals):
        raise AccessError(_("Las misiones acreditadas no se modifican."))

    # ------------------------------------------------------------------
    # Configuración
    # ------------------------------------------------------------------
    @api.model
    def _suplein_parametro(self, nombre):
        # sudo solo para leer `suplein.mission.*`: el puente no tiene acceso a los parámetros.
        return self.env["ir.config_parameter"].sudo().get_param(PARAMETRO + nombre) or VALORES_DEFECTO[nombre]

    @api.model
    def _suplein_puntos_mision(self, mission_type):
        nombre = MISIONES[mission_type][0]
        try:
            return max(0, int(self._suplein_parametro(nombre)))
        except ValueError:
            _logger.error("Misiones: el parámetro %s%s no es un número entero.", PARAMETRO, nombre)
            return 0

    # ------------------------------------------------------------------
    # Acreditación
    # ------------------------------------------------------------------
    @api.model
    def _suplein_acreditada(self, partner, mission_key):
        return bool(self.search_count([("partner_id", "=", partner.commercial_partner_id.id),
                                       ("mission_key", "=", mission_key)], limit=1))

    @api.model
    def _suplein_acreditar(self, partner, mission_type, mission_key, detalle=""):
        """Paga una misión una sola vez. Quien llama ya comprobó que el cliente cumple.

        :returns: la fila creada, o vacío si ya estaba pagada o la misión está en 0 puntos."""
        comercial = partner.commercial_partner_id
        puntos = self._suplein_puntos_mision(mission_type)
        if not puntos:
            return self.browse()
        self.env["suplein.medusa.points.lock"]._bloquear(comercial.id)
        if self._suplein_acreditada(comercial, mission_key):
            return self.browse()
        try:
            with self.env.cr.savepoint():
                movimiento = self.env["suplein.puntos.movimiento"]._suplein_crear_interno({
                    "partner_id": comercial.id,
                    "company_id": self.env.company.id,
                    "tipo": "ajuste",
                    "puntos": puntos,
                    "fecha": hoy_colombia(),
                    "motivo": MISIONES[mission_type][2] + detalle,
                })
                return self.create({
                    "partner_id": comercial.id, "mission_key": mission_key, "mission_type": mission_type,
                    "points_awarded": puntos, "movimiento_id": movimiento.id,
                })
        except UniqueViolation:
            return self.browse()  # el savepoint también deshizo el movimiento

    # ------------------------------------------------------------------
    # Elegibilidad
    # ------------------------------------------------------------------
    @api.model
    def _suplein_perfil_faltante(self, partner):
        return [campo for campo, completo in (
            ("phone_verified", partner.suplein_phone_verified),
            ("address", self._suplein_tiene_direccion(partner)),
            ("birthday", partner.suplein_birthday)) if not completo]

    @api.model
    def _suplein_tiene_direccion(self, partner):
        return bool((partner.street or "").strip() and (partner.city or "").strip())

    @api.model
    def _suplein_motivo_bloqueo(self, partner, mission_id):
        """'' si el cliente puede reclamar la misión; si no, el código de error de la API."""
        if not self._suplein_puntos_mision(mission_id):
            return "mission_disabled"
        if mission_id == "profile_complete" and self._suplein_perfil_faltante(partner):
            return "profile_incomplete"
        # Un celular verificado pertenece a una sola cuenta web: frena las cuentas falsas.
        if mission_id in ("wa_channel", "ig_follow") and not partner.suplein_phone_verified:
            return "phone_not_verified"
        if mission_id == "google_review" and not partner._suplein_tiene_entrega():
            return "delivered_order_required"
        return ""

    @api.model
    def _suplein_recibe_cumpleanos(self, partner):
        """Clientes con alguna compra confirmada, o cuentas web con el teléfono verificado."""
        return bool(partner.medusa_customer_id and partner.suplein_phone_verified) or partner._suplein_tiene_compras()

    @api.model
    def _suplein_evaluar_perfil(self, partner):
        """Acredita `profile_complete` si el contacto ya cumple."""
        if self._suplein_motivo_bloqueo(partner, "profile_complete"):
            return self.browse()
        return self._suplein_acreditar(partner, "profile_complete", "profile_complete")

    # ------------------------------------------------------------------
    # Referidos
    # ------------------------------------------------------------------
    @api.model
    def _suplein_acreditar_referido(self, order_id):
        """Premia al referente si `order_id` es la primera compra entregada de su amigo.

        No hay premio si el pedido es de un embajador (ya se paga comisión), si el referente es
        embajador activo o si ambos son la misma persona. Un amigo premia una sola vez, aunque su
        primer pedido se cancele después."""
        # sudo de lectura: la compra puede ser manual, invisible para el puente por ir.rule.
        order = self.env["sale.order"].sudo().browse(order_id)
        if order.suplein_ambassador_id or not order._suplein_entregado_real():
            return self.browse()
        amigo = self.env["res.partner"].browse(order.partner_id.id)
        comercial = amigo.commercial_partner_id
        referente = amigo.suplein_referred_by_id or comercial.suplein_referred_by_id
        if not referente.active or referente._suplein_es_embajador_activo() \
                or amigo._suplein_es_misma_persona(referente):
            return self.browse()
        otras = order._suplein_ordenes_cliente(comercial) - order
        if any(otra._suplein_entregado_real() for otra in otras):
            return self.browse()
        if self.search_count([("mission_key", "in", ["referral:%s" % otra.id for otra in otras])], limit=1):
            return self.browse()
        return self._suplein_acreditar(referente, "referral", "referral:%s" % order.id, " (%s)" % order.name)

    @api.model
    def _suplein_resumen_referidos(self, partner):
        premios = self.search([("partner_id", "=", partner.commercial_partner_id.id),
                               ("mission_type", "=", "referral")])
        amigos = self.env["res.partner"].search([("suplein_referred_by_id", "=", partner.id)])
        return {
            "completed": len(premios),
            # Amigos que aún no reciben su primera compra: los que todavía pueden dar premio.
            "pending": len(amigos.filtered(lambda a: not a._suplein_tiene_entrega())),
            "total_points_earned": sum(premios.mapped("points_awarded")),
        }

    # ------------------------------------------------------------------
    # Endpoints (corren como el usuario técnico)
    # ------------------------------------------------------------------
    @api.model
    def _suplein_cliente(self, medusa_customer_id):
        return self.env["res.partner"].search([("medusa_customer_id", "=", medusa_customer_id)], limit=1)

    @api.model
    def _suplein_estado_mision(self, partner, mission_id, embajador):
        estado, motivo = "available", None
        if mission_id == "referral":
            if embajador:
                estado, motivo = "disabled_for_ambassador", "active_ambassador"
            elif not self._suplein_puntos_mision(mission_id):
                estado, motivo = "locked", "mission_disabled"
        elif mission_id == "birthday":
            if self._suplein_acreditada(partner, "birthday:%s" % hoy_colombia().year):
                estado = "claimed"
            elif not self._suplein_puntos_mision(mission_id):
                estado, motivo = "locked", "mission_disabled"
            elif not partner.suplein_birthday:
                estado, motivo = "locked", "birthday_required"
            else:
                # Se acredita solo el día del cumpleaños: nunca se reclama.
                estado, motivo = "locked", ("credited_on_birthday" if self._suplein_recibe_cumpleanos(partner)
                                            else "phone_not_verified")
        elif self._suplein_acreditada(partner, mission_id):
            estado = "claimed"
        else:
            motivo = self._suplein_motivo_bloqueo(partner, mission_id) or None
            estado = "locked" if motivo else "available"
        parametro_url = MISIONES[mission_id][1]
        return {
            "id": mission_id,
            "points": self._suplein_puntos_mision(mission_id),
            "status": estado,
            "lock_reason": motivo,
            "action_url": self._suplein_parametro(parametro_url) if parametro_url else None,
            "requires_secret_code": mission_id == "wa_channel",
        }

    @api.model
    def _api_misiones(self, datos):
        partner = self._suplein_cliente(datos["medusa_customer_id"])
        if not partner:
            return 404, {"ok": False, "error": "customer_not_found"}
        embajador = partner._suplein_es_embajador_activo()
        return 200, {
            "ok": True,
            "points_balance": int(partner.commercial_partner_id.suplein_puntos_saldo),
            "phone_verified": partner.suplein_phone_verified,
            "birthday": partner._suplein_birthday_iso(),
            "has_address": self._suplein_tiene_direccion(partner),
            "has_delivered_order": partner._suplein_tiene_entrega(),
            "is_active_ambassador": embajador,
            "referral_code": None if embajador else partner._suplein_asegurar_codigo_referido(),
            "referral_stats": self._suplein_resumen_referidos(partner),
            "missions": [self._suplein_estado_mision(partner, mision, embajador) for mision in MISIONES],
        }

    @api.model
    def _api_reclamar(self, datos):
        mision = datos["mission_id"]
        if mision not in RECLAMABLES:
            return 400, {"ok": False, "error": "invalid_mission"}
        partner = self._suplein_cliente(datos["medusa_customer_id"])
        if not partner:
            return 404, {"ok": False, "error": "customer_not_found"}
        if self._suplein_acreditada(partner, mision):
            return 409, {"ok": False, "error": "already_claimed"}
        motivo = self._suplein_motivo_bloqueo(partner, mision)
        if motivo:
            cuerpo = {"ok": False, "error": motivo}
            if motivo == "profile_incomplete":
                cuerpo["missing"] = self._suplein_perfil_faltante(partner)
            return 400, cuerpo
        if mision == "wa_channel" and normalizar_codigo(datos["secret_code"]) != normalizar_codigo(
                self._suplein_parametro("wa_channel_code")):
            return 400, {"ok": False, "error": "invalid_channel_code"}
        premio = self._suplein_acreditar(partner, mision, mision)
        if not premio:
            return 409, {"ok": False, "error": "already_claimed"}
        return 200, {
            "ok": True, "mission_id": mision, "status": "claimed", "points_awarded": premio.points_awarded,
            "points_balance": int(partner.commercial_partner_id.suplein_puntos_saldo),
        }

    @api.model
    def _api_aplicar_referido(self, datos):
        partner = self._suplein_cliente(datos["medusa_customer_id"])
        if not partner:
            return 404, {"ok": False, "error": "customer_not_found"}
        codigo = datos["referral_code"]
        if self.env["suplein.embajador"]._suplein_resolver(slug=codigo, coupon_code=codigo)[0]:
            return 400, {"ok": False, "error": "ambassador_code_not_referral"}
        referente = self.env["res.partner"].search([("suplein_referral_code", "=", codigo)], limit=1) \
            if codigo else partner.browse()
        if not referente:
            return 404, {"ok": False, "error": "referral_code_not_found"}
        if referente._suplein_es_embajador_activo():
            return 400, {"ok": False, "error": "ambassador_code_not_referral"}
        # Con la fila bloqueada, dos solicitudes simultáneas no asignan dos referentes.
        self.env["suplein.puntos.movimiento"]._suplein_bloquear_clientes(partner.ids)
        if partner._suplein_es_misma_persona(referente):
            return 400, {"ok": False, "error": "self_referral_not_allowed"}
        if partner.suplein_referred_by_id:
            return 409, {"ok": False, "error": "already_referred"}
        if partner._suplein_tiene_compras():
            return 409, {"ok": False, "error": "has_confirmed_orders"}
        partner.write({"suplein_referred_by_id": referente.id})
        return 200, {"ok": True, "applied": True}

    # ------------------------------------------------------------------
    # Cumpleaños
    # ------------------------------------------------------------------
    @api.model
    def _cron_cumpleanos(self, hoy=None):
        """Cron diario (fecha de Colombia). Idempotente: una fila `birthday:<año>` por cliente.

        Una cuenta web sin compras necesita el teléfono verificado.
        Quien nació el 29 de febrero lo recibe el 28 en años no bisiestos."""
        Log = self.env["suplein.medusa.customer.snapshot"]._entorno_puente(self._name)
        if Log is None:
            _logger.warning("Puente Medusa: falta el usuario técnico; regalos de cumpleaños omitidos.")
            return 0
        hoy = hoy or hoy_colombia()
        dias = {(hoy.month, hoy.day)}
        if (hoy.month, hoy.day) == (2, 28) and not calendar.isleap(hoy.year):
            dias.add((2, 29))
        cumplen = Log.env["res.partner"].search([("suplein_birthday", "!=", False)]).filtered(
            lambda p: (p.suplein_birthday.month, p.suplein_birthday.day) in dias)
        auto_commit = not getattr(threading.current_thread(), "testing", False)
        acreditados = 0
        for partner in cumplen:
            try:
                with self.env.cr.savepoint():
                    if Log._suplein_recibe_cumpleanos(partner):
                        acreditados += len(Log._suplein_acreditar(partner, "birthday", "birthday:%s" % hoy.year))
            except Exception as exc:  # noqa: BLE001 - un cliente no puede dejar sin regalo a los demás
                _logger.error("Misiones: cumpleaños del contacto id=%s sin acreditar (%s).",
                              partner.id, type(exc).__name__)
            if auto_commit:
                # Transacciones cortas: sin conflictos largos con ventas en curso.
                self.env.cr.commit()
        if cumplen:
            _logger.info("Misiones: %s cumpleaños hoy, %s regalos acreditados.", len(cumplen), acreditados)
        return acreditados
