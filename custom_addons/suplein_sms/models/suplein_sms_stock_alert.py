# -*- coding: utf-8 -*-
"""Alerta interna por SMS de stock bajo (a un número de SUPLEIN, nunca a clientes).

- Configuración en `ir.config_parameter` (`suplein_sms.stock_alert_*`), editable por el gerente de
  ventas desde SMS Marketing > Alertas de stock. Desactivada por defecto.
- El envío usa el servicio LabsMobile de `suplein_reventa` (dry_run, GSM-7 <= 155, tope diario).
- SEC-01: todo lo que envía es privado (no invocable por RPC).
"""
import logging
import re

from odoo import _, api, fields, models
from odoo.modules import module as odoo_module
from odoo.exceptions import AccessError, ValidationError

from odoo.addons.suplein_reventa.models.labsmobile_service import MAX_LEN

_logger = logging.getLogger(__name__)

PARAM_ENABLED = "suplein_sms.stock_alert_enabled"
PARAM_PHONE = "suplein_sms.stock_alert_phone"
PARAM_THRESHOLD = "suplein_sms.stock_alert_threshold"
PARAM_MESSAGE = "suplein_sms.stock_alert_message"
THRESHOLD_DEFAULT = 2
MESSAGE_DEFAULT = "SUPLEIN STOCK: {producto} ({sku}) agotado o critico. Stock actual: {stock} uds."
VARIABLES = ("producto", "sku", "stock")
_VARIABLE_RE = re.compile(r"\{(%s)\}" % "|".join(VARIABLES))
_LLAVES_RE = re.compile(r"\{[^{}]*\}")


class ProductProduct(models.Model):
    _inherit = "product.product"

    suplein_stock_alert_sent = fields.Boolean(
        string="Alerta de stock enviada", readonly=True, copy=False, default=False,
        help="Ya se avisó por SMS que este producto está bajo el umbral. Se limpia solo al reponer.")
    suplein_stock_alert_exclude = fields.Boolean(
        string="Sin alerta de stock bajo", default=False,
        help="No enviar la alerta interna por SMS cuando este producto baje del umbral.")

    @api.model
    def _suplein_stock_alert_config(self):
        # sudo acotado a la lectura de 4 parámetros propios.
        icp = self.env["ir.config_parameter"].sudo()
        try:
            umbral = int(str(icp.get_param(PARAM_THRESHOLD, THRESHOLD_DEFAULT)).strip())
        except ValueError:
            umbral = THRESHOLD_DEFAULT
        # El texto se edita en «Mensajes automáticos» (regla stock_alert); el parámetro es respaldo.
        rule = self.env["suplein.sms.auto.rule"]._get_rule("stock_alert")
        return {
            "enabled": str(icp.get_param(PARAM_ENABLED, "0")).strip().lower() in ("1", "true", "yes", "on"),
            "phone": (icp.get_param(PARAM_PHONE) or "").strip(),
            "threshold": umbral,
            "message": ((rule.body if rule else "") or "").strip()
                       or (icp.get_param(PARAM_MESSAGE) or "").strip() or MESSAGE_DEFAULT,
        }

    def _suplein_stock_alert_mensaje(self, plantilla):
        """Texto GSM-7 <= 155. Si no cabe, se acorta el nombre del producto, no el resto."""
        self.ensure_one()
        svc = self.env["suplein.labsmobile.service"]
        stock = self.qty_available
        valores = {
            "sku": self.default_code or "sin SKU",
            "stock": int(stock) if stock == int(stock) else round(stock, 2),
        }
        nombre = svc.sanitize_gsm(self.with_context(display_default_code=False).display_name, MAX_LEN)

        def armar(producto):
            todos = dict(valores, producto=producto)
            return _VARIABLE_RE.sub(lambda m: str(todos[m.group(1)]), plantilla)

        espacio = max(10, MAX_LEN - len(svc.sanitize_gsm(armar(""), 1000)))
        if len(nombre) > espacio:
            nombre = svc.sanitize_gsm(nombre, espacio)
        return svc.sanitize_gsm(armar(nombre))

    @api.model
    def _cron_suplein_stock_alert(self):
        """Rearma los productos repuestos y avisa los que están bajo el umbral. Devuelve el número
        de avisos enviados (o simulados)."""
        cfg = self._suplein_stock_alert_config()
        productos = self.search([("active", "=", True), ("type", "=", "consu"),
                                 ("is_storable", "=", True)])
        bajos = productos.filtered(lambda p: p.qty_available < cfg["threshold"])
        (productos - bajos).filtered("suplein_stock_alert_sent").write(
            {"suplein_stock_alert_sent": False})

        rule = self.env["suplein.sms.auto.rule"]._get_rule("stock_alert")
        if not cfg["enabled"] or (rule and not rule.active_sending):
            return 0
        svc = self.env["suplein.labsmobile.service"]
        destino = svc.normalize_phone_co(cfg["phone"])
        if not destino:
            _logger.warning("suplein_sms: alerta de stock activa sin un celular válido; no se envía.")
            return 0
        sms_cfg = svc._get_config()
        if not (sms_cfg["username"] and sms_cfg["api_token"]):
            _logger.warning("suplein_sms: LabsMobile sin credenciales; alertas de stock en espera.")
            return 0

        en_test = bool(odoo_module.current_test) or self.env.registry.in_test_mode()
        enviados = 0
        pendientes = bajos.filtered(
            lambda p: not p.suplein_stock_alert_sent and not p.suplein_stock_alert_exclude)
        for producto in pendientes:
            # Se consulta antes de enviar: cada intento también sumaría al contador diario.
            if not sms_cfg["dry_run"]:
                usados, tope = self.env["suplein.sms.campaign"]._cupo_hoy()
                if usados >= tope:
                    break
            texto = producto._suplein_stock_alert_mensaje(cfg["message"])
            res = svc._send_sms(destino, texto)
            if res["error"] == "tope_diario":
                break
            Log = self.env["suplein.sms.log"]
            # sudo acotado: el historial no tiene permiso de creación para ningún usuario.
            Log.sudo().create(dict(Log._vals_resultado(res), phone=destino, body=texto,
                                   origin="stock_alert", user_id=self.env.uid))
            if res["ok"]:
                producto.suplein_stock_alert_sent = True
                enviados += 1
            if not en_test:
                self.env.cr.commit()      # un fallo posterior no debe repetir este SMS
            if not res["ok"]:
                break                     # LabsMobile falla: se reintenta en la próxima pasada
        return enviados


class ProductTemplate(models.Model):
    _inherit = "product.template"

    suplein_stock_alert_exclude = fields.Boolean(
        string="Sin alerta de stock bajo", compute="_compute_suplein_stock_alert_exclude",
        inverse="_inverse_suplein_stock_alert_exclude",
        help="No enviar la alerta interna por SMS para ninguna variante de este producto.")

    @api.depends("product_variant_ids.suplein_stock_alert_exclude")
    def _compute_suplein_stock_alert_exclude(self):
        for tmpl in self:
            variantes = tmpl.product_variant_ids
            tmpl.suplein_stock_alert_exclude = bool(variantes) and all(
                variantes.mapped("suplein_stock_alert_exclude"))

    def _inverse_suplein_stock_alert_exclude(self):
        for tmpl in self:
            tmpl.product_variant_ids.suplein_stock_alert_exclude = tmpl.suplein_stock_alert_exclude


class SupleinSmsStockAlertConfig(models.TransientModel):
    _name = "suplein.sms.stock.alert.config"
    _description = "Configuración de alertas de stock por SMS"

    enabled = fields.Boolean(string="Alertas activas")
    phone = fields.Char(string="Celular interno", help="3XXXXXXXXX o 573XXXXXXXXX")
    threshold = fields.Integer(string="Umbral", help="Se avisa cuando las unidades son menores que este número.")
    message = fields.Char(string="Mensaje", help="Variables: {producto}, {sku}, {stock}")
    low_count = fields.Integer(string="Productos bajo el umbral sin avisar", readonly=True)

    def _check_manager(self):
        if not (self.env.su or self.env.user.has_group("sales_team.group_sale_manager")):
            raise AccessError(_("Solo un gerente de ventas puede configurar las alertas de stock."))

    @api.model
    def default_get(self, fields_list):
        self._check_manager()
        res = super().default_get(fields_list)
        Product = self.env["product.product"]
        cfg = Product._suplein_stock_alert_config()
        candidatos = Product.sudo().search([
            ("type", "=", "consu"), ("is_storable", "=", True),
            ("suplein_stock_alert_exclude", "=", False), ("suplein_stock_alert_sent", "=", False)])
        res.update(cfg, low_count=len(candidatos.filtered(lambda p: p.qty_available < cfg["threshold"])))
        return res

    def action_save(self):
        self.ensure_one()
        self._check_manager()
        phone = (self.phone or "").strip()
        message = (self.message or "").strip() or MESSAGE_DEFAULT
        svc = self.env["suplein.labsmobile.service"]
        if (phone or self.enabled) and not svc.normalize_phone_co(phone):
            raise ValidationError(_("Ingrese un celular colombiano válido (3XXXXXXXXX o 573XXXXXXXXX)."))
        malas = [v for v in _LLAVES_RE.findall(message) if v[1:-1] not in VARIABLES]
        if malas:
            raise ValidationError(_("Variables no reconocidas: %s.", ", ".join(malas)))
        if len(svc.sanitize_gsm(_VARIABLE_RE.sub("", message), 1000)) > MAX_LEN - 20:
            raise ValidationError(_("El mensaje es muy largo: deje espacio para el producto (máx. 155)."))
        # sudo acotado a escribir los 4 parámetros propios, tras comprobar el grupo.
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param(PARAM_ENABLED, "1" if self.enabled else "0")
        icp.set_param(PARAM_PHONE, phone)
        icp.set_param(PARAM_THRESHOLD, str(self.threshold))
        icp.set_param(PARAM_MESSAGE, message)
        rule = self.env["suplein.sms.auto.rule"]._get_rule("stock_alert")
        if rule and rule.body != message:
            rule.write({"body": message})    # una sola fuente de texto
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"title": _("Alertas de stock"), "message": _("Configuración guardada."),
                           "type": "success", "sticky": False}}
