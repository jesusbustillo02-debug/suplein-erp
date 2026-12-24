# -*- coding: utf-8 -*-
"""Cuenta web del cliente (Fase 2A): cumpleaños, teléfono verificado, referidos, enlace por
teléfono con OTP e historial de pedidos.

- El teléfono solo enlaza un contacto histórico cuando Medusa certifica el OTP (`otp_verified`).
  Sin OTP, `phone-lookup` responde estados, nunca datos del contacto encontrado.
- Cuenta «provisional»: el contacto que Medusa creó al registrarse y aún no tiene pedidos,
  movimientos de puntos, Premium, embajador ni usuario. Es lo único que se reemplaza por el
  histórico; si la cuenta web ya tiene algo de eso, el caso queda en revisión y no se fusiona.
- `suplein_phone_verified` se pierde solo cuando el contacto deja de tener alguno de sus celulares.
- Verificación, código y referente los escriben el puente o un administrador: dan puntos.
"""
import secrets

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.tools import email_normalize

from ..customer_payload import celular_colombia, cumpleanos_razonable
from .sale_order_cliente import ESTADOS_CONFIRMADOS, ESTADOS_HISTORIAL

CAMPOS_CUENTA = ("suplein_phone_verified", "suplein_phone_verified_at", "suplein_referral_code",
                 "suplein_referred_by_id")
CAMPOS_DIRECCION = ("street", "street2", "city", "zip", "state_id", "country_id")
# Sin 0/O, 1/I/L para que se pueda dictar.
ALFABETO_REFERIDO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
EVENT_TYPE_REVISION_TELEFONO = "customer.phone_link"


class ResPartner(models.Model):
    _inherit = "res.partner"

    suplein_birthday = fields.Date(string="Cumpleaños", copy=False,
                                   help="Da puntos una vez al año, el día del cumpleaños.")
    suplein_phone_verified = fields.Boolean(
        string="Teléfono verificado", default=False, copy=False, readonly=True, tracking=True,
        help="El cliente confirmó su celular con un código (OTP) en la tienda web.")
    suplein_phone_verified_at = fields.Datetime(string="Verificado el", copy=False, readonly=True)
    suplein_referral_code = fields.Char(string="Código de referido", copy=False, readonly=True)
    suplein_referred_by_id = fields.Many2one(
        "res.partner", string="Referido por", copy=False, readonly=True, index="btree_not_null",
        ondelete="set null", tracking=True,
        help="Se asigna una sola vez, antes de la primera compra confirmada.")

    def init(self):
        super().init()
        # SQL estático: un código identifica a un solo contacto.
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS suplein_res_partner_referral_code_uniq
                ON res_partner (suplein_referral_code)
             WHERE suplein_referral_code IS NOT NULL AND suplein_referral_code != ''
        """)

    @api.constrains("suplein_birthday")
    def _check_suplein_birthday(self):
        for partner in self:
            if partner.suplein_birthday and not cumpleanos_razonable(partner.suplein_birthday):
                raise ValidationError(_("El cumpleaños debe ser una fecha pasada (máximo 120 años)."))

    # ------------------------------------------------------------------
    # Escrituras
    # ------------------------------------------------------------------
    def _suplein_check_campos_cuenta(self):
        if not self._suplein_es_operador_puente():
            raise AccessError(_("La verificación del teléfono y los referidos solo los asigna el puente "
                                "con Medusa o un administrador."))

    def _suplein_check_referente(self, referente_id):
        for partner in self:
            actual = partner.suplein_referred_by_id.id
            if actual == (referente_id or False):
                continue
            if actual:
                raise ValidationError(_("Este cliente ya tiene un referente; no se puede cambiar."))
            if referente_id == partner.id:
                raise ValidationError(_("Un cliente no puede referirse a sí mismo."))
            if partner._suplein_tiene_compras():
                raise ValidationError(_("El referente se asigna antes de la primera compra confirmada."))

    @api.model_create_multi
    def create(self, vals_list):
        if any(vals.get(campo) for vals in vals_list for campo in CAMPOS_CUENTA):
            self._suplein_check_campos_cuenta()
        return super().create(vals_list)

    def write(self, vals):
        if any(campo in vals for campo in CAMPOS_CUENTA):
            self._suplein_check_campos_cuenta()
        if "suplein_referred_by_id" in vals:
            self._suplein_check_referente(vals["suplein_referred_by_id"])
        previos = {}
        if ("phone" in vals or "mobile" in vals) and "suplein_phone_verified" not in vals:
            previos = {p.id: p._suplein_celulares() for p in self if p.suplein_phone_verified}
        res = super().write(vals)
        perdidos = self.filtered(lambda p: previos.get(p.id, set()) - p._suplein_celulares())
        if perdidos:
            # Directo a super(): quien edita el teléfono no necesita permiso sobre la verificación.
            super(ResPartner, perdidos).write({"suplein_phone_verified": False,
                                               "suplein_phone_verified_at": False})
        return res

    # ------------------------------------------------------------------
    # Consultas internas
    # ------------------------------------------------------------------
    def _suplein_celulares(self):
        """Celulares colombianos del contacto, como 10 dígitos."""
        return {celular_colombia(t) for p in self for t in (p.phone, p.mobile)} - {""}

    def _suplein_tiene_compras(self):
        """¿La entidad comercial tiene algún pedido confirmado (web o manual)?"""
        self.ensure_one()
        return bool(self.env["sale.order"]._suplein_ordenes_cliente(
            self.commercial_partner_id, ESTADOS_CONFIRMADOS, limit=1))

    def _suplein_tiene_entrega(self):
        self.ensure_one()
        return any(order._suplein_entregado_real() for order in self.env["sale.order"]._suplein_ordenes_cliente(
            self.commercial_partner_id, ESTADOS_CONFIRMADOS))

    def _suplein_es_embajador_activo(self):
        self.ensure_one()
        return bool(self.env["suplein.embajador"].search_count(
            [("partner_id", "in", (self | self.commercial_partner_id).ids), ("state", "=", "active")], limit=1))

    def _suplein_es_misma_persona(self, otro):
        """Mismo contacto, entidad comercial, correo o celular (anti auto-referido)."""
        propios, ajenos = self | self.commercial_partner_id, otro | otro.commercial_partner_id

        def correos(partners):
            return {c for c in (email_normalize(p.email or "") for p in partners) if c}

        return bool(propios & ajenos or correos(propios) & correos(ajenos)
                    or propios._suplein_celulares() & ajenos._suplein_celulares())

    def _suplein_es_provisional(self):
        """Cuenta web recién creada y sin nada que perder (ver docstring del módulo)."""
        self.ensure_one()
        completo = self.with_context(active_test=False)
        if self.commercial_partner_id != self or completo.child_ids or completo.user_ids:
            return False
        if self.suplein_es_premium or self.suplein_premium_desde or self.suplein_premium_hasta:
            return False
        if self.env["suplein.embajador"].search_count([("partner_id", "=", self.id)], limit=1):
            return False
        # sudo solo para contar: el puente no ve movimientos de otras compañías.
        if self.env["suplein.puntos.movimiento"].sudo().search_count([("partner_id", "=", self.id)], limit=1):
            return False
        return not self.env["sale.order"]._suplein_ordenes_cliente(self, limit=1)

    @api.model
    def _suplein_por_medusa_id(self, medusa_customer_id):
        """Contacto (activo o archivado) de una cuenta web, o vacío."""
        return self.with_context(active_test=False).search(
            [("medusa_customer_id", "=", medusa_customer_id)], limit=1).with_env(self.env)

    # ------------------------------------------------------------------
    # Teléfono
    # ------------------------------------------------------------------
    @api.model
    def _suplein_por_celular(self, celular):
        """Contactos activos con ese celular. Las direcciones de un contacto que también lo tiene
        no cuentan aparte. Consulta parametrizada: los números se guardan con cualquier formato."""
        self.flush_model(["phone", "mobile", "active"])
        self.env.cr.execute("""
            SELECT id FROM res_partner
             WHERE active IS TRUE
               AND (right(regexp_replace(phone, '[^0-9]', '', 'g'), 10) = %s
                    OR right(regexp_replace(mobile, '[^0-9]', '', 'g'), 10) = %s)
        """, (celular, celular))
        contactos = self.search([("id", "in", [fila[0] for fila in self.env.cr.fetchall()])], order="id")
        contactos = contactos.filtered(lambda p: celular in p._suplein_celulares())
        return contactos.filtered(lambda p: p.type == "contact" or p.commercial_partner_id not in contactos - p)

    @api.model
    def _suplein_estado_celular(self, celular, medusa_customer_id):
        """(estado, contacto encontrado, contacto actual de la cuenta web).

        La cuenta provisional que pregunta no compite con el histórico: Medusa ya pudo guardar el
        número en ella al registrarse, antes de verificarlo."""
        actual = self._suplein_por_medusa_id(medusa_customer_id)
        contactos = self._suplein_por_celular(celular)
        if actual and contactos == actual:
            return "already_linked_self", actual, actual
        if actual & contactos and actual._suplein_es_provisional():
            contactos -= actual
        if not contactos:
            return "not_found", contactos, actual
        if len(contactos) > 1:
            return "ambiguous", contactos, actual
        if contactos.medusa_customer_id:
            return "conflict_linked_other", contactos, actual
        if contactos.commercial_partner_id != contactos:
            # Dirección o empleado de otra entidad: su número no prueba ser el dueño de la cuenta.
            return "ambiguous", contactos, actual
        return "match_unlinked", contactos, actual

    @api.model
    def _api_telefono_consultar(self, datos):
        """Solo lectura y sin datos del contacto encontrado (aún no hay OTP)."""
        if not datos["phone"]:
            return 400, {"ok": False, "error": "invalid_phone"}
        estado, _contacto, actual = self._suplein_estado_celular(datos["phone"], datos["medusa_customer_id"])
        cuerpo = {"ok": True, "status": estado, "requires_otp": estado == "match_unlinked"}
        if estado == "already_linked_self":
            cuerpo["phone_verified"] = actual.suplein_phone_verified
        return 200, cuerpo

    @api.model
    def _api_telefono_enlazar(self, datos):
        celular, verificado = datos["phone"], datos["otp_verified"]
        if not celular:
            return 400, {"ok": False, "error": "invalid_phone"}
        estado, contacto, actual = self._suplein_estado_celular(celular, datos["medusa_customer_id"])
        if estado == "conflict_linked_other":
            return 409, {"ok": False, "error": "phone_already_linked"}
        if estado == "ambiguous":
            return 409, {"ok": False, "error": "phone_ambiguous"}
        if estado == "match_unlinked" and not verificado:
            return 403, {"ok": False, "error": "otp_required"}

        # Lo leído arriba sigue vigente: en REPEATABLE READ, bloquear una fila que otra transacción
        # cambió después falla por serialización y Odoo reintenta la petición completa.
        self.env["suplein.puntos.movimiento"]._suplein_bloquear_clientes((actual | contacto).ids)
        if actual and not actual.active:
            return self._suplein_revision_telefono(datos["medusa_customer_id"], actual, contacto,
                                                   "el contacto de la cuenta web está archivado")
        fusionado = False
        if estado == "match_unlinked":
            if actual and not actual._suplein_es_provisional():
                return self._suplein_revision_telefono(
                    datos["medusa_customer_id"], actual, contacto,
                    "la cuenta web ya tiene pedidos, puntos, Premium, embajador o usuario")
            contacto._suplein_enlazar_historico(datos, actual)
            fusionado = bool(actual)
        else:
            contacto = actual or self._medusa_crear_contacto({
                "medusa_customer_id": datos["medusa_customer_id"], "phone": celular, "address": {},
                "email": datos["email"],
                "name": datos["name"] or datos["email"].split("@")[0] or _("Cliente tienda web")})
            vals = {}
            if celular not in contacto._suplein_celulares():
                vals["phone"] = celular
            if verificado:
                vals.update(suplein_phone_verified=True, suplein_phone_verified_at=fields.Datetime.now())
            if vals:
                contacto.write(vals)

        self.env["suplein.puntos.mision.log"]._suplein_evaluar_perfil(contacto)
        premium, hasta, saldo = self.env["suplein.medusa.customer.snapshot"]._estado_cliente(contacto)
        return 200, {
            "ok": True, "linked": True, "merged_from_provisional": fusionado,
            "phone_verified": contacto.suplein_phone_verified,
            "points_balance": saldo, "is_premium": premium,
            "premium_until": fields.Date.to_string(hasta) if hasta else None,
            "profile": {
                "name": contacto.name or None,
                "phone": contacto.phone or contacto.mobile or None,
                "street": contacto.street or None,
                "street2": contacto.street2 or None,
                "city": contacto.city or None,
                "state_name": contacto.state_id.name or None,
                "birthday": contacto._suplein_birthday_iso(),
            },
        }

    def _suplein_birthday_iso(self):
        self.ensure_one()
        return fields.Date.to_string(self.suplein_birthday) if self.suplein_birthday else None

    def _suplein_enlazar_historico(self, datos, provisional):
        """Pasa la cuenta web al contacto histórico `self` (celular ya verificado por OTP).

        Del provisional solo se traslada lo que el histórico no tiene: correo, dirección, cumpleaños,
        código, referente y amigos referidos. Puntos, pedidos, Premium y nombre del histórico no se
        tocan. El provisional queda archivado con una nota."""
        self.ensure_one()
        heredado, referidos = {}, self.browse()
        email = datos["email"] or email_normalize(provisional.email or "") or ""
        if provisional:
            if not self.suplein_birthday:
                heredado["suplein_birthday"] = provisional.suplein_birthday
            if not self.street and not self.city:
                heredado.update({campo: provisional._fields[campo].convert_to_write(provisional[campo], provisional)
                                 for campo in CAMPOS_DIRECCION if provisional[campo]})
            if not self.suplein_referral_code:
                heredado["suplein_referral_code"] = provisional.suplein_referral_code
            referente = provisional.suplein_referred_by_id
            if referente and not self.suplein_referred_by_id and not self._suplein_tiene_compras() \
                    and not self._suplein_es_misma_persona(referente):
                heredado["suplein_referred_by_id"] = referente.id
            referidos = self.with_context(active_test=False).search(
                [("suplein_referred_by_id", "=", provisional.id)])
            provisional._message_log(body=_(
                "Cuenta web provisional archivada: el cliente verificó su teléfono (OTP) y su cuenta "
                "quedó enlazada al contacto histórico id %s.", self.id))
            provisional.write({"medusa_customer_id": False, "suplein_referral_code": False, "active": False})
            # Los índices únicos exigen liberar el id y el código antes de asignarlos.
            provisional.flush_recordset()
        if self.with_context(active_test=False).user_ids:
            # El correo de un contacto con usuario es su vía de recuperación de contraseña.
            email = ""
        self._medusa_enlazar({"medusa_customer_id": datos["medusa_customer_id"], "email": email,
                              "phone": datos["phone"], "address": {}})
        # Ya enlazado, el resto lo escribe el puente con sus propios permisos (ir.rule SEC-12).
        self.write(dict({k: v for k, v in heredado.items() if v},
                        suplein_phone_verified=True, suplein_phone_verified_at=fields.Datetime.now()))
        if referidos:
            # Mismo referente en otra ficha: no es un cambio de referente. sudo y super() acotados
            # a este campo porque el amigo puede no estar enlazado con Medusa o ya haber comprado.
            super(ResPartner, referidos.sudo()).write({"suplein_referred_by_id": self.id})
        self._message_log(body=_("Cuenta web enlazada por teléfono verificado con OTP."))

    @api.model
    def _suplein_revision_telefono(self, medusa_customer_id, actual, contacto, motivo):
        """Deja el caso en la bandeja de eventos (solo ids internos) y responde 409."""
        Evento = self.env["suplein.medusa.evento"]
        event_id = "phone-link:%s:%s" % (medusa_customer_id, contacto.id or 0)
        evento = Evento.search([("event_id", "=", event_id)], limit=1)
        vals = {"state": "revision", "error_summary":
                "Enlace por teléfono sin aplicar: %s (cuenta web id %s, contacto encontrado id %s). "
                "No se fusiona; revisar manualmente." % (motivo, actual.id, contacto.id or "-")}
        if evento:
            evento.write(dict(vals, attempts=evento.attempts + 1))
        else:
            Evento.create(dict(vals, event_id=event_id, event_type=EVENT_TYPE_REVISION_TELEFONO,
                               partner_id=actual.id))
        return 409, {"ok": False, "error": "manual_review_required"}

    # ------------------------------------------------------------------
    # Historial de pedidos
    # ------------------------------------------------------------------
    @api.model
    def _api_historial(self, datos):
        """Pedidos web y ventas manuales del contacto enlazado. Solo lee; nada sale por la cola."""
        partner = self.search([("medusa_customer_id", "=", datos["medusa_customer_id"])], limit=1)
        orders = self.env["sale.order"]._suplein_ordenes_cliente(partner, ESTADOS_HISTORIAL, datos["limit"]) \
            if partner else []
        return 200, {"ok": True, "orders": [order._suplein_historial_payload() for order in orders]}

    # ------------------------------------------------------------------
    # Código de referido
    # ------------------------------------------------------------------
    def _suplein_asegurar_codigo_referido(self):
        """Código `SUP-XXXXXX` del contacto; lo genera la primera vez."""
        self.ensure_one()
        while not self.suplein_referral_code:
            codigo = "SUP-" + "".join(secrets.choice(ALFABETO_REFERIDO) for _i in range(6))
            if not self.with_context(active_test=False).search_count([("suplein_referral_code", "=", codigo)], limit=1):
                self.suplein_referral_code = codigo
        return self.suplein_referral_code
