# -*- coding: utf-8 -*-
"""Cliente mínimo de la API JSON de LabsMobile (https://api.labsmobile.com/json/send).

Configuración (la variable de entorno tiene prioridad sobre ir.config_parameter):
  LABSMOBILE_USERNAME   / suplein_reventa.labsmobile_username
  LABSMOBILE_API_TOKEN  / suplein_reventa.labsmobile_api_token
  LABSMOBILE_SENDER     / suplein_reventa.labsmobile_sender      (remitente "tpoa")
  LABSMOBILE_DRY_RUN    / suplein_reventa.labsmobile_dry_run     ("1" por defecto)
  LABSMOBILE_DAILY_LIMIT / suplein_reventa.labsmobile_daily_limit (300 por defecto)

Seguridad:
- El modo simulación está ACTIVO salvo que se ponga explícitamente en "0".
- Ningún método de este servicio es invocable por RPC (`_send_sms` privado y `@api.private` en
  los auxiliares): un usuario portal o interno no puede mandar SMS a números arbitrarios (SEC-01).
- `_send_sms` exige el grupo Ventas (vendedor) o el superusuario (cron).
- Tope diario de envíos reales (hora de Colombia) con contador atómico: un error o un abuso no
  puede vaciar el saldo de LabsMobile.
- Nunca se registran en logs el token, el usuario, el teléfono ni el texto del mensaje; solo
  códigos de resultado. Sin credenciales, el envío se omite con una advertencia (no lanza).
"""
import logging
import os
import re
import unicodedata
from datetime import datetime

import pytz
import requests

from odoo import _, api, fields, models
from odoo.exceptions import AccessError

_logger = logging.getLogger(__name__)

API_URL = "https://api.labsmobile.com/json/send"
TIMEOUT = 15
MAX_LEN = 155
PARAM_PREFIX = "suplein_reventa.labsmobile_"
# Subconjunto ASCII del alfabeto GSM-7 básico: cualquier otro carácter forzaría UCS-2 (70 car.).
_GSM_SAFE = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
                " .,:;!?-'()/%$@&+=#*\"\n")
DAILY_LIMIT_DEFAULT = 300
DAILY_LIMIT_MAX = 5000
GRUPO_ENVIO_XMLID = "sales_team.group_sale_salesman"
SUPLEIN_TZ = "America/Bogota"


class SupleinLabsmobileCupo(models.Model):
    """Contador de SMS reales enviados por día (Colombia). Solo lo escribe `_send_sms` con un
    UPSERT atómico parametrizado; los administradores pueden leerlo para auditoría."""
    _name = "suplein.labsmobile.cupo"
    _description = "Cupo diario de SMS LabsMobile"
    _order = "fecha desc"
    _rec_name = "fecha"

    fecha = fields.Date(string="Fecha", required=True, readonly=True)
    enviados = fields.Integer(string="SMS reales", required=True, readonly=True, default=0)

    _sql_constraints = [("fecha_unique", "UNIQUE(fecha)", "Un solo contador por día.")]

    @api.model
    def _consumir(self, limite):
        """Suma 1 al contador de hoy y devuelve True si sigue dentro del `limite`. Atómico entre
        transacciones concurrentes (cron y botones) gracias a ON CONFLICT ... DO UPDATE."""
        hoy = datetime.now(pytz.timezone(SUPLEIN_TZ)).date()
        self.env.cr.execute("""
            INSERT INTO suplein_labsmobile_cupo (fecha, enviados, create_uid, write_uid,
                                                 create_date, write_date)
                 VALUES (%s, 1, %s, %s, (now() at time zone 'UTC'), (now() at time zone 'UTC'))
            ON CONFLICT (fecha) DO UPDATE
                    SET enviados = suplein_labsmobile_cupo.enviados + 1,
                        write_uid = EXCLUDED.write_uid, write_date = EXCLUDED.write_date
              RETURNING enviados
        """, (hoy, self.env.uid, self.env.uid))
        enviados = self.env.cr.fetchone()[0]
        self.invalidate_model(["enviados"])
        return enviados <= limite


class SupleinLabsmobileService(models.AbstractModel):
    _name = "suplein.labsmobile.service"
    _description = "Servicio de SMS LabsMobile (SUPLEIN)"

    # ------------------------------------------------------------------
    # Configuración
    # ------------------------------------------------------------------
    @api.model
    def _get_config(self):
        # sudo acotado a la lectura de 4 parámetros propios: ir.config_parameter solo es
        # legible por administradores y el envío lo puede disparar un vendedor o el cron.
        icp = self.env["ir.config_parameter"].sudo()

        def value(key):
            env_val = os.environ.get("LABSMOBILE_%s" % key.upper())
            if env_val not in (None, ""):
                return env_val.strip()
            return (icp.get_param(PARAM_PREFIX + key) or "").strip()

        dry = value("dry_run")
        try:
            limite = int(value("daily_limit") or DAILY_LIMIT_DEFAULT)
        except ValueError:
            limite = DAILY_LIMIT_DEFAULT
        return {
            "username": value("username"),
            "api_token": value("api_token"),
            "sender": value("sender") or "SUPLEIN",
            "dry_run": dry.lower() not in ("0", "false", "no", "off"),
            "daily_limit": max(0, min(limite, DAILY_LIMIT_MAX)),
        }

    @api.model
    def _check_puede_enviar(self):
        """Solo vendedores (o superiores) y el superusuario del cron pueden disparar SMS."""
        if self.env.su or self.env.user._is_superuser() or self.env.user.has_group(GRUPO_ENVIO_XMLID):
            return
        raise AccessError(_("No tiene permiso para enviar SMS."))

    # ------------------------------------------------------------------
    # Utilidades
    # ------------------------------------------------------------------
    @api.private
    @api.model
    def normalize_phone_co(self, raw):
        """Teléfono colombiano -> E.164 sin '+': 573XXXXXXXXX. None si no es un móvil válido."""
        digits = re.sub(r"\D", "", str(raw or ""))
        if digits.startswith("0057"):
            digits = digits[2:]
        if len(digits) == 12 and digits.startswith("57"):
            digits = digits[2:]
        if len(digits) == 10 and digits.startswith("3"):
            return "57" + digits
        return None

    @api.private
    @api.model
    def sanitize_gsm(self, text, max_len=MAX_LEN):
        """Quita tildes/emojis, deja solo GSM-7 seguro, colapsa espacios y corta a max_len."""
        text = unicodedata.normalize("NFKD", str(text or ""))
        text = "".join(c for c in text if not unicodedata.combining(c))
        text = "".join(c if c in _GSM_SAFE else " " for c in text)
        text = re.sub(r"[ \t]+", " ", text).strip()
        if len(text) > max_len:
            cut = text[:max_len + 1].rsplit(" ", 1)[0]
            text = (cut if len(cut) >= max_len // 2 else text[:max_len]).rstrip(" ,;:-")
        return text

    # ------------------------------------------------------------------
    # Envío
    # ------------------------------------------------------------------
    @api.model
    def _send_sms(self, msisdn, message, force_test=False):
        """Envía un SMS. Devuelve dict {ok, dry_run, code, error}; nunca lanza por red/config.

        Privado (no RPC). Lanza AccessError si el usuario no es vendedor ni superusuario.
        ok=True solo si LabsMobile responde code "0". En simulación se envía con test=1
        (LabsMobile valida pero no entrega) y no consume el cupo diario."""
        self._check_puede_enviar()
        cfg = self._get_config()
        dry_run = cfg["dry_run"] or force_test
        res = {"ok": False, "dry_run": dry_run, "code": None, "error": None}
        if not msisdn:
            res["error"] = "telefono_invalido"
            return res
        if not (cfg["username"] and cfg["api_token"]):
            res["error"] = "sin_credenciales"
            _logger.warning("LabsMobile: faltan credenciales; SMS no enviado (simulacion=%s).", dry_run)
            return res
        payload = {
            "message": self.sanitize_gsm(message),
            "tpoa": self.sanitize_gsm(cfg["sender"], 11) or "SUPLEIN",
            "recipient": [{"msisdn": msisdn}],
        }
        if dry_run:
            payload["test"] = 1
        # sudo acotado al contador propio (sin ACL de escritura para nadie): cuenta el envío real
        # antes de hacerlo, así dos procesos concurrentes no pueden superar el tope.
        elif not self.env["suplein.labsmobile.cupo"].sudo()._consumir(cfg["daily_limit"]):
            res["error"] = "tope_diario"
            _logger.warning("LabsMobile: tope diario de %s SMS alcanzado; envío omitido.", cfg["daily_limit"])
            return res
        try:
            resp = requests.post(API_URL, json=payload, auth=(cfg["username"], cfg["api_token"]),
                                 headers={"Content-Type": "application/json"}, timeout=TIMEOUT)
            data = resp.json() if resp.content else {}
        except (requests.RequestException, ValueError) as exc:
            res["error"] = "error_red"
            _logger.warning("LabsMobile: fallo de conexion o respuesta invalida (%s).", type(exc).__name__)
            return res
        res["code"] = str(data.get("code")) if data.get("code") is not None else str(resp.status_code)
        res["ok"] = resp.status_code == 200 and res["code"] == "0"
        if not res["ok"]:
            res["error"] = "rechazado"
            _logger.warning("LabsMobile: envio rechazado (HTTP %s, code %s).", resp.status_code, res["code"])
        return res
