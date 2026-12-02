# -*- coding: utf-8 -*-
"""Cliente mínimo de la API JSON de LabsMobile (https://api.labsmobile.com/json/send).

Configuración (la variable de entorno tiene prioridad sobre ir.config_parameter):
  LABSMOBILE_USERNAME   / suplein_reventa.labsmobile_username
  LABSMOBILE_API_TOKEN  / suplein_reventa.labsmobile_api_token
  LABSMOBILE_SENDER     / suplein_reventa.labsmobile_sender      (remitente "tpoa")
  LABSMOBILE_DRY_RUN    / suplein_reventa.labsmobile_dry_run     ("1" por defecto)

Seguridad: el modo simulación está ACTIVO salvo que se ponga explícitamente en "0". Nunca se
registran en logs el token, el usuario, el teléfono ni el texto del mensaje; solo códigos de
resultado. Sin credenciales, el envío se omite con una advertencia (no lanza excepción).
"""
import logging
import os
import re
import unicodedata

import requests

from odoo import api, models

_logger = logging.getLogger(__name__)

API_URL = "https://api.labsmobile.com/json/send"
TIMEOUT = 15
MAX_LEN = 155
PARAM_PREFIX = "suplein_reventa.labsmobile_"
# Subconjunto ASCII del alfabeto GSM-7 básico: cualquier otro carácter forzaría UCS-2 (70 car.).
_GSM_SAFE = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
                " .,:;!?-'()/%$@&+=#*\"\n")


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
        return {
            "username": value("username"),
            "api_token": value("api_token"),
            "sender": value("sender") or "SUPLEIN",
            "dry_run": dry.lower() not in ("0", "false", "no", "off"),
        }

    # ------------------------------------------------------------------
    # Utilidades
    # ------------------------------------------------------------------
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
    def send_sms(self, msisdn, message, force_test=False):
        """Envía un SMS. Devuelve dict {ok, dry_run, code, error}; nunca lanza por red/config.

        ok=True solo si LabsMobile responde code "0". En simulación se envía con test=1
        (LabsMobile valida pero no entrega)."""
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
