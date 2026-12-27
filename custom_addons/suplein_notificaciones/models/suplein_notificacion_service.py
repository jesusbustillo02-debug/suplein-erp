# -*- coding: utf-8 -*-
"""Servicio centralizado y defensivo del Centro Unificado de Notificaciones SUPLEIN.

- Publica en 1 solo canal interno de Discuss (`# SUPLEIN Notificaciones`).
- Escapa SIEMPRE todos los textos dinámicos con `markupsafe.escape` + `Markup` (SEC-01).
- Aislamiento total de errores: `_notify` ejecuta todo dentro de `try/except` + `savepoint()`,
  de modo que un fallo de notificación jamás puede abortar o revertir una venta, entrega,
  webhook, cron, SMS o correo.
- `.sudo()` acotado estrictamente a leer configuración, consultar/registrar historial y estado
  propio, y publicar en el canal de notificaciones como OdooBot.
"""
import calendar
import logging
from datetime import datetime, timedelta

import psycopg2
import pytz
from markupsafe import Markup, escape

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

SUPLEIN_TZ = "America/Bogota"
CHANNEL_NAME = "SUPLEIN Notificaciones"
CHANNEL_XMLID = "suplein_notificaciones.channel_suplein_notificaciones"

TECHNICAL_USER_XMLIDS = (
    "base.user_root",
    "suplein_medusa_bridge.user_medusa_bridge",
    "suplein_whatsapp_orders.user_whatsapp_orders",
)

EVENT_SWITCH_MAP = {
    "order_confirmed": "notify_order_confirmed",
    "order_review_409": "notify_order_review_409",
    "order_cancelled": "notify_order_cancelled",
    "premium_changed": "notify_premium_changed",
    "promo_activated": "notify_promo_activated",
    "promo_expired": "notify_promo_expired",
    "promo_expiring_24h": "notify_promo_expiring_24h",
    "msg_sent": "notify_msg_sent",
    "msg_failed_or_limit": "notify_msg_failed_or_limit",
    "recompra_daily_digest": "notify_recompra_daily_digest",
    "stock_critical": "notify_stock_critical",
    "lots_expiring_digest": "notify_lots_expiring_digest",
    "ambassador_order": "notify_ambassador_order",
    "ambassador_redemption_unlocked": "notify_ambassador_redemption_unlocked",
    "referral_converted": "notify_referral_converted",
    "birthdays_daily_digest": "notify_birthdays_daily_digest",
    "outbox_error": "notify_outbox_error",
}

EVENT_DEFAULT_BADGE = {
    "order_confirmed": "[PEDIDO]",
    "order_review_409": "[REVISIÓN 409]",
    "order_cancelled": "[PEDIDO]",
    "premium_changed": "[PREMIUM]",
    "promo_activated": "[PROMO]",
    "promo_expired": "[PROMO]",
    "promo_expiring_24h": "[PROMO]",
    "msg_sent": "[SMS/CORREO]",
    "msg_failed_or_limit": "[SMS/CORREO]",
    "recompra_daily_digest": "[RECOMPRA]",
    "stock_critical": "[STOCK]",
    "lots_expiring_digest": "[LOTES]",
    "ambassador_order": "[EMBAJADOR]",
    "ambassador_redemption_unlocked": "[EMBAJADOR]",
    "referral_converted": "[REFERIDO]",
    "birthdays_daily_digest": "[CUMPLEAÑOS]",
    "outbox_error": "[SISTEMA]",
}


def fmt_cop(valor):
    """Formatea cifras en pesos colombianos: 120000 -> '$ 120.000 COP'."""
    numero = round(float(valor or 0.0))
    signo = "-" if numero < 0 else ""
    return "%s$ %s COP" % (signo, "{:,.0f}".format(abs(numero)).replace(",", "."))


def fmt_dt_colombia(dt):
    """Convierte un datetime UTC naive de Odoo a texto legible en hora Colombia."""
    if not dt:
        return "Sin fecha"
    if isinstance(dt, str):
        dt = fields.Datetime.to_datetime(dt)
    tz = pytz.timezone(SUPLEIN_TZ)
    local_dt = pytz.utc.localize(dt).astimezone(tz)
    return local_dt.strftime("%d/%m/%Y %H:%M") + " COT"


def hoy_colombia():
    """Fecha actual en zona horaria Colombia (America/Bogota)."""
    return datetime.now(pytz.timezone(SUPLEIN_TZ)).date()


class SupleinNotificacionService(models.AbstractModel):
    _name = "suplein.notificacion.service"
    _description = "Despachador central de notificaciones SUPLEIN"

    # ------------------------------------------------------------------
    # Canal y miembros humanos internos
    # ------------------------------------------------------------------
    @api.model
    def _get_human_internal_users(self):
        """Usuarios internos humanos activos (excluye técnicos/API, bots y portal/público)."""
        Users = self.env["res.users"].sudo()
        internal_group = self.env.ref("base.group_user", raise_if_not_found=False)
        excluded_ids = set()
        for xmlid in TECHNICAL_USER_XMLIDS:
            user = self.env.ref(xmlid, raise_if_not_found=False)
            if user:
                excluded_ids.add(user.id)

        domain = [("active", "=", True), ("share", "=", False)]
        if internal_group:
            domain.append(("groups_id", "in", [internal_group.id]))
        if excluded_ids:
            domain.append(("id", "not in", list(excluded_ids)))

        candidates = Users.search(domain, order="id asc")
        return candidates.filtered(lambda u: not self._is_technical_login(u.login))

    @staticmethod
    def _is_technical_login(login):
        low = (login or "").strip().lower()
        return (
            not low
            or low == "__system__"
            or low.endswith("_integration")
            or low.startswith("bot@")
        )

    @api.model
    def _ensure_channel(self):
        """Crea/obtiene de forma idempotente `# SUPLEIN Notificaciones` y suscribe solo humanos internos."""
        Config = self.env["suplein.notificacion.config"].sudo()
        Channel = self.env["discuss.channel"].sudo()
        cfg = Config._get_singleton()
        internal_group = self.env.ref("base.group_user")

        channel = cfg.channel_id
        if not channel or not channel.exists():
            channel = self.env.ref(CHANNEL_XMLID, raise_if_not_found=False)
        if not channel or not channel.exists():
            channel = Channel.search(
                [("name", "=", CHANNEL_NAME), ("channel_type", "=", "channel")],
                order="id asc",
                limit=1,
            )
        if not channel:
            channel = Channel.create(
                {
                    "name": CHANNEL_NAME,
                    "channel_type": "channel",
                    "group_public_id": internal_group.id,
                    "group_ids": [(5, 0, 0)],
                    "description": "Centro unificado de notificaciones operativas de SUPLEIN.",
                }
            )
        else:
            updates = {}
            if channel.group_public_id != internal_group:
                updates["group_public_id"] = internal_group.id
            if channel.group_ids:
                # Sin auto-suscripción por grupo: evita meter cuentas técnicas de integración.
                updates["group_ids"] = [(5, 0, 0)]
            if updates:
                channel.write(updates)

        if cfg.channel_id != channel:
            cfg.write({"channel_id": channel.id})

        # Suscribir únicamente usuarios internos humanos activos (idempotente, sin ruido).
        human_partners = self._get_human_internal_users().mapped("partner_id")
        missing_ids = [pid for pid in human_partners.ids if pid not in channel.channel_partner_ids.ids]
        if missing_ids:
            channel.add_members(partner_ids=missing_ids, post_joined_message=False)

        # Garantizar que cuentas técnicas conocidas no queden suscritas en el canal.
        tech_partner_ids = set()
        for xmlid in TECHNICAL_USER_XMLIDS:
            user = self.env.ref(xmlid, raise_if_not_found=False)
            if user and user.partner_id:
                tech_partner_ids.add(user.partner_id.id)
        if tech_partner_ids:
            stale_members = channel.channel_member_ids.filtered(
                lambda m: m.partner_id.id in tech_partner_ids
            )
            if stale_members:
                stale_members.unlink()

        return channel

    # ------------------------------------------------------------------
    # Construcción HTML segura (SEC-01: escapado estricto XSS)
    # ------------------------------------------------------------------
    @api.model
    def _record_url(self, res_model, res_id):
        """Ruta relativa nativa de Odoo 18 hacia el formulario de un registro."""
        if not res_model or not res_id:
            return ""
        return "/odoo/%s/%s" % (res_model, int(res_id))

    @api.model
    def _action_url(self, action_xmlid):
        """Ruta relativa nativa de Odoo 18 hacia una acción de lista."""
        action = self.env.ref(action_xmlid, raise_if_not_found=False)
        if not action:
            return ""
        return "/odoo/action-%s" % action.id

    @api.model
    def _build_record_link_html(self, label, res_model, res_id):
        url = self._record_url(res_model, res_id)
        if not url:
            return Markup("%s") % escape(str(label or ""))
        return Markup(
            '<a href="%s" data-oe-model="%s" data-oe-id="%s" class="o_mail_redirect">%s</a>'
        ) % (escape(url), escape(res_model), int(res_id), escape(str(label or "")))

    @api.model
    def _build_action_link_html(self, label, action_xmlid):
        url = self._action_url(action_xmlid)
        if not url:
            return Markup("%s") % escape(str(label or ""))
        return Markup('<a href="%s">%s</a>') % (escape(url), escape(str(label or "")))

    @api.model
    def _render_body(self, badge, title, lines=None, record=None, extra_links=None):
        """Construye el cuerpo HTML limpio y escaneable escapando todo texto dinámico."""
        parts = []
        badge_txt = (badge or "[SISTEMA]").strip()
        parts.append(
            Markup("<p><strong>%s</strong> <strong>%s</strong></p>")
            % (escape(badge_txt), escape(str(title or "")))
        )

        items_html = []
        for item in lines or []:
            if item is None:
                continue
            if isinstance(item, dict) and item.get("record"):
                rec = item["record"]
                lbl = item.get("label") or ""
                text = item.get("text") or rec.display_name or str(rec.id)
                link_html = self._build_record_link_html(text, rec._name, rec.id)
                suffix = item.get("suffix") or ""
                suffix_html = Markup(" — %s") % escape(str(suffix)) if suffix else Markup("")
                if lbl:
                    items_html.append(
                        Markup("<li><strong>%s:</strong> %s%s</li>")
                        % (escape(str(lbl)), link_html, suffix_html)
                    )
                else:
                    items_html.append(Markup("<li>%s%s</li>") % (link_html, suffix_html))
            elif isinstance(item, (tuple, list)) and len(item) == 2:
                label, value = item
                items_html.append(
                    Markup("<li><strong>%s:</strong> %s</li>")
                    % (escape(str(label)), escape(str(value)))
                )
            else:
                items_html.append(Markup("<li>%s</li>") % escape(str(item)))

        if items_html:
            parts.append(Markup("<ul>%s</ul>") % Markup("").join(items_html))

        link_fragments = []
        if record and getattr(record, "_name", None) and getattr(record, "id", None):
            rec_label = record.display_name or ("%s #%s" % (record._name, record.id))
            link_fragments.append(
                Markup("Ver registro: %s")
                % self._build_record_link_html(rec_label, record._name, record.id)
            )
        for extra in extra_links or []:
            if extra.get("record"):
                erec = extra["record"]
                elabel = extra.get("label") or erec.display_name or str(erec.id)
                link_fragments.append(self._build_record_link_html(elabel, erec._name, erec.id))
            elif extra.get("action_xmlid"):
                elabel = extra.get("label") or "Ver lista"
                link_fragments.append(self._build_action_link_html(elabel, extra["action_xmlid"]))

        if link_fragments:
            parts.append(Markup("<p>%s</p>") % Markup(" · ").join(link_fragments))

        return Markup("").join(parts)

    # ------------------------------------------------------------------
    # Despachador central (privado, defensivo, anti-duplicados)
    # ------------------------------------------------------------------
    @api.model
    def _is_event_enabled(self, config, event_code, force=False):
        if force:
            return True
        if not config or not config.active_notifications:
            return False
        switch_field = EVENT_SWITCH_MAP.get(event_code)
        if switch_field and switch_field in config._fields:
            return bool(config[switch_field])
        return True

    @api.model
    def _post_to_channel(self, channel, body):
        """Publica el mensaje HTML en Discuss como OdooBot (punto aislado para pruebas)."""
        partner_root = self.env.ref("base.partner_root", raise_if_not_found=False)
        return channel.sudo().with_context(
            mail_create_nosubscribe=True,
            mail_post_autofold=False,
        ).message_post(
            body=body,
            author_id=partner_root.id if partner_root else False,
            message_type="comment",
            subtype_xmlid="mail.mt_comment",
            email_add_signature=False,
        )

    @api.model
    def _notify(
        self,
        event_code,
        title,
        lines=None,
        record=None,
        dedupe_key=None,
        badge=None,
        extra_links=None,
        force=False,
    ):
        """Publica una notificación en `# SUPLEIN Notificaciones`.

        Privado (no invocable por RPC). Nunca lanza excepciones: cualquier error se aísla
        dentro de un savepoint y se registra en el log sin afectar la transacción del llamador.
        Devuelve el `mail.message` creado o `False` si se omitió o falló.
        """
        try:
            with self.env.cr.savepoint():
                # sudo acotado: el despachador puede invocarse desde vendedores, bodega, cron o
                # usuarios técnicos sin derechos sobre la configuración, bitácora o el canal Discuss.
                cfg = self.env["suplein.notificacion.config"].sudo()._get_singleton()
                if not self._is_event_enabled(cfg, event_code, force=force):
                    return False

                Log = self.env["suplein.notificacion.log"].sudo()
                clean_dedupe = (dedupe_key or "").strip()[:255] or False
                if clean_dedupe and Log.search_count([("dedupe_key", "=", clean_dedupe)], limit=1):
                    return False

                channel = self._ensure_channel()
                resolved_badge = badge or EVENT_DEFAULT_BADGE.get(event_code, "[SISTEMA]")
                body = self._render_body(
                    resolved_badge,
                    title,
                    lines=lines,
                    record=record,
                    extra_links=extra_links,
                )

                res_model = record._name if (record and getattr(record, "_name", None)) else False
                res_id = int(record.id) if (record and getattr(record, "id", None)) else False

                # Insertar log primero para aprovechar el índice UNIQUE en dedupe_key ante carreras.
                try:
                    with self.env.cr.savepoint():
                        log_rec = Log.create(
                            {
                                "event_code": str(event_code),
                                "badge": resolved_badge,
                                "title": str(title or "")[:255],
                                "dedupe_key": clean_dedupe,
                                "res_model": res_model,
                                "res_id": res_id,
                                "channel_id": channel.id,
                                "state": "sent",
                            }
                        )
                except psycopg2.IntegrityError:
                    return False

                msg = self._post_to_channel(channel, body)
                log_rec.write({"mail_message_id": msg.id})
                return msg
        except Exception as exc:  # noqa: BLE001 - aislamiento total de errores
            _logger.warning(
                "suplein_notificaciones: error publicando evento %s (%s: %s).",
                event_code,
                type(exc).__name__,
                str(exc)[:200],
            )
            return False

    # ------------------------------------------------------------------
    # Monitores: Promociones (suplein_variantes) y Stock Crítico (BQ)
    # ------------------------------------------------------------------
    @api.model
    def _get_bq_stock_location(self, company=None):
        company = company or self.env.company
        Warehouse = self.env["stock.warehouse"].sudo()
        wh = Warehouse.search([("code", "=", "BQ"), ("company_id", "=", company.id)], limit=1)
        if not wh:
            wh = Warehouse.search([("code", "=", "BQ")], limit=1)
        return wh.lot_stock_id if wh else self.env["stock.location"]

    @api.model
    def _get_stock_threshold(self):
        cfg = self.env["suplein.notificacion.config"].sudo()._get_singleton()
        if cfg.stock_threshold and cfg.stock_threshold > 0:
            return cfg.stock_threshold
        # Reutiliza el umbral configurado en Alertas de stock sin depender de si el SMS está activo.
        sms_cfg = self.env["product.product"].sudo()._suplein_stock_alert_config()
        return max(1, int(sms_cfg.get("threshold") or 2))

    @api.model
    def _bq_qty_by_product(self, products, bq_loc):
        """Suma real de `stock.quant.quantity` en `BQ/Existencias` (y sub-ubicaciones).

        Lee directamente de `stock.quant` (una sola consulta agrupada, solo lectura) para evitar
        cachés obsoletas de `qty_available` tras validar entregas o ajustes en la misma transacción.
        """
        if not products or not bq_loc:
            return {}
        Quant = self.env["stock.quant"].sudo()
        Quant.flush_model(["product_id", "location_id", "quantity"])
        grupos = Quant._read_group(
            [("product_id", "in", products.ids), ("location_id", "child_of", bq_loc.id)],
            ["product_id"],
            ["quantity:sum"],
        )
        return {prod.id: qty or 0.0 for prod, qty in grupos}

    @api.model
    def _init_stock_baseline(self):
        """Inicializa el baseline de stock en BQ/Existencias sin emitir notificaciones."""
        bq_loc = self._get_bq_stock_location()
        if not bq_loc:
            return 0
        threshold = self._get_stock_threshold()
        Product = self.env["product.product"].sudo()
        State = self.env["suplein.notificacion.state"].sudo()
        products = Product.search(
            [("active", "=", True), ("type", "=", "consu"), ("is_storable", "=", True)]
        )
        qty_map = self._bq_qty_by_product(products, bq_loc)
        existing = {
            s.product_id.id: s for s in State.search([("scope", "=", "stock")])
        }
        to_create = []
        for prod in products:
            st = "low" if qty_map.get(prod.id, 0.0) < threshold else "ok"
            if prod.id not in existing:
                to_create.append({"scope": "stock", "product_id": prod.id, "last_state": st})
        if to_create:
            State.create(to_create)
        return len(products)

    @api.model
    def _init_promo_baseline(self, now=None):
        """Inicializa el baseline de promociones sin emitir notificaciones."""
        now = now or fields.Datetime.now()
        Product = self.env["product.product"].sudo()
        State = self.env["suplein.notificacion.state"].sudo()
        products = Product.search([("active", "=", True), ("suplein_promo_price", ">", 0)])
        existing = {
            s.product_id.id: s for s in State.search([("scope", "=", "promo")])
        }
        to_create = []
        for prod in products:
            estado = prod._suplein_promo_estado(now)
            if prod.id not in existing:
                to_create.append(
                    {
                        "scope": "promo",
                        "product_id": prod.id,
                        "last_state": estado,
                        "last_promo_price": prod.suplein_promo_price or 0.0,
                        "last_promo_end": prod.suplein_promo_end_date or False,
                    }
                )
        if to_create:
            State.create(to_create)
        return len(products)

    @api.model
    def _check_stock_critical(self, product_ids=None):
        """Detecta cruces bajo el umbral de stock en BQ/Existencias y reposiciones."""
        try:
            with self.env.cr.savepoint():
                bq_loc = self._get_bq_stock_location()
                if not bq_loc:
                    return 0
                threshold = self._get_stock_threshold()
                Product = self.env["product.product"].sudo()
                State = self.env["suplein.notificacion.state"].sudo()
                domain = [
                    ("active", "=", True),
                    ("type", "=", "consu"),
                    ("is_storable", "=", True),
                ]
                if product_ids is not None:
                    if not product_ids:
                        return 0
                    domain.append(("id", "in", list(product_ids)))
                products = Product.search(domain)
                if not products:
                    return 0

                qty_map = self._bq_qty_by_product(products, bq_loc)
                states = {
                    s.product_id.id: s
                    for s in State.search(
                        [("scope", "=", "stock"), ("product_id", "in", products.ids)]
                    )
                }
                notified = 0
                for prod in products:
                    if getattr(prod, "suplein_stock_alert_exclude", False):
                        continue
                    qty = qty_map.get(prod.id, 0.0)
                    qty_txt = "%d" % int(qty) if float(qty).is_integer() else "%.2f" % qty
                    curr = "low" if qty < threshold else "ok"
                    tracker = states.get(prod.id)
                    sku = prod.default_code or "Sin SKU"
                    name = prod.with_context(display_default_code=False).display_name

                    if not tracker:
                        State.create(
                            {"scope": "stock", "product_id": prod.id, "last_state": curr}
                        )
                        if curr == "low":
                            if self._notify(
                                "stock_critical",
                                "Stock crítico en BQ/Existencias: %s" % name,
                                [
                                    ("Variante", name),
                                    ("SKU", sku),
                                    ("Stock actual (BQ/Existencias)", "%s uds" % qty_txt),
                                    ("Umbral configurado", "< %s uds" % threshold),
                                ],
                                record=prod,
                            ):
                                notified += 1
                        continue

                    prev = tracker.last_state
                    if prev == curr:
                        continue
                    tracker.write({"last_state": curr})
                    if curr == "low":
                        if self._notify(
                            "stock_critical",
                            "Stock crítico en BQ/Existencias: %s" % name,
                            [
                                ("Variante", name),
                                ("SKU", sku),
                                ("Stock actual (BQ/Existencias)", "%s uds" % qty_txt),
                                ("Umbral configurado", "< %s uds" % threshold),
                            ],
                            record=prod,
                        ):
                            notified += 1
                    elif prev == "low" and curr == "ok":
                        if self._notify(
                            "stock_critical",
                            "Stock repuesto en BQ/Existencias: %s" % name,
                            [
                                ("Variante", name),
                                ("SKU", sku),
                                ("Stock actual (BQ/Existencias)", "%s uds" % qty_txt),
                                ("Umbral configurado", "≥ %s uds" % threshold),
                            ],
                            record=prod,
                        ):
                            notified += 1
                return notified
        except Exception as exc:  # noqa: BLE001 - nunca bloquear operaciones de stock/cron
            _logger.warning("suplein_notificaciones: error monitoreando stock (%s).", type(exc).__name__)
            return 0

    @api.model
    def _check_promos(self, product_ids=None, now=None):
        """Detecta promociones activadas, vencidas y próximas a vencer (≤ 24 h)."""
        try:
            with self.env.cr.savepoint():
                now = now or fields.Datetime.now()
                Product = self.env["product.product"].sudo()
                State = self.env["suplein.notificacion.state"].sudo()

                state_domain = [("scope", "=", "promo")]
                if product_ids is not None:
                    if not product_ids:
                        return 0
                    state_domain.append(("product_id", "in", list(product_ids)))
                trackers = State.search(state_domain)
                tracker_by_pid = {t.product_id.id: t for t in trackers}

                prod_domain = [("active", "=", True)]
                if product_ids is not None:
                    prod_domain.append(("id", "in", list(product_ids)))
                else:
                    if tracker_by_pid:
                        prod_domain += [
                            "|",
                            ("suplein_promo_price", ">", 0),
                            ("id", "in", list(tracker_by_pid.keys())),
                        ]
                    else:
                        prod_domain.append(("suplein_promo_price", ">", 0))
                products = Product.search(prod_domain)
                notified = 0

                for prod in products:
                    curr = prod._suplein_promo_estado(now)
                    tracker = tracker_by_pid.get(prod.id)
                    prev = tracker.last_state if tracker else None
                    sku = prod.default_code or "Sin SKU"
                    name = prod.with_context(display_default_code=False).display_name
                    regular = prod.lst_price
                    promo = prod.suplein_promo_price or 0.0
                    start_key = (
                        prod.suplein_promo_start_date.strftime("%Y%m%d%H%M")
                        if prod.suplein_promo_start_date
                        else "none"
                    )
                    end_key = (
                        prod.suplein_promo_end_date.strftime("%Y%m%d%H%M")
                        if prod.suplein_promo_end_date
                        else "none"
                    )

                    # 1) Activación: pasa a active desde scheduled (o nueva oferta activa con inicio)
                    if curr == "active" and prev != "active":
                        pct = round((1.0 - (promo / regular)) * 100.0) if regular > 0 else 0
                        dedupe = "promo_activated:%s:%s:%s:%s" % (
                            prod.id, int(round(promo)), start_key, end_key
                        )
                        lines = [
                            ("Variante", name),
                            ("SKU", sku),
                            (
                                "Precio",
                                "%s → %s (-%d%% OFF)" % (fmt_cop(regular), fmt_cop(promo), pct),
                            ),
                            (
                                "Vence",
                                fmt_dt_colombia(prod.suplein_promo_end_date)
                                if prod.suplein_promo_end_date
                                else "Sin fecha fin",
                            ),
                        ]
                        if self._notify(
                            "promo_activated",
                            "Promoción activada: %s" % name,
                            lines,
                            record=prod,
                            dedupe_key=dedupe,
                        ):
                            notified += 1

                    # 2) Vencimiento: active -> expired
                    elif prev == "active" and curr == "expired":
                        dedupe = "promo_expired:%s:%s:%s" % (
                            prod.id, int(round(promo or (tracker.last_promo_price if tracker else 0))), end_key
                        )
                        if self._notify(
                            "promo_expired",
                            "Promoción vencida: %s" % name,
                            [
                                ("Variante", name),
                                ("SKU", sku),
                                ("Precio regular restaurado", fmt_cop(regular)),
                            ],
                            record=prod,
                            dedupe_key=dedupe,
                        ):
                            notified += 1

                    # 3) Aviso previo ≤ 24 h para ofertas activas con fecha fin
                    if curr == "active" and prod.suplein_promo_end_date:
                        remaining = prod.suplein_promo_end_date - now
                        if timedelta(0) < remaining <= timedelta(hours=24):
                            hours_left = max(1, int(remaining.total_seconds() // 3600))
                            pct = round((1.0 - (promo / regular)) * 100.0) if regular > 0 else 0
                            dedupe = "promo_expiring_24h:%s:%s" % (prod.id, end_key)
                            if self._notify(
                                "promo_expiring_24h",
                                "Promoción por vencer (≤ 24 h): %s" % name,
                                [
                                    ("Variante", name),
                                    ("SKU", sku),
                                    (
                                        "Precio actual",
                                        "%s → %s (-%d%% OFF)" % (fmt_cop(regular), fmt_cop(promo), pct),
                                    ),
                                    ("Tiempo restante", "≈ %s h" % hours_left),
                                    ("Finaliza", fmt_dt_colombia(prod.suplein_promo_end_date)),
                                ],
                                record=prod,
                                dedupe_key=dedupe,
                            ):
                                notified += 1

                    # Persistir estado actual
                    vals = {
                        "last_state": curr,
                        "last_promo_price": promo,
                        "last_promo_end": prod.suplein_promo_end_date or False,
                    }
                    if tracker:
                        if (
                            tracker.last_state != curr
                            or tracker.last_promo_price != promo
                            or (tracker.last_promo_end or False) != (prod.suplein_promo_end_date or False)
                        ):
                            tracker.write(vals)
                    elif curr != "none":
                        State.create(dict(vals, scope="promo", product_id=prod.id))

                return notified
        except Exception as exc:  # noqa: BLE001 - nunca bloquear catálogo/cron
            _logger.warning("suplein_notificaciones: error monitoreando promos (%s).", type(exc).__name__)
            return 0

    @api.model
    def _cron_check_promos_and_stock(self):
        """Cron periódico: revisa transiciones de promociones y stock crítico en BQ."""
        p_count = self._check_promos()
        s_count = self._check_stock_critical()
        return {"promos": p_count, "stock": s_count}

    # ------------------------------------------------------------------
    # Resúmenes diarios matutinos (8:00 a. m. Colombia / 13:00 UTC)
    # ------------------------------------------------------------------
    @api.model
    def _send_recompra_daily_digest(self, hoy=None):
        """Resumen diario de clientes que entran hoy en hito 0 días o 7 días de recompra."""
        hoy = hoy or hoy_colombia()
        Seg = self.env["suplein.reventa.seguimiento"].sudo()
        abiertos = [("estado", "in", ("pendiente", "por_vencer"))]
        hito_0d = Seg.search(abiertos + [("fecha_aviso_0d", "=", hoy)], order="id asc")
        hito_7d = Seg.search(abiertos + [("fecha_aviso_7d", "=", hoy)], order="id asc")
        if not hito_0d and not hito_7d:
            return False

        lines = [
            ("Fecha", hoy.strftime("%d/%m/%Y")),
            ("Hito 0 días (se acaba hoy)", "%s cliente(s)" % len(hito_0d)),
            ("Hito 7 días (quedan 7 días)", "%s cliente(s)" % len(hito_7d)),
        ]
        for rec in hito_0d[:5]:
            lines.append(
                {
                    "label": "0d",
                    "record": rec,
                    "text": "%s — %s" % (rec.partner_id.name or "", rec.product_id.display_name or ""),
                }
            )
        for rec in hito_7d[:5]:
            lines.append(
                {
                    "label": "7d",
                    "record": rec,
                    "text": "%s — %s" % (rec.partner_id.name or "", rec.product_id.display_name or ""),
                }
            )
        total = len(hito_0d) + len(hito_7d)
        return self._notify(
            "recompra_daily_digest",
            "Resumen diario de recompra (%s seguimientos hoy)" % total,
            lines,
            dedupe_key="recompra_daily_digest:%s" % hoy.isoformat(),
            extra_links=[
                {
                    "label": "Abrir lista de seguimientos de recompra",
                    "action_xmlid": "suplein_reventa.suplein_reventa_seguimiento_action",
                }
            ],
        )

    @api.model
    def _send_lots_expiring_digest(self, hoy=None):
        """Resumen diario de lotes en franja crítica (vencidos, ≤15d, ≤30d, ≤60d) con stock > 0."""
        hoy = hoy or hoy_colombia()
        Lot = self.env["stock.lot"].sudo()
        lotes = Lot.search(
            [("estado_vencimiento", "in", ("vencido", "alerta_15d", "alerta_30d", "alerta_60d"))],
            order="dias_restantes asc, id asc",
        ).filtered(lambda l: l.product_qty > 0)
        if not lotes:
            return False

        counts = {"vencido": 0, "alerta_15d": 0, "alerta_30d": 0, "alerta_60d": 0}
        for l in lotes:
            counts[l.estado_vencimiento] = counts.get(l.estado_vencimiento, 0) + 1

        lines = [
            ("Fecha", hoy.strftime("%d/%m/%Y")),
            ("Vencidos (con stock)", "%s lote(s)" % counts["vencido"]),
            ("Críticos (≤ 15 días)", "%s lote(s)" % counts["alerta_15d"]),
            ("Alerta media (≤ 30 días)", "%s lote(s)" % counts["alerta_30d"]),
            ("Preventivos (≤ 60 días)", "%s lote(s)" % counts["alerta_60d"]),
        ]
        etiquetas = {
            "vencido": "VENCIDO",
            "alerta_15d": "≤15d",
            "alerta_30d": "≤30d",
            "alerta_60d": "≤60d",
        }
        for lot in lotes[:8]:
            qty = lot.product_qty
            qty_txt = "%d" % int(qty) if float(qty).is_integer() else "%.2f" % qty
            dias_txt = (
                "vencido hace %d d" % abs(lot.dias_restantes)
                if lot.dias_restantes <= 0
                else "vence en %d d" % lot.dias_restantes
            )
            lines.append(
                {
                    "label": etiquetas.get(lot.estado_vencimiento, "Lote"),
                    "record": lot,
                    "text": "%s (%s)" % (lot.name, lot.product_id.display_name or ""),
                    "suffix": "%s uds · %s" % (qty_txt, dias_txt),
                }
            )

        return self._notify(
            "lots_expiring_digest",
            "Lotes en alerta de vencimiento (%s con stock)" % len(lotes),
            lines,
            dedupe_key="lots_expiring_digest:%s" % hoy.isoformat(),
            extra_links=[
                {
                    "label": "Ver tablero de vencimientos de lotes",
                    "action_xmlid": "suplein_vencimientos.action_stock_lot_vencimientos",
                }
            ],
        )

    @api.model
    def _send_birthdays_daily_digest(self, hoy=None):
        """Resumen diario si hoy hay clientes con cumpleaños registrado (incluye 29-feb en 28-feb)."""
        hoy = hoy or hoy_colombia()
        dias = {(hoy.month, hoy.day)}
        if (hoy.month, hoy.day) == (2, 28) and not calendar.isleap(hoy.year):
            dias.add((2, 29))

        Partner = self.env["res.partner"].sudo()
        cumplen = Partner.search(
            [("active", "=", True), ("suplein_birthday", "!=", False)],
            order="name asc, id asc",
        ).filtered(lambda p: (p.suplein_birthday.month, p.suplein_birthday.day) in dias)
        if not cumplen:
            return False

        lines = [
            ("Fecha", hoy.strftime("%d/%m/%Y")),
            ("Cumpleañeros hoy", "%s cliente(s)" % len(cumplen)),
        ]
        for partner in cumplen[:15]:
            extras = []
            if partner.suplein_es_premium:
                extras.append("Premium")
            tel = partner.mobile or partner.phone
            if tel:
                extras.append(tel)
            lines.append(
                {
                    "label": "Cliente",
                    "record": partner,
                    "text": partner.name or str(partner.id),
                    "suffix": " · ".join(extras) if extras else "",
                }
            )
        return self._notify(
            "birthdays_daily_digest",
            "Cumpleaños de clientes hoy (%s)" % len(cumplen),
            lines,
            dedupe_key="birthdays_daily_digest:%s" % hoy.isoformat(),
        )

    @api.model
    def _cron_daily_digests(self, hoy=None):
        """Cron diario matutino (13:00 UTC / 8:00 a. m. Colombia): recompra, lotes y cumpleaños."""
        hoy = hoy or hoy_colombia()
        results = {}
        for key, method in (
            ("recompra", self._send_recompra_daily_digest),
            ("lots", self._send_lots_expiring_digest),
            ("birthdays", self._send_birthdays_daily_digest),
        ):
            try:
                results[key] = bool(method(hoy=hoy))
            except Exception as exc:  # noqa: BLE001 - aislar cada resumen
                _logger.warning(
                    "suplein_notificaciones: error en resumen diario %s (%s).",
                    key,
                    type(exc).__name__,
                )
                results[key] = False
        return results
