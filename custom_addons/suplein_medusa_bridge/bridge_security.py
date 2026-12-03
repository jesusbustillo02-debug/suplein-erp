# -*- coding: utf-8 -*-
"""Autenticación HMAC-SHA256 y saneamiento de errores del puente Odoo ↔ Medusa v2.

Módulo sin dependencias del ORM: lo usan el controlador (entrada) y la cola de salida.

Contrato de firma (idéntico en ambas direcciones):
    X-Suplein-Timestamp: segundos Unix UTC (entero, solo dígitos)
    X-Suplein-Signature: "sha256=" + hex en minúsculas de
        HMAC_SHA256(secreto, b"<timestamp>." + cuerpo_crudo)

El timestamp va dentro del mensaje firmado: no se puede reutilizar una firma con otra hora.
Se rechaza cualquier petición con |ahora - timestamp| > 300 s (anti-replay, ±5 minutos) y la
comparación es en tiempo constante (hmac.compare_digest).

Secretos: solo desde os.environ. Un secreto ausente, vacío o de menos de 32 caracteres se trata
como no configurado (fail-closed). Nunca se registran en logs ni se devuelven al cliente.
"""
import hashlib
import hmac
import os
import re
import time
from urllib.parse import urlsplit

ENV_WEBHOOK_SECRET = "SUPLEIN_MEDUSA_WEBHOOK_SECRET"
ENV_OUTBOX_URL = "SUPLEIN_MEDUSA_OUTBOX_URL"
ENV_OUTBOX_SECRET = "SUPLEIN_MEDUSA_OUTBOX_SECRET"
SECRET_ENV_NAMES = (ENV_WEBHOOK_SECRET, ENV_OUTBOX_SECRET)

HEADER_TIMESTAMP = "X-Suplein-Timestamp"
HEADER_SIGNATURE = "X-Suplein-Signature"
HEADER_EVENT_ID = "X-Suplein-Event-Id"
SIGNATURE_PREFIX = "sha256="

MAX_SKEW_SECONDS = 300
MIN_SECRET_LENGTH = 32

_TIMESTAMP_RE = re.compile(r"^[0-9]{1,12}$")
_SIGNATURE_RE = re.compile(r"^sha256=[0-9a-f]{64}$")
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "host.docker.internal"}


class BridgeAuthError(Exception):
    """Fallo de autenticación. `status` es el código HTTP y `reason` un código corto sin secretos."""

    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status
        self.reason = reason


def get_secret(env_name):
    """Devuelve el secreto de `os.environ` o None si falta, está vacío o es demasiado corto."""
    value = (os.environ.get(env_name) or "").strip()
    if len(value) < MIN_SECRET_LENGTH:
        return None
    return value


def compute_signature(secret, timestamp, raw_body):
    """Firma "sha256=<hex>" de b"<timestamp>." + raw_body con el secreto dado."""
    if not secret:
        raise ValueError("secreto vacío")
    if not isinstance(raw_body, (bytes, bytearray)):
        raise TypeError("el cuerpo debe firmarse en bytes crudos")
    message = str(timestamp).encode("ascii") + b"." + bytes(raw_body)
    return SIGNATURE_PREFIX + hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def sign_headers(secret, raw_body, now=None):
    """Cabeceras de firma para una petición saliente."""
    timestamp = str(int(time.time() if now is None else now))
    return {
        HEADER_TIMESTAMP: timestamp,
        HEADER_SIGNATURE: compute_signature(secret, timestamp, raw_body),
    }


def verify_request(headers, raw_body, secret, now=None):
    """Valida firma y ventana de tiempo. Devuelve el timestamp o lanza BridgeAuthError.

    503 si el secreto no está configurado (fail-closed); 401 ante cualquier otro fallo.
    """
    if not secret:
        raise BridgeAuthError(503, "not_configured")
    timestamp = (headers.get(HEADER_TIMESTAMP) or "").strip()
    if not _TIMESTAMP_RE.match(timestamp):
        raise BridgeAuthError(401, "bad_timestamp")
    current = int(time.time() if now is None else now)
    if abs(current - int(timestamp)) > MAX_SKEW_SECONDS:
        raise BridgeAuthError(401, "stale_timestamp")
    received = (headers.get(HEADER_SIGNATURE) or "").strip()
    if not _SIGNATURE_RE.match(received):
        raise BridgeAuthError(401, "bad_signature")
    expected = compute_signature(secret, timestamp, raw_body)
    if not hmac.compare_digest(expected.encode("ascii"), received.encode("ascii")):
        raise BridgeAuthError(401, "bad_signature")
    return int(timestamp)


def outbox_url_allowed(url):
    """Solo HTTPS (HTTP únicamente hacia loopback/host.docker.internal) y sin credenciales en la URL."""
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return False
    if not parts.hostname or parts.username or parts.password:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and parts.hostname in _LOOPBACK_HOSTS


# ---------------------------------------------------------------------------
# Saneamiento de errores (sin datos personales ni secretos)
# ---------------------------------------------------------------------------
_URL_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://\S+")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_NUMBER_RE = re.compile(r"\+?\d[\d\s().-]{5,}\d")


def sanitize_error(value, max_len=240):
    """Resumen corto de un error: sin URLs, correos, teléfonos/documentos ni secretos."""
    if isinstance(value, BaseException):
        text = "%s: %s" % (type(value).__name__, value)
    else:
        text = str(value or "")
    for name in SECRET_ENV_NAMES:
        secret = (os.environ.get(name) or "").strip()
        if secret:
            text = text.replace(secret, "[secreto]")
    text = _URL_RE.sub("[url]", text)
    text = _EMAIL_RE.sub("[email]", text)
    text = _NUMBER_RE.sub("[num]", text)
    text = " ".join(text.split())
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text
