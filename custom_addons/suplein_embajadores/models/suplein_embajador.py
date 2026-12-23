# -*- coding: utf-8 -*-
"""Embajadores SUPLEIN: solicitud, aprobación, usuario del enlace (`/e/<slug>`) y código.

- `slug` (minúsculas) y `coupon_code` (MAYÚSCULAS) se guardan normalizados y son únicos sin
  distinguir mayúsculas (índices únicos parciales). El código se deriva del usuario y se actualiza
  con él, salvo que se indique otro.
- Al cambiar de usuario o código, los anteriores quedan 30 días como alias: siguen atribuyendo
  ventas y nadie más puede tomarlos.
- Solo un embajador **activo** recibe visitas y comisiones (directo o por alias vigente).
"""
import re
import unicodedata
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools import email_normalize

from .suplein_embajador_periodo import periodo_colombia

GRUPO_GERENTE = "sales_team.group_sale_manager"
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{2,29}")
COUPON_RE = re.compile(r"[A-Z0-9]{3,30}")
SLUGS_RESERVADOS = frozenset({
    "admin", "api", "tienda", "producto", "categoria", "cuenta", "checkout", "carrito", "premium",
    "blog", "embajadores", "suplein", "seguimiento", "buscar", "e",
})
CODIGOS_RESERVADOS = frozenset({"BIENVENIDO10"}) | frozenset(s.upper() for s in SLUGS_RESERVADOS)
_NOMBRE_PUBLICO_RE = re.compile(r"[^\x00-\x1f\x7f<>]{1,40}")
DIAS_ALIAS = 30
MIN_DIGITOS_TELEFONO = 10


def digitos_telefono(valor):
    """Últimos 10 dígitos del teléfono (ignora +57, espacios y guiones), o '' si hay menos."""
    digitos = re.sub(r"\D", "", valor or "")
    return digitos[-MIN_DIGITOS_TELEFONO:] if len(digitos) >= MIN_DIGITOS_TELEFONO else ""


def slug_desde(texto):
    """'@Soy.Jess_B ' -> 'soy-jess-b'. Propuesta de usuario a partir de un nombre o @usuario."""
    texto = unicodedata.normalize("NFKD", texto or "")
    texto = "".join(c for c in texto if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", "-", texto).strip("-")[:30].strip("-")


def codigo_desde(slug):
    """'soy-jess' -> 'SOYJESS' (los códigos son solo alfanuméricos)."""
    return re.sub(r"[^A-Z0-9]", "", (slug or "").upper())


class SupleinEmbajador(models.Model):
    _name = "suplein.embajador"
    _description = "Embajador SUPLEIN"
    _inherit = ["mail.thread"]
    _order = "id desc"

    partner_id = fields.Many2one("res.partner", string="Cliente", required=True, index=True,
                                 ondelete="restrict", copy=False, tracking=True)
    display_name_public = fields.Char(
        string="Nombre público", copy=False, tracking=True,
        help="Nombre o @usuario que ven sus seguidores en el banner de la tienda.")
    slug = fields.Char(
        string="Usuario del enlace", copy=False, tracking=True,
        help="Enlace personal: /e/<usuario>. De 3 a 30 letras minúsculas, números o guiones.")
    coupon_code = fields.Char(
        string="Código de descuento", copy=False, tracking=True,
        help="Se deriva del usuario y se actualiza con él, salvo que escribas otro.")
    state = fields.Selection(
        [("pending", "Pendiente"), ("active", "Activo"), ("paused", "Pausado"), ("rejected", "Rechazado")],
        string="Estado", required=True, default="pending", readonly=True, copy=False, index=True, tracking=True)
    commission_rate = fields.Float(string="Comisión (%)", default=10.0, required=True, digits=(5, 2), tracking=True)
    discount_percent = fields.Float(string="Descuento del código (%)", default=10.0, required=True,
                                    digits=(5, 2), tracking=True,
                                    help="Descuento que reciben sus seguidores al usar el código.")

    instagram_handle = fields.Char(string="Instagram")
    tiktok_handle = fields.Char(string="TikTok")
    city = fields.Char(string="Ciudad")
    whatsapp_phone = fields.Char(string="WhatsApp")
    notes = fields.Text(string="Notas")

    approved_at = fields.Datetime(string="Aprobado el", readonly=True, copy=False)
    approved_by = fields.Many2one("res.users", string="Aprobado por", readonly=True, copy=False)
    slug_changed_at = fields.Datetime(string="Último cambio de usuario (web)", readonly=True, copy=False)

    # Datos de pago: solo gerentes de Ventas.
    payout_method = fields.Selection(
        [("transferencia", "Transferencia (Nequi/Bancolombia)"), ("productos", "Canje en suplementos SUPLEIN")],
        string="Forma de pago", default="productos", groups=GRUPO_GERENTE)
    payout_details = fields.Char(string="Datos de pago", groups=GRUPO_GERENTE)

    alias_ids = fields.One2many("suplein.embajador.slug.alias", "ambassador_id", string="Usuarios anteriores",
                                readonly=True)
    commission_ids = fields.One2many("suplein.embajador.comision", "ambassador_id", string="Comisiones",
                                     readonly=True)

    currency_id = fields.Many2one("res.currency", compute="_compute_currency_id")
    total_visits = fields.Integer(string="Visitas", compute="_compute_kpis",
                                  help="Visitantes únicos por día.")
    total_orders = fields.Integer(string="Ventas", compute="_compute_kpis",
                                  help="Pedidos con comisión no rechazada.")
    conversion_rate = fields.Float(string="Conversión (%)", compute="_compute_kpis", digits=(5, 2),
                                   help="Visitas que terminaron en pedido / visitas.")
    commission_pending_cop = fields.Monetary(string="Comisión pendiente", compute="_compute_kpis")
    commission_approved_cop = fields.Monetary(string="Comisión por pagar", compute="_compute_kpis")
    commission_paid_cop = fields.Monetary(string="Comisión pagada", compute="_compute_kpis")

    # Constancia del mes en curso (hora de Colombia); el cálculo vive en suplein.embajador.mes.
    month_ids = fields.One2many("suplein.embajador.mes", "ambassador_id", string="Historial mensual", readonly=True)
    activity_log_ids = fields.One2many("suplein.embajador.actividad", "ambassador_id", string="Actividades",
                                       readonly=True)
    current_period_label = fields.Char(string="Mes en curso", compute="_compute_mes_actual")
    current_score_percent = fields.Float(string="Constancia (%)", compute="_compute_mes_actual", digits=(5, 1))
    current_threshold_percent = fields.Float(string="Mínimo para canje (%)", compute="_compute_mes_actual",
                                             digits=(5, 1))
    current_eligible = fields.Boolean(string="Puede canjear", compute="_compute_mes_actual")
    current_redeemed = fields.Boolean(string="Canje del mes entregado", compute="_compute_mes_actual")
    current_ondemand_requested = fields.Boolean(string="On-Demand solicitado", compute="_compute_mes_actual")
    current_stories = fields.Char(string="Historias", compute="_compute_mes_actual")
    current_collabs = fields.Char(string="Collabs IG", compute="_compute_mes_actual")
    current_visits = fields.Char(string="Visitas del mes", compute="_compute_mes_actual")
    current_orders = fields.Char(string="Compras web", compute="_compute_mes_actual")
    current_ondemand = fields.Char(string="On-Demand", compute="_compute_mes_actual")

    _sql_constraints = [
        ("partner_unique", "UNIQUE(partner_id)", "Este cliente ya tiene un perfil de embajador."),
        ("commission_rate_range", "CHECK(commission_rate >= 0 AND commission_rate <= 50)",
         "La comisión debe estar entre 0 % y 50 %."),
        ("discount_percent_range", "CHECK(discount_percent >= 0 AND discount_percent <= 30)",
         "El descuento del código debe estar entre 0 % y 30 %."),
    ]

    def init(self):
        # SQL estático: unicidad sin distinguir mayúsculas, también ante peticiones simultáneas.
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS suplein_embajador_slug_uniq
                ON suplein_embajador (lower(slug)) WHERE slug IS NOT NULL
        """)
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS suplein_embajador_coupon_code_uniq
                ON suplein_embajador (upper(coupon_code)) WHERE coupon_code IS NOT NULL
        """)

    # ------------------------------------------------------------------
    # Cálculos
    # ------------------------------------------------------------------
    @api.depends("partner_id", "display_name_public", "slug")
    def _compute_display_name(self):
        for rec in self:
            publico = rec.display_name_public or (rec.slug and "@" + rec.slug)
            nombre = rec.partner_id.name or ""
            rec.display_name = "%s (%s)" % (nombre, publico) if publico and nombre else publico or nombre

    @api.depends_context("company")
    def _compute_currency_id(self):
        self.currency_id = self.env.company.currency_id

    @api.depends("commission_ids.state", "commission_ids.commission_amount_cop")
    def _compute_kpis(self):
        Visita = self.env["suplein.embajador.visita"]
        dominio = [("ambassador_id", "in", self.ids)]
        visitas = {e.id: n for e, n in Visita._read_group(dominio, ["ambassador_id"], ["__count"])}
        convertidas = {e.id: n for e, n in Visita._read_group(
            dominio + [("converted", "=", True)], ["ambassador_id"], ["__count"])}
        montos, pedidos = {}, {}
        for embajador, estado, monto, n in self.env["suplein.embajador.comision"]._read_group(
                dominio, ["ambassador_id", "state"], ["commission_amount_cop:sum", "__count"]):
            montos[embajador.id, estado] = monto
            if estado != "rejected":
                pedidos[embajador.id] = pedidos.get(embajador.id, 0) + n
        for rec in self:
            rec.total_visits = visitas.get(rec.id, 0)
            rec.total_orders = pedidos.get(rec.id, 0)
            rec.conversion_rate = (100.0 * convertidas.get(rec.id, 0) / rec.total_visits
                                   if rec.total_visits else 0.0)
            rec.commission_pending_cop = montos.get((rec.id, "pending"), 0.0)
            rec.commission_approved_cop = montos.get((rec.id, "approved"), 0.0)
            rec.commission_paid_cop = montos.get((rec.id, "paid"), 0.0)

    @api.depends("state", "month_ids.stories_count", "month_ids.collabs_count", "month_ids.ondemand_count",
                 "month_ids.ondemand_requested", "month_ids.redemption_state", "commission_ids.state",
                 "commission_ids.approved_at")
    @api.depends_context("company")
    def _compute_mes_actual(self):
        por_embajador = {mes.ambassador_id.id: mes for mes in self._origin._suplein_meses_actuales()}
        for rec in self:
            mes = por_embajador.get(rec._origin.id, self.env["suplein.embajador.mes"])
            criterios = mes._suplein_criterios() if mes else {}
            rec.current_period_label = mes.period_label
            rec.current_score_percent = mes.score_percent
            rec.current_threshold_percent = mes.threshold_percent
            rec.current_eligible = mes.eligible_for_redemption
            rec.current_redeemed = mes.redemption_state == "redeemed"
            rec.current_ondemand_requested = mes.ondemand_requested
            for clave in ("stories", "collabs", "visits", "ondemand"):
                rec["current_" + clave] = criterios and _(
                    "%(actual)s de %(meta)s · %(puntos).1f pts", actual=criterios[clave]["current"],
                    meta=criterios[clave]["target"], puntos=criterios[clave]["points"])
            rec.current_orders = criterios and _(
                "%(actual)s · %(puntos).1f pts (%(pendientes)s por entregar)",
                actual=criterios["orders"]["current"], puntos=criterios["orders"]["points"],
                pendientes=criterios["orders"]["pending"])

    @api.onchange("slug")
    def _onchange_slug(self):
        if self.slug:
            self.slug = self._suplein_normalizar_slug(self.slug)
            self.coupon_code = codigo_desde(self.slug)

    # ------------------------------------------------------------------
    # Usuario y código
    # ------------------------------------------------------------------
    @api.model
    def _suplein_normalizar_slug(self, valor):
        return (valor or "").strip().lstrip("@").lower()

    def _suplein_motivo_slug(self, slug):
        """'' si `slug` (normalizado) está libre para `self`; si no, 'invalid', 'reserved' o 'taken'."""
        if not SLUG_RE.fullmatch(slug or ""):
            return "invalid"
        if slug in SLUGS_RESERVADOS:
            return "reserved"
        return self._suplein_motivo_ocupado("slug", "old_slug", slug)

    def _suplein_motivo_codigo(self, codigo):
        if not COUPON_RE.fullmatch(codigo or ""):
            return "invalid"
        if codigo in CODIGOS_RESERVADOS:
            return "reserved"
        return self._suplein_motivo_ocupado("coupon_code", "old_coupon_code", codigo)

    def _suplein_motivo_ocupado(self, campo, campo_alias, valor):
        """Ocupado por otro embajador, o por un alias vigente de otro."""
        if self.env["suplein.embajador"].search_count([(campo, "=", valor), ("id", "not in", self.ids)], limit=1):
            return "taken"
        if self.env["suplein.embajador.slug.alias"].search_count([
                (campo_alias, "=", valor), ("expires_at", ">", fields.Datetime.now()),
                ("ambassador_id", "not in", self.ids)], limit=1):
            return "taken"
        return ""

    def _suplein_preparar_vals(self, vals):
        """Normaliza y valida usuario, código y nombre público antes de escribir."""
        vals = dict(vals)
        if "slug" in vals:
            slug = vals["slug"] = self._suplein_normalizar_slug(vals["slug"]) or False
            cambia = not self or any(rec.slug != slug for rec in self)
            if cambia and slug:
                motivo = self._suplein_motivo_slug(slug)
                if motivo:
                    raise ValidationError({
                        "invalid": _("Usuario inválido: de 3 a 30 letras minúsculas sin tildes, números o "
                                     "guiones, y debe empezar por letra o número."),
                        "reserved": _("«%s» es una palabra reservada de la tienda; elige otro usuario.", slug),
                        "taken": _("El usuario «%s» ya está en uso o reservado; elige otro.", slug),
                    }[motivo])
            if cambia and not vals.get("coupon_code"):
                vals["coupon_code"] = codigo_desde(slug)
        if "coupon_code" in vals:
            codigo = vals["coupon_code"] = (vals["coupon_code"] or "").strip().upper() or False
            if codigo and (not self or any(rec.coupon_code != codigo for rec in self)):
                motivo = self._suplein_motivo_codigo(codigo)
                if motivo:
                    raise ValidationError({
                        "invalid": _("Código inválido: de 3 a 30 letras o números, sin espacios ni tildes."),
                        "reserved": _("El código «%s» está reservado; elige otro.", codigo),
                        "taken": _("El código «%s» ya está en uso o reservado; elige otro.", codigo),
                    }[motivo])
        if vals.get("display_name_public"):
            vals["display_name_public"] = " ".join(vals["display_name_public"].split())
        return vals

    @api.constrains("state", "slug", "coupon_code")
    def _check_activo_completo(self):
        for rec in self:
            if rec.state == "active" and not (rec.slug and rec.coupon_code):
                raise ValidationError(_("Un embajador activo necesita usuario del enlace y código de descuento."))

    @api.constrains("display_name_public")
    def _check_display_name_public(self):
        for rec in self:
            if rec.display_name_public and not _NOMBRE_PUBLICO_RE.fullmatch(rec.display_name_public):
                raise ValidationError(_("Nombre público: máximo 40 caracteres, sin «<» ni «>»."))

    @api.model_create_multi
    def create(self, vals_list):
        return super().create([self.browse()._suplein_preparar_vals(vals) for vals in vals_list])

    def write(self, vals):
        vals = self._suplein_preparar_vals(vals)
        anteriores = {}
        if "slug" in vals or "coupon_code" in vals:
            anteriores = {rec.id: (rec.slug, rec.coupon_code) for rec in self if rec.approved_at}
        res = super().write(vals)
        for rec in self.filtered(lambda r: r.id in anteriores):
            rec._suplein_guardar_alias(*anteriores[rec.id])
        return res

    def _suplein_guardar_alias(self, slug, codigo):
        """Reserva 30 días el usuario y código que acaba de dejar un embajador ya aprobado."""
        self.ensure_one()
        viejo_slug = slug if slug and slug != self.slug else False
        viejo_codigo = codigo if codigo and codigo != self.coupon_code else False
        if viejo_slug or viejo_codigo:
            self.env["suplein.embajador.slug.alias"].create({
                "ambassador_id": self.id, "old_slug": viejo_slug, "old_coupon_code": viejo_codigo,
                "expires_at": fields.Datetime.now() + timedelta(days=DIAS_ALIAS)})

    def _suplein_alias_vigentes(self):
        self.ensure_one()
        return self.env["suplein.embajador.slug.alias"].search(
            [("ambassador_id", "=", self.id), ("expires_at", ">", fields.Datetime.now())])

    @api.model
    def _suplein_resolver(self, slug="", coupon_code=""):
        """Embajador **activo** de un código o enlace (también por alias vigente).

        El código manda sobre el enlace: usarlo en el checkout es una elección explícita.
        :returns: (embajador o vacío, "coupon" | "link" | False)
        """
        Alias = self.env["suplein.embajador.slug.alias"]
        slug, codigo = self._suplein_normalizar_slug(slug), (coupon_code or "").strip().upper()
        for campo, campo_alias, valor, fuente in (("coupon_code", "old_coupon_code", codigo, "coupon"),
                                                  ("slug", "old_slug", slug, "link")):
            if not valor:
                continue
            embajador = self.search([(campo, "=", valor)], limit=1) or Alias.search([
                (campo_alias, "=", valor), ("expires_at", ">", fields.Datetime.now())], limit=1).ambassador_id
            if embajador.state == "active":
                return embajador, fuente
        return self.browse(), False

    def _suplein_es_auto_referido(self, partner):
        """True si el comprador es el propio embajador: mismo contacto, correo o teléfono."""
        self.ensure_one()
        propio = self.partner_id | self.partner_id.commercial_partner_id
        comprador = partner | partner.commercial_partner_id
        if propio & comprador:
            return True

        def correos(partners):
            return {c for c in (email_normalize(p.email or "") for p in partners) if c}

        def telefonos(partners):
            return {digitos_telefono(t) for p in partners for t in (p.phone, p.mobile)} - {""}

        return bool(correos(propio) & correos(comprador)
                    or (telefonos(propio) | {digitos_telefono(self.whatsapp_phone)} - {""})
                    & telefonos(comprador))

    # ------------------------------------------------------------------
    # Acciones (gerentes de Ventas)
    # ------------------------------------------------------------------
    def _suplein_check_gerente(self):
        if not (self.env.su or self.env.user.has_group(GRUPO_GERENTE)):
            raise AccessError(_("Solo un gerente de Ventas puede gestionar embajadores."))

    def _suplein_cambiar_estado(self, desde, hacia, **extra):
        self._suplein_check_gerente()
        etiquetas = dict(self._fields["state"]._description_selection(self.env))
        for rec in self:
            if rec.state not in desde:
                raise UserError(_("%(quien)s está en «%(actual)s» y no puede pasar a «%(nuevo)s».",
                                  quien=rec.display_name, actual=etiquetas[rec.state], nuevo=etiquetas[hacia]))
        self.write(dict(extra, state=hacia))
        return True

    def action_aprobar(self):
        for rec in self:
            if not rec.slug or not rec.coupon_code:
                raise UserError(_("Antes de aprobar a %s, define su usuario del enlace y su código.",
                                  rec.display_name))
        return self._suplein_cambiar_estado(("pending", "paused"), "active",
                                            approved_at=fields.Datetime.now(), approved_by=self.env.uid)

    def action_pausar(self):
        return self._suplein_cambiar_estado(("active",), "paused")

    def action_rechazar(self):
        return self._suplein_cambiar_estado(("pending",), "rejected")

    def action_reabrir(self):
        return self._suplein_cambiar_estado(("rejected",), "pending")

    # ------------------------------------------------------------------
    # Constancia mensual: botones rápidos sobre el mes en curso (gerentes de Ventas)
    # ------------------------------------------------------------------
    def _suplein_meses_actuales(self):
        """Constancia del mes en curso de cada embajador. Si aún no hay registro usa uno en memoria
        (sin guardar), así consultar el puntaje nunca escribe."""
        Mes, periodo = self.env["suplein.embajador.mes"], periodo_colombia()
        meses = Mes.search([("ambassador_id", "in", self.ids), ("period_key", "=", periodo)])
        for embajador in self - meses.ambassador_id:
            meses += Mes.new({"ambassador_id": embajador.id, "period_key": periodo, "redemption_state": "none"})
        return meses

    def _suplein_mes_editable(self):
        """Registro del mes en curso, creado si no existe."""
        self.ensure_one()
        self._suplein_check_gerente()
        if self.state != "active":
            raise UserError(_("%s no está activo: su constancia no se registra.", self.display_name))
        mes = self._suplein_meses_actuales()
        return mes if mes.id else mes.create({"ambassador_id": self.id, "period_key": mes.period_key})

    def action_sumar_historia(self):
        for rec in self:
            mes = rec._suplein_mes_editable()
            mes._suplein_registrar_actividad("story", _("+1 historia"), {"stories_count": mes.stories_count + 1})
        return True

    def action_sumar_collab(self):
        for rec in self:
            mes = rec._suplein_mes_editable()
            mes._suplein_registrar_actividad("collab", _("+1 collab"), {"collabs_count": mes.collabs_count + 1})
        return True

    def action_solicitar_ondemand(self):
        """Activa o retira la solicitud del mes. Lo ya entregado se conserva."""
        for rec in self:
            mes = rec._suplein_mes_editable()
            solicitado = not mes.ondemand_requested
            mes._suplein_registrar_actividad(
                "ondemand", _("Contenido solicitado") if solicitado else _("Solicitud retirada"),
                {"ondemand_requested": solicitado})
        return True

    def action_sumar_ondemand(self):
        for rec in self:
            mes = rec._suplein_mes_editable()
            if not mes.ondemand_requested:
                raise UserError(_("Primero solicita contenido On-Demand a %s para este mes.", rec.display_name))
            mes._suplein_registrar_actividad("ondemand", _("+1 contenido entregado"),
                                             {"ondemand_count": mes.ondemand_count + 1})
        return True

    def action_marcar_canje(self):
        return self._suplein_mes_editable().action_marcar_canje()

    def _suplein_accion_relacionada(self, xmlid):
        self.ensure_one()
        accion = self.env["ir.actions.act_window"]._for_xml_id(xmlid)
        accion.update({"domain": [("ambassador_id", "=", self.id)],
                       "context": {"default_ambassador_id": self.id}})
        return accion

    def action_ver_comisiones(self):
        return self._suplein_accion_relacionada("suplein_embajadores.suplein_embajador_comision_action")

    def action_ver_constancia(self):
        return self._suplein_accion_relacionada("suplein_embajadores.suplein_embajador_mes_action")

    def action_ver_visitas(self):
        return self._suplein_accion_relacionada("suplein_embajadores.suplein_embajador_visita_action")
