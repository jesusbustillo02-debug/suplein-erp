# -*- coding: utf-8 -*-
"""Cola de salida Odoo -> WooCommerce (un trabajo por plantilla de producto).

- El payload se construye al PROCESAR (siempre con el estado vigente), así que encolar varias veces
  el mismo producto se fusiona en un solo trabajo pendiente.
- `suplein_woo.dry_run` != '0' (por defecto '1'): se leen datos de Woo (GET, solo lectura) para
  enlazar por SKU, pero ninguna escritura se envía; el payload simulado queda registrado.
- Fallos: backoff exponencial (60 s ... 6 h) y tope de intentos. Sin credenciales: el trabajo queda
  pendiente con un aviso claro y se reintenta después, sin excepciones crudas.
- Nunca se borra nada en WooCommerce: un producto archivado pasa a `draft`.
"""
import json
import logging
import threading
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .. import woo_client
from ..woo_client import WooApiError, WooClient

_logger = logging.getLogger(__name__)

PARAM_DRY_RUN = "suplein_woo.dry_run"
BACKOFF_BASE_SECONDS = 60
BACKOFF_MAX_SECONDS = 6 * 3600
MAX_ATTEMPTS = 10
BATCH_SIZE = 50
CONFIG_RETRY_MINUTES = 10


class SyncConflict(Exception):
    """Conflicto de datos (p. ej. un SKU simple que en Woo es una variación)."""


class SupleinWooOutbox(models.Model):
    _name = "suplein.woo.outbox"
    _description = "Cola de salida hacia WooCommerce"
    _order = "id desc"

    product_tmpl_id = fields.Many2one("product.template", string="Producto", required=True,
                                      ondelete="cascade", index=True, readonly=True)
    motivo = fields.Char(string="Motivo", readonly=True)
    state = fields.Selection(
        [("pending", "Pendiente"), ("sent", "Enviado"), ("error", "Error (reintentará)"),
         ("skipped", "Omitido / simulado")],
        string="Estado", required=True, default="pending", readonly=True, index=True)
    dry_run = fields.Boolean(string="Simulación", readonly=True)
    attempts = fields.Integer(string="Intentos", readonly=True, default=0)
    next_retry_at = fields.Datetime(string="Próximo intento", readonly=True, index=True,
                                    default=fields.Datetime.now)
    processed_at = fields.Datetime(string="Procesado el", readonly=True)
    payload_json = fields.Text(string="Payload (JSON)", readonly=True)
    note = fields.Char(string="Resultado", readonly=True)
    last_error = fields.Char(string="Último error / aviso", readonly=True)

    # ------------------------------------------------------------------
    # Encolado
    # ------------------------------------------------------------------
    @api.model
    def _enqueue(self, templates, motivo="manual"):
        """Encola plantillas elegibles (o archivadas ya enlazadas). Fusiona con un trabajo abierto.

        `sudo` acotado: solo escribe esta cola interna, para que cualquier usuario que edite un
        producto (sin acceso a la cola) no vea su guardado bloqueado."""
        queue = self.sudo()
        created = queue
        for tmpl in templates.with_context(active_test=False):
            ok, _motivo = tmpl._woo_eligibility()
            if not ok:
                continue
            if not tmpl.active and not tmpl._woo_linked():
                continue
            abierto = queue.search([("product_tmpl_id", "=", tmpl.id),
                                    ("state", "in", ("pending", "error"))], limit=1)
            if abierto:
                abierto.write({"state": "pending", "attempts": 0, "motivo": motivo,
                               "next_retry_at": fields.Datetime.now(), "last_error": False})
                created |= abierto
            else:
                created |= queue.create({"product_tmpl_id": tmpl.id, "motivo": motivo})
        return created

    # ------------------------------------------------------------------
    # Cron y procesamiento
    # ------------------------------------------------------------------
    @api.model
    def _dry_run_activo(self):
        # sudo acotado: solo lectura de esta clave (el gerente de ventas no accede a ir.config_parameter).
        valor = (self.env["ir.config_parameter"].sudo().get_param(PARAM_DRY_RUN, "1") or "1").strip()
        return valor != "0"

    @api.model
    def _cron_sincronizar(self):
        self._detectar_cambios()
        auto_commit = not getattr(threading.current_thread(), "testing", False)
        return self._procesar_pendientes(auto_commit=auto_commit)

    @api.model
    def _detectar_cambios(self):
        """Encola plantillas con línea base cuyo stock cambió o cuya promoción empezó/venció."""
        Product = self.env["product.product"]
        productos = Product.search([
            ("default_code", "!=", False), ("type", "!=", "service"),
            ("suplein_woo_last_qty", ">=", 0), ("product_tmpl_id.suplein_woo_sync_exclude", "=", False),
            "|", ("product_tmpl_id.suplein_woo_product_id", ">", 0), ("suplein_woo_simple_product_id", ">", 0),
        ])
        now = fields.Datetime.now()
        cambiados = self.env["product.template"]
        motivos = set()
        for p in productos:
            if max(0, int(p.qty_available)) != p.suplein_woo_last_qty:
                cambiados |= p.product_tmpl_id
                motivos.add("stock")
            if p._suplein_promo_vigente(now) != p.suplein_woo_last_promo:
                cambiados |= p.product_tmpl_id
                motivos.add("promoción")
        if cambiados:
            self._enqueue(cambiados, "cambio de " + " y ".join(sorted(motivos)))
        return cambiados

    @api.model
    def _backoff_seconds(self, attempts):
        return min(BACKOFF_BASE_SECONDS * (2 ** max(attempts - 1, 0)), BACKOFF_MAX_SECONDS)

    @api.model
    def _procesar_pendientes(self, limit=BATCH_SIZE, auto_commit=False):
        ahora = fields.Datetime.now()
        lote = self.search([
            ("state", "in", ("pending", "error")), ("attempts", "<", MAX_ATTEMPTS),
            "|", ("next_retry_at", "=", False), ("next_retry_at", "<=", ahora),
        ], order="id asc", limit=limit)
        config = woo_client.get_config()
        if not config:
            aviso = woo_client.missing_config_message()
            _logger.warning("Puente Woo: %s Se reintentará luego.", aviso)
            lote.write({"state": "pending", "last_error": aviso,
                        "next_retry_at": ahora + timedelta(minutes=CONFIG_RETRY_MINUTES)})
            return {"omitido": True, "enviados": 0, "fallidos": 0, "simulados": 0}
        client = WooClient(config)
        dry_run = self._dry_run_activo()
        res = {"omitido": False, "enviados": 0, "fallidos": 0, "simulados": 0}
        for job in lote:
            resultado = job._procesar(client, dry_run, config)
            res[resultado] += 1
            if auto_commit:
                # Confirma cada trabajo: el ID de Woo ya creado nunca debe perderse por un fallo posterior.
                self.env.cr.commit()
        return res

    def _procesar(self, client, dry_run, config):
        """Procesa un trabajo. Devuelve 'enviados', 'fallidos' o 'simulados'."""
        self.ensure_one()
        tmpl = self.product_tmpl_id.with_context(active_test=False)
        ok, motivo = tmpl._woo_eligibility()
        if not ok or (not tmpl.active and not tmpl._woo_linked()):
            self.write({"state": "skipped", "note": motivo or "Archivado y sin enlazar.",
                        "processed_at": fields.Datetime.now(), "last_error": False})
            return "simulados"
        log = []
        try:
            accion = self._sync_template(tmpl, client, dry_run, log)
        except (WooApiError, SyncConflict) as exc:
            mensaje = exc.summary if isinstance(exc, WooApiError) else str(exc)
            self._registrar_fallo(mensaje, log, config)
            return "fallidos"
        vals = {"attempts": self.attempts + 1, "processed_at": fields.Datetime.now(),
                "payload_json": json.dumps(log, ensure_ascii=False, sort_keys=True, indent=1),
                "last_error": False, "next_retry_at": False, "dry_run": dry_run, "note": accion}
        if dry_run:
            vals.update({"state": "skipped", "note": "Simulación (dry_run): %s" % accion})
        else:
            vals["state"] = "sent"
        self.write(vals)
        return "simulados" if dry_run else "enviados"

    def _registrar_fallo(self, mensaje, log, config):
        intentos = self.attempts + 1
        self.write({
            "state": "error", "attempts": intentos,
            "payload_json": json.dumps(log, ensure_ascii=False, sort_keys=True, indent=1),
            "next_retry_at": fields.Datetime.now() + timedelta(seconds=self._backoff_seconds(intentos)),
            "last_error": woo_client.sanitize(mensaje, config),
        })
        _logger.warning("Puente Woo: trabajo id=%s falló (%s), intento %s.", self.id, self.last_error, intentos)

    # ------------------------------------------------------------------
    # Construcción de campos Woo
    # ------------------------------------------------------------------
    @api.model
    def _precio(self, valor):
        return str(int(round(valor)))

    @api.model
    def _woo_fields(self, tmpl, product, now):
        """Campos Woo de un producto simple o de una variación (precio, promo, stock, SKU)."""
        regular = int(round(product.lst_price))
        sale, fecha_fin = "", ""
        if product._suplein_promo_vigente(now):
            promo = int(round(product.suplein_promo_price))
            if 0 < promo < regular:
                sale = str(promo)
                if product.suplein_promo_end_date:
                    fecha_fin = fields.Datetime.to_datetime(product.suplein_promo_end_date).strftime("%Y-%m-%dT%H:%M:%S")
        qty = max(0, int(product.qty_available))
        return {
            "sku": product.default_code,
            "regular_price": str(regular),
            "sale_price": sale,
            "date_on_sale_to_gmt": fecha_fin,
            "manage_stock": True,
            "stock_quantity": qty,
            "stock_status": "instock" if qty > 0 else "outofstock",
        }

    # ------------------------------------------------------------------
    # Sincronización de una plantilla
    # ------------------------------------------------------------------
    def _sync_template(self, tmpl, client, dry_run, log):
        """Ejecuta (o simula) las llamadas Woo de una plantilla. Devuelve la acción realizada."""
        def write(method, path, body):
            log.append({"method": method, "path": path, "body": body})
            if dry_run:
                return {"id": 0}
            return client.request(method, path, payload=body)

        now = fields.Datetime.now()
        ctx_skip = tmpl.with_context(**{"suplein_woo_skip": True})

        if not tmpl.active:
            if tmpl.suplein_woo_product_id:
                write("PUT", "products/%s" % tmpl.suplein_woo_product_id, {"status": "draft"})
            for p in tmpl.product_variant_ids.filtered("suplein_woo_simple_product_id"):
                write("PUT", "products/%s" % p.suplein_woo_simple_product_id, {"status": "draft"})
            return "archivado -> draft"

        # Variante archivada de una plantilla activa que existe como simple en Woo: a borrador.
        for p in tmpl.product_variant_ids.filtered(lambda v: not v.active and v.suplein_woo_simple_product_id):
            write("PUT", "products/%s" % p.suplein_woo_simple_product_id, {"status": "draft"})
        activos = tmpl.product_variant_ids.filtered("active")
        variantes = activos.filtered("default_code")
        accion = self._sync_variable(ctx_skip, variantes, client, dry_run, write, now) \
            if len(activos) > 1 else self._sync_simple(ctx_skip, variantes[:1], client, dry_run, write, now)
        # Línea base para que el cron solo detecte cambios posteriores.
        for p in variantes:
            p.with_context(suplein_woo_skip=True).write({
                "suplein_woo_last_qty": max(0, int(p.qty_available)),
                "suplein_woo_last_promo": p._suplein_promo_vigente(now),
            })
        ctx_skip.suplein_woo_last_promo = tmpl._suplein_promo_vigente(now)
        return accion

    def _sync_simple(self, tmpl, variantes, client, dry_run, write, now):
        producto = variantes[0]
        campos = self._woo_fields(tmpl, producto, now)
        pid = tmpl.suplein_woo_product_id
        if not pid:
            found = client.find_by_sku(producto.default_code)
            if found:
                if found.get("type") == "variation" or found.get("parent_id"):
                    raise SyncConflict(_("El SKU %s es una variación en WooCommerce; no se duplica.",
                                         producto.default_code))
                pid = int(found["id"])
                tmpl.suplein_woo_product_id = pid
        if pid:
            write("PUT", "products/%s" % pid, campos)
            return "actualizado"
        body = dict(campos, name=tmpl.name, type="simple", status="draft")
        resp = write("POST", "products", body)
        if not dry_run:
            tmpl.suplein_woo_product_id = int(resp["id"])
        return "creado (draft)"

    def _sync_variable(self, tmpl, variantes, client, dry_run, write, now):
        pid = tmpl.suplein_woo_product_id
        creado = False
        if not pid:
            simples = self._detectar_simples(tmpl, variantes, client)
            if simples is not None:
                return self._sync_simples(tmpl, variantes, simples, dry_run, write, now)
        if not pid:
            for p in variantes:
                found = client.find_by_sku(p.default_code)
                if not found:
                    continue
                if not (found.get("type") == "variation" or found.get("parent_id")):
                    raise SyncConflict(_("El SKU %s ya existe en WooCommerce como producto simple; no se duplica.",
                                         p.default_code))
                pid = int(found["parent_id"])
                tmpl.suplein_woo_product_id = pid
                if not p.suplein_woo_variation_id:
                    p.suplein_woo_variation_id = int(found["id"])
                break
        if not pid:
            atributos = [{"name": line.attribute_id.name, "visible": True, "variation": True,
                          "options": line.value_ids.mapped("name")}
                         for line in tmpl.attribute_line_ids]
            resp = write("POST", "products", {"name": tmpl.name, "type": "variable", "status": "draft",
                                              "attributes": atributos})
            creado = True
            if not dry_run:
                pid = int(resp["id"])
                tmpl.suplein_woo_product_id = pid
        ruta = "products/%s/variations" % (pid or "{nuevo}")
        for p in variantes:
            campos = self._woo_fields(tmpl, p, now)
            vid = p.suplein_woo_variation_id
            if not vid and pid:
                found = client.find_variation_by_sku(pid, p.default_code)
                if found:
                    vid = int(found["id"])
                    p.suplein_woo_variation_id = vid
            if vid:
                write("PUT", "%s/%s" % (ruta, vid), campos)
            else:
                attrs = [{"name": v.attribute_id.name, "option": v.name}
                         for v in p.product_template_attribute_value_ids]
                resp = write("POST", ruta, dict(campos, attributes=attrs))
                if not dry_run:
                    p.suplein_woo_variation_id = int(resp["id"])
        return "creado (draft) con variaciones" if creado else "actualizado con variaciones"

    # ------------------------------------------------------------------
    # Acciones de la interfaz (solo gerente de ventas, por ACL)
    # ------------------------------------------------------------------
    @api.model
    def _notificacion(self, titulo, mensaje, tipo="info"):
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"title": titulo, "message": mensaje, "type": tipo, "sticky": False}}

    def action_probar_conexion(self):
        self.check_access("write")
        config = woo_client.get_config()
        modo = "SIMULACIÓN (dry_run)" if self._dry_run_activo() else "REAL"
        if not config:
            return self._notificacion(_("WooCommerce"), woo_client.missing_config_message(), "warning")
        try:
            WooClient(config).request("GET", "products", params={"per_page": 1})
        except WooApiError as exc:
            return self._notificacion(_("WooCommerce: conexión fallida"), exc.summary, "danger")
        return self._notificacion(_("WooCommerce: conexión correcta"), _("Modo de escritura: %s.", modo), "success")

    def action_encolar_catalogo(self):
        self.check_access("write")
        templates = self.env["product.template"].with_context(active_test=False).search([
            ("type", "!=", "service"), ("suplein_woo_sync_exclude", "=", False),
            "|", ("active", "=", True), ("suplein_woo_product_id", ">", 0)])
        jobs = self._enqueue(templates, "sincronización completa")
        return self._notificacion(_("Cola WooCommerce"),
                                  _("%s productos encolados para sincronizar.", len(jobs)), "success")

    def action_procesar_cola(self):
        self.check_access("write")
        res = self._procesar_pendientes()
        if res["omitido"]:
            return self._notificacion(_("Cola WooCommerce"), woo_client.missing_config_message(), "warning")
        return self._notificacion(
            _("Cola WooCommerce"),
            _("Enviados: %(e)s · Simulados: %(s)s · Con error: %(f)s", e=res["enviados"],
              s=res["simulados"], f=res["fallidos"]), "info")

    def action_reintentar(self):
        for job in self.filtered(lambda j: j.state in ("error", "pending")):
            job.write({"state": "pending", "attempts": 0, "next_retry_at": fields.Datetime.now()})
        return True

    # ------------------------------------------------------------------
    # Variantes de Odoo que en Woo son productos SIMPLES independientes
    # ------------------------------------------------------------------
    def _detectar_simples(self, tmpl, variantes, client):
        """{variante: id_simple_o_0} si alguna variante ya es un producto simple en Woo; si no, None.
        Mezclar simples con variaciones del mismo producto se rechaza (no se puede enlazar con seguridad)."""
        mapa, hay_simple = {}, False
        for p in variantes:
            sid = p.suplein_woo_simple_product_id
            if sid:
                mapa[p], hay_simple = sid, True
                continue
            found = client.find_by_sku(p.default_code)
            if not found:
                mapa[p] = 0
            elif found.get("type") == "variation" or found.get("parent_id"):
                if hay_simple or any(mapa.values()):
                    raise SyncConflict(_("El SKU %s es una variación en WooCommerce y otras variantes son productos simples.", p.default_code))
                mapa[p] = None   # marca de variación
            else:
                mapa[p], hay_simple = int(found["id"]), True
        if not hay_simple:
            return None
        if any(v is None for v in mapa.values()):
            raise SyncConflict(_("Variantes mezcladas entre productos simples y variaciones en WooCommerce; no se duplica."))
        return mapa

    def _sync_simples(self, tmpl, variantes, mapa, dry_run, write, now):
        creadas = 0
        for p, sid in mapa.items():
            campos = self._woo_fields(tmpl, p, now)
            if sid:
                if not p.suplein_woo_simple_product_id:
                    p.suplein_woo_simple_product_id = sid
                write("PUT", "products/%s" % sid, campos)
            else:
                resp = write("POST", "products", dict(campos, name=p.display_name, type="simple", status="draft"))
                creadas += 1
                if not dry_run:
                    p.suplein_woo_simple_product_id = int(resp["id"])
        return "actualizado como productos simples" + (" (%s creados en draft)" % creadas if creadas else "")
