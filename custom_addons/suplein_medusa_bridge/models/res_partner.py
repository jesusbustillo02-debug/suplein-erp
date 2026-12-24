# -*- coding: utf-8 -*-
"""Enlace de contactos con Medusa y vigencia de Suplein Premium (Fase 3).

- `medusa_customer_id`: id del cliente en Medusa. Índice único parcial en PostgreSQL. Solo lo
  asignan el usuario técnico del puente, administradores o el superusuario.
- `suplein_premium_desde` / `suplein_premium_hasta`: vigencia de la membresía (fechas inclusivas,
  hora de Colombia). Cuando hay fechas, `suplein_es_premium` (de `suplein_puntos`) se alinea solo:
  `desde <= hoy <= hasta`. Sin fechas, el flag conserva su valor manual (compatibilidad).
- Cualquier cambio de Premium, del enlace o del saldo de puntos de un contacto enlazado se encola
  hacia Medusa (`customer.state.updated`) como el usuario técnico; nunca bloquea la operación.
- Enlace seguro (SEC-03): aquí el teléfono nunca enlaza (sin OTP no prueba identidad; con OTP, ver
  `res_partner_cuenta.py`). Un contacto existente con saldo de puntos, Premium, usuario (portal o
  interno), perfil de embajador o historial de pedidos solo se enlaza por correo si Medusa envía `email_verified: true`; si no, se crea un contacto web aparte y queda nota para revisión.
- Alcance del puente (SEC-12): una `ir.rule` limita la escritura del usuario técnico a contactos
  de entidades comerciales enlazadas con Medusa. Enlazar un contacto existente ya validado es la
  única escritura fuera de ese alcance (sudo acotado en `_medusa_enlazar`).
"""
import logging
import unicodedata
from datetime import datetime

import pytz

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.tools.sql import index_exists

from ..customer_payload import MEDUSA_CUSTOMER_ID_RE
from .sale_order_cliente import ESTADOS_HISTORIAL
from .suplein_medusa_evento import RevisionManual

_logger = logging.getLogger(__name__)

SUPLEIN_TZ = "America/Bogota"
MEDUSA_ID_UNIQUE_INDEX = "suplein_res_partner_medusa_customer_id_uniq"
CAMPOS_PREMIUM_FECHAS = ("suplein_premium_desde", "suplein_premium_hasta")
CAMPOS_ESTADO_CLIENTE = ("suplein_es_premium", "medusa_customer_id") + CAMPOS_PREMIUM_FECHAS
BRIDGE_GROUP_XMLID = "suplein_medusa_bridge.group_medusa_bridge_integration"


def hoy_colombia():
    """Fecha de hoy en Barranquilla (independiente de la zona del usuario o del servidor)."""
    return datetime.now(pytz.timezone(SUPLEIN_TZ)).date()


class ResPartner(models.Model):
    _inherit = "res.partner"

    medusa_customer_id = fields.Char(
        string="ID de cliente en Medusa", copy=False, index=True, readonly=True,
        help="Enlace con el cliente de la tienda web. Lo asigna el puente; es único.")
    suplein_premium_desde = fields.Date(
        string="Premium desde", copy=False, readonly=True, tracking=True,
        help="Inicio de la vigencia de Suplein Premium (inclusive, hora de Colombia).")
    suplein_premium_hasta = fields.Date(
        string="Premium hasta", copy=False, readonly=True, tracking=True,
        help="Fin de la vigencia de Suplein Premium (inclusive). Se extiende al comprar "
             "SUPLEIN-PREMIUM-ANUAL; el cron diario retira el nivel al vencer.")

    def init(self):
        super().init()
        if not index_exists(self.env.cr, MEDUSA_ID_UNIQUE_INDEX):
            # SQL estático (sin interpolación): un id de Medusa enlaza a un solo contacto.
            self.env.cr.execute("""
                CREATE UNIQUE INDEX suplein_res_partner_medusa_customer_id_uniq
                    ON res_partner (medusa_customer_id)
                 WHERE medusa_customer_id IS NOT NULL AND medusa_customer_id != ''
            """)

    @api.model
    def _commercial_fields(self):
        # La vigencia se gestiona en la entidad comercial, igual que `suplein_es_premium`.
        return super()._commercial_fields() + list(CAMPOS_PREMIUM_FECHAS)

    @api.constrains("medusa_customer_id")
    def _check_medusa_customer_id(self):
        for partner in self:
            if partner.medusa_customer_id and not MEDUSA_CUSTOMER_ID_RE.match(partner.medusa_customer_id):
                raise ValidationError(_("ID de cliente de Medusa con formato inválido."))

    @api.constrains("suplein_premium_desde", "suplein_premium_hasta")
    def _check_suplein_premium_fechas(self):
        for partner in self:
            desde, hasta = partner.suplein_premium_desde, partner.suplein_premium_hasta
            if desde and hasta and desde > hasta:
                raise ValidationError(_("La vigencia Premium no puede terminar antes de empezar."))

    # ------------------------------------------------------------------
    # Escrituras
    # ------------------------------------------------------------------
    @api.model
    def _suplein_es_operador_puente(self):
        return self.env.su or self.env.user.has_group("base.group_system") \
            or self.env.user.has_group(BRIDGE_GROUP_XMLID)

    def _suplein_check_enlace_medusa(self):
        if self._suplein_es_operador_puente():
            return
        raise AccessError(_("Solo el puente con Medusa o un administrador puede enlazar contactos con Medusa."))

    @api.model_create_multi
    def create(self, vals_list):
        if any(vals.get("medusa_customer_id") for vals in vals_list):
            self._suplein_check_enlace_medusa()
        partners = super().create(vals_list)
        con_fechas = partners.filtered(lambda p: p.suplein_premium_desde or p.suplein_premium_hasta)
        if con_fechas:
            con_fechas._suplein_premium_alinear()
        enlazados = partners.filtered("medusa_customer_id")
        if enlazados:
            self.env["suplein.medusa.customer.snapshot"]._sincronizar_desde_evento(enlazados.ids)
        return partners

    def write(self, vals):
        if "medusa_customer_id" in vals:
            self._suplein_check_enlace_medusa()
        res = super().write(vals)
        if any(campo in vals for campo in CAMPOS_PREMIUM_FECHAS):
            self._suplein_premium_alinear()
        if any(campo in vals for campo in CAMPOS_ESTADO_CLIENTE):
            self.env["suplein.medusa.customer.snapshot"]._sincronizar_desde_evento(self.ids)
        return res

    # ------------------------------------------------------------------
    # Vigencia Premium
    # ------------------------------------------------------------------
    def _suplein_premium_escribir_vigencia(self, vals):
        """Escritura de la vigencia Premium desde la bitácora de activaciones.

        La compra de SUPLEIN-PREMIUM-ANUAL también ocurre en mostrador, para clientes no
        enlazados con Medusa, que el usuario técnico ya no puede escribir (SEC-12). sudo acotado
        a estos campos y al cliente de la orden; cualquier otra clave se rechaza."""
        permitidos = set(CAMPOS_PREMIUM_FECHAS) | {"suplein_es_premium"}
        if set(vals) - permitidos:
            raise AccessError(_("Solo se puede escribir la vigencia Premium por esta vía."))
        return self.sudo().write(vals)

    def _suplein_premium_esperado(self, hoy=None):
        """True/False según la vigencia; None si el contacto no tiene fechas (valor manual)."""
        self.ensure_one()
        desde, hasta = self.suplein_premium_desde, self.suplein_premium_hasta
        if not desde and not hasta:
            return None
        hoy = hoy or hoy_colombia()
        return (not desde or desde <= hoy) and (not hasta or hoy <= hasta)

    def _suplein_premium_alinear(self, hoy=None):
        """Escribe `suplein_es_premium` solo donde difiere de la vigencia. Devuelve los cambiados."""
        hoy = hoy or hoy_colombia()
        activar = self.browse()
        retirar = self.browse()
        for partner in self:
            esperado = partner._suplein_premium_esperado(hoy)
            if esperado is True and not partner.suplein_es_premium:
                activar |= partner
            elif esperado is False and partner.suplein_es_premium:
                retirar |= partner
        if activar:
            activar.write({"suplein_es_premium": True})
        if retirar:
            retirar.write({"suplein_es_premium": False})
        return activar | retirar

    def _suplein_medusa_motivo_proteccion(self):
        """Por qué este contacto no se enlaza con un correo sin verificar ('' si no hay motivo).
        Sin datos personales: se usa en el resultado del evento."""
        self.ensure_one()
        comercial = self.commercial_partner_id
        if (comercial | self).filtered(lambda p: p.suplein_puntos_saldo > 0):
            return "saldo de puntos"
        if comercial.suplein_es_premium or comercial.suplein_premium_hasta:
            return "Premium"
        if (comercial | self).with_context(active_test=False).user_ids:
            return "usuario con acceso"
        if self.env["suplein.embajador"].search_count([("partner_id", "in", (comercial | self).ids)], limit=1):
            # Enlazarlo daría control sobre su usuario, su código y sus comisiones.
            return "perfil de embajador"
        if self.env["sale.order"]._suplein_ordenes_cliente(comercial, ESTADOS_HISTORIAL, limit=1):
            # Enlazarlo mostraría sus compras en `customers/orders-history` (Fase 2A).
            return "historial de pedidos"
        return ""

    @api.model
    def _medusa_crear_contacto(self, cliente):
        vals = {
            "name": cliente["name"],
            "email": cliente["email"] or False,
            "phone": cliente["phone"] or False,
            "company_type": "person",
            "medusa_customer_id": cliente["medusa_customer_id"],
        }
        if "customer_rank" in self._fields:
            vals["customer_rank"] = 1
        if cliente.get("birthday"):
            vals["suplein_birthday"] = cliente["birthday"]
        vals.update(self._medusa_vals_direccion(cliente["address"]))
        return self.create(vals)

    # ------------------------------------------------------------------
    # Alta / enlace desde Medusa (evento customer.upsert)
    # ------------------------------------------------------------------
    @api.model
    def _medusa_vals_direccion(self, direccion):
        vals = {}
        for origen, destino in (("address_1", "street"), ("address_2", "street2"),
                                ("city", "city"), ("postal_code", "zip")):
            if direccion.get(origen):
                vals[destino] = direccion[origen]
        pais = self.env["res.country"]
        if direccion.get("country_code"):
            pais = pais.search([("code", "=", direccion["country_code"])], limit=1)
            if pais:
                vals["country_id"] = pais.id
        provincia = direccion.get("province")
        pais_estado = pais or self.env.company.country_id
        if provincia and pais_estado:
            clave = _sin_tildes(provincia)
            for estado in self.env["res.country.state"].search([("country_id", "=", pais_estado.id)]):
                if clave in (_sin_tildes(estado.name), _sin_tildes(estado.code)):
                    vals["state_id"] = estado.id
                    vals.setdefault("country_id", pais_estado.id)
                    break
        return vals

    @api.model
    def _medusa_candidato_unico(self, candidatos, criterio, medusa_id):
        """Un único contacto (por entidad comercial) o None. Varios -> revisión manual, sin fusionar."""
        if not candidatos:
            return None
        comerciales = candidatos.commercial_partner_id
        if len(comerciales) > 1:
            raise RevisionManual(
                "Posible duplicado: %s contactos coinciden por %s (ids %s). No se fusiona ni se "
                "sobrescribe; revisar manualmente." % (len(comerciales), criterio,
                                                        ", ".join(str(i) for i in sorted(comerciales.ids))))
        if comerciales.medusa_customer_id and comerciales.medusa_customer_id != medusa_id:
            raise RevisionManual(
                "El contacto id %s (coincide por %s) ya está enlazado a otro cliente de Medusa; "
                "revisar manualmente." % (comerciales.id, criterio))
        return comerciales

    def _medusa_enlazar(self, cliente):
        """Enlaza un contacto existente: asigna el id de Medusa y solo completa campos vacíos.

        El llamador ya validó el candidato (único por correo, sin otro enlace, y sin protección o
        con correo verificado). sudo acotado a esta escritura: la regla del puente (SEC-12) no deja
        escribir contactos aún no enlazados, y estos `vals` solo traen el id y campos vacíos."""
        self.ensure_one()
        vals = {"medusa_customer_id": cliente["medusa_customer_id"]}
        if cliente["email"] and not self.email:
            vals["email"] = cliente["email"]
        if cliente["phone"] and not self.phone and not self.mobile:
            vals["phone"] = cliente["phone"]
        if cliente.get("birthday") and not self.suplein_birthday:
            vals["suplein_birthday"] = cliente["birthday"]
        if cliente["address"] and not self.street and not self.city:
            vals.update(self._medusa_vals_direccion(cliente["address"]))
        self.sudo().write(vals)

    @api.model
    def _medusa_upsert_cliente(self, cliente):
        """Emparejamiento estricto: id de Medusa -> correo normalizado -> alta nueva. Nunca fusiona
        contactos ni enlaza por teléfono. Un contacto protegido (saldo, Premium o usuario) solo se
        enlaza con `email_verified`; si no, se crea un contacto web aparte (SEC-03).

        :param cliente: dict de `customer_payload.normalizar_cliente`.
        :returns: (contacto, resultado sin datos personales)
        :raises RevisionManual: coincidencias ambiguas o conflictos de enlace.
        """
        medusa_id = cliente["medusa_customer_id"]
        enlazado = self.with_context(active_test=False).search([("medusa_customer_id", "=", medusa_id)], limit=1)
        if enlazado:
            if not enlazado.active:
                raise RevisionManual("El contacto enlazado (id %s) está archivado; revisar manualmente."
                                     % enlazado.id)
            vals = {}
            for campo in ("name", "email", "phone"):
                if cliente[campo] and cliente[campo] != (enlazado[campo] or ""):
                    vals[campo] = cliente[campo]
            if "email" in vals and not cliente["email_verified"] \
                    and enlazado.with_context(active_test=False).user_ids:
                # El correo de un contacto con usuario es su vía de recuperación de contraseña.
                vals.pop("email")
            if cliente.get("birthday") and cliente["birthday"] != enlazado.suplein_birthday:
                vals["suplein_birthday"] = cliente["birthday"]
            if cliente["address"]:
                vals.update(self._medusa_vals_direccion(cliente["address"]))
            if vals:
                enlazado.write(vals)
            return enlazado, "Actualizado (ya enlazado por id de Medusa)"

        if cliente["email"]:
            partner = self._medusa_candidato_unico(
                self.search([("email_normalized", "=", cliente["email"])]), "correo", medusa_id)
            if partner:
                motivo = partner._suplein_medusa_motivo_proteccion()
                if motivo and not cliente["email_verified"]:
                    nuevo = self._medusa_crear_contacto(cliente)
                    nuevo._message_log(body=_(
                        "Contacto web creado aparte: su correo coincide con el contacto id %(id)s, "
                        "protegido por %(motivo)s, y Medusa no certificó el correo. Verificar la "
                        "identidad antes de enlazarlo manualmente.", id=partner.id, motivo=motivo))
                    return nuevo, ("Contacto nuevo creado (revisión: el correo coincide con el "
                                   "contacto id %s, protegido por %s; sin correo verificado no se "
                                   "enlaza)" % (partner.id, motivo))
                partner._medusa_enlazar(cliente)
                return partner, "Enlazado por correo"

        return self._medusa_crear_contacto(cliente), "Contacto nuevo creado"


def _sin_tildes(texto):
    texto = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in texto if not unicodedata.combining(c)).strip().lower()
