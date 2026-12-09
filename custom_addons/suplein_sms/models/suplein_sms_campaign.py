# -*- coding: utf-8 -*-
"""Campañas de SMS. Al arrancar se congela la audiencia como registros `pending` del historial y
el cron los envía por lotes con `suplein.labsmobile.service._send_sms`."""
import logging
from datetime import datetime

import pytz

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.modules import module as odoo_module

from . import sms_text

_logger = logging.getLogger(__name__)

BATCH_SIZE = 50
MANAGER_GROUP = "sales_team.group_sale_manager"
CAMPOS_CONTENIDO = {"audience_mode", "partner_ids", "category_ids", "segment", "template_id", "body"}


class SupleinSmsCampaign(models.Model):
    _name = "suplein.sms.campaign"
    _description = "Campaña de SMS"
    _inherit = ["mail.thread"]
    _order = "id desc"

    name = fields.Char(string="Nombre", required=True)
    state = fields.Selection(
        [("draft", "Borrador"), ("scheduled", "Programada"), ("sending", "Enviando"),
         ("done", "Finalizada"), ("cancelled", "Cancelada")],
        string="Estado", default="draft", required=True, readonly=True, copy=False, tracking=True)
    audience_mode = fields.Selection(
        [("manual", "Contactos elegidos"), ("tag", "Por etiquetas"), ("segment", "Filtro rápido")],
        string="Audiencia", default="manual", required=True)
    partner_ids = fields.Many2many("res.partner", string="Contactos")
    category_ids = fields.Many2many("res.partner.category", string="Etiquetas")
    segment = fields.Selection(
        [("all", "Todos con teléfono válido"), ("premium", "Solo Suplein Premium"),
         ("points", "Clientes con puntos")], string="Filtro", default="all")
    template_id = fields.Many2one("suplein.sms.template", string="Plantilla",
                                  domain="[('reventa_stage', '=', False)]")
    body = fields.Text(string="Mensaje")
    scheduled_date = fields.Datetime(string="Programar para", copy=False)
    log_ids = fields.One2many("suplein.sms.log", "campaign_id", string="Envíos")
    eligible_count = fields.Integer(string="Destinatarios elegibles", compute="_compute_audience")
    excluded_count = fields.Integer(string="Excluidos", compute="_compute_audience")
    pending_count = fields.Integer(string="Pendientes", compute="_compute_counts")
    sent_count = fields.Integer(string="Enviados", compute="_compute_counts")
    dry_run_count = fields.Integer(string="Simulados", compute="_compute_counts")
    failed_count = fields.Integer(string="Fallidos", compute="_compute_counts")

    @api.onchange("template_id")
    def _onchange_template_id(self):
        if self.template_id:
            self.body = self.template_id.body

    @api.depends("audience_mode", "partner_ids", "category_ids", "segment")
    def _compute_audience(self):
        for rec in self:
            destinos, total = rec._audiencia()
            rec.eligible_count = len(destinos)
            rec.excluded_count = total - len(destinos)

    @api.depends("log_ids.state")
    def _compute_counts(self):
        for rec in self:
            estados = rec.log_ids.mapped("state")
            rec.pending_count = estados.count("pending")
            rec.sent_count = estados.count("sent")
            rec.dry_run_count = estados.count("dry_run")
            rec.failed_count = estados.count("failed")

    # ------------------------------------------------------------------
    # Audiencia
    # ------------------------------------------------------------------
    def _audiencia_contactos(self):
        self.ensure_one()
        Partner = self.env["res.partner"]
        if self.audience_mode == "manual":
            return self.partner_ids
        if self.audience_mode == "tag":
            if not self.category_ids:
                return Partner
            return Partner.search([("category_id", "in", self.category_ids.ids)])
        # Filtros rápidos: `partner_share` deja fuera a los usuarios internos.
        domain = [("partner_share", "=", True), "|", ("mobile", "!=", False), ("phone", "!=", False)]
        if self.segment == "premium":
            domain.append(("suplein_es_premium", "=", True))
        elif self.segment == "points":
            domain.append(("suplein_puntos_saldo", ">", 0))
        return Partner.search(domain)

    @api.model
    def _numeros_excluidos(self):
        """Números de quienes pidieron no recibir SMS: no se les escribe por otro contacto."""
        bajas = self.env["res.partner"].with_context(active_test=False).search(
            [("suplein_sms_opt_out", "=", True)])
        return {p._suplein_sms_msisdn() for p in bajas} - {None}

    def _audiencia(self):
        """([(contacto, número)], total evaluado). Un solo SMS por número."""
        self.ensure_one()
        contactos = self._audiencia_contactos()
        vistos = self._numeros_excluidos()
        destinos = []
        for partner in contactos:
            numero = partner._suplein_sms_msisdn()
            if numero and numero not in vistos and not partner._suplein_sms_bloqueado():
                vistos.add(numero)
                destinos.append((partner, numero))
        return destinos, len(contactos)

    # ------------------------------------------------------------------
    # Acciones (botones): solo gerente de ventas
    # ------------------------------------------------------------------
    @api.model
    def _check_manager(self):
        if not (self.env.su or self.env.user.has_group(MANAGER_GROUP)):
            raise AccessError(_("Solo un gerente de ventas puede gestionar campañas."))

    def write(self, vals):
        if CAMPOS_CONTENIDO & set(vals) and any(r.state != "draft" for r in self):
            raise UserError(_("Solo se puede cambiar la audiencia o el mensaje de un borrador."))
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _unlink_solo_sin_envios(self):
        if any(r.state in ("scheduled", "sending") or r.log_ids for r in self):
            raise UserError(_("No se puede borrar una campaña activa o con historial; cancélela."))

    def action_launch(self):
        self._check_manager()
        for rec in self:
            if rec.state != "draft":
                raise UserError(_("Solo se puede lanzar una campaña en borrador."))
            if rec.template_id.reventa_stage:
                raise UserError(_("Las plantillas de reventa son solo para los avisos automáticos."))
            if not (rec.body or "").strip():
                raise UserError(_("Escriba el mensaje o elija una plantilla."))
            malos = sms_text.placeholders_desconocidos(rec.body)
            if malos:
                raise UserError(_("Variables no reconocidas: %s", ", ".join(malos)))
            if not rec._audiencia()[0]:
                raise UserError(_("La campaña no tiene destinatarios elegibles."))
            if rec.scheduled_date and rec.scheduled_date > fields.Datetime.now():
                rec.state = "scheduled"
            else:
                rec._iniciar()
        return True

    def action_cancel(self):
        self._check_manager()
        for rec in self.filtered(lambda r: r.state in ("draft", "scheduled", "sending")):
            # sudo acotado: se descartan los SMS que nunca salieron de esta campaña.
            rec.log_ids.filtered(lambda l: l.state == "pending").sudo().unlink()
            rec.state = "cancelled"
        return True

    def _iniciar(self):
        """Congela audiencia y texto (personalizado por contacto) como envíos pendientes."""
        self.ensure_one()
        svc = self.env["suplein.labsmobile.service"]
        destinos, _total = self._audiencia()
        vals = [{
            "partner_id": partner.id,
            "phone": numero,
            "campaign_id": self.id,
            "template_id": self.template_id.id,
            "origin": "campaign",
            "body": svc.sanitize_gsm(sms_text.render(self.body, partner)),
            "user_id": self.create_uid.id,
        } for partner, numero in destinos]
        # sudo acotado: el historial no tiene permiso de creación para ningún usuario.
        self.env["suplein.sms.log"].sudo().create(vals)
        self.state = "sending"

    # ------------------------------------------------------------------
    # Cron
    # ------------------------------------------------------------------
    @api.model
    def _cupo_hoy(self):
        """(SMS reales contados hoy, tope diario). Hora de Colombia, igual que el servicio."""
        cfg = self.env["suplein.labsmobile.service"]._get_config()
        hoy = datetime.now(pytz.timezone("America/Bogota")).date()
        # sudo acotado a leer el contador de hoy (solo lo leen administradores).
        cupo = self.env["suplein.labsmobile.cupo"].sudo().search([("fecha", "=", hoy)], limit=1)
        return cupo.enviados, cfg["daily_limit"]

    @api.model
    def _cron_process_campaigns(self, batch_size=BATCH_SIZE):
        """Arranca las programadas vencidas y envía hasta `batch_size` SMS pendientes."""
        for campaign in self.search([("state", "=", "scheduled"),
                                     ("scheduled_date", "<=", fields.Datetime.now())]):
            campaign._iniciar()

        svc = self.env["suplein.labsmobile.service"]
        cfg = svc._get_config()
        if not (cfg["username"] and cfg["api_token"]):
            _logger.warning("suplein_sms: LabsMobile sin credenciales; campañas en espera.")
            return 0
        en_test = bool(odoo_module.current_test) or self.env.registry.in_test_mode()
        procesados = 0
        pendientes = self.env["suplein.sms.log"].sudo().search(
            [("state", "=", "pending"), ("campaign_id.state", "=", "sending")],
            order="id", limit=batch_size) if batch_size else []
        bajas = self._numeros_excluidos()
        for log in pendientes:
            if not log.exists() or log.campaign_id.state != "sending":
                continue
            partner = log.partner_id
            if not partner or not partner.active or partner._suplein_sms_bloqueado() \
                    or log.phone in bajas:
                log.unlink()      # se dio de baja o se archivó después del lanzamiento
                continue
            # Se consulta antes de enviar: cada intento rechazado también sumaría al contador.
            if not cfg["dry_run"]:
                usados, tope = self._cupo_hoy()
                if usados >= tope:
                    break
            res = svc._send_sms(log.phone, log.body)
            if res["error"] == "tope_diario":
                break             # queda pendiente y se reintenta al día siguiente
            log.write(log._vals_resultado(res))
            procesados += 1
            if res["ok"]:
                partner._message_log(body=_(
                    "SMS de campaña %(campaign)s (%(modo)s): %(texto)s", campaign=log.campaign_id.name,
                    modo=_("simulado") if res["dry_run"] else _("enviado"), texto=log.body))
            if not en_test:
                self.env.cr.commit()      # un fallo posterior no debe repetir este SMS
                self.env.invalidate_all()  # ver cancelaciones hechas mientras se envía
            if res["error"] == "error_red":
                break             # LabsMobile no responde: el resto espera a la próxima pasada

        for campaign in self.search([("state", "=", "sending")]):
            if not campaign.log_ids.filtered(lambda l: l.state == "pending"):
                campaign.state = "done"
        return procesados
