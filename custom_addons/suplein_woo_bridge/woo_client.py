# -*- coding: utf-8 -*-
"""Cliente mínimo de la API REST v3 de WooCommerce (solo Odoo -> WooCommerce).

- Credenciales únicamente desde variables de entorno; autenticación HTTP Basic sobre HTTPS.
- Nunca incluye URL, llaves ni cuerpos de respuesta completos en los errores.
- Toda la E/S pasa por `requests.request`, único punto que los tests reemplazan.
"""
import logging
import os
import re
from urllib.parse import urlparse

import requests

_logger = logging.getLogger(__name__)

ENV_URL = "SUPLEIN_WOO_URL"
ENV_KEY = "SUPLEIN_WOO_CONSUMER_KEY"
ENV_SECRET = "SUPLEIN_WOO_CONSUMER_SECRET"
API_PREFIX = "/wp-json/wc/v3/"
HTTP_TIMEOUT = 20
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

_URL_RE = re.compile(r"https?://\S+")


class WooApiError(Exception):
    """Error de la API o de red, con un resumen ya saneado."""

    def __init__(self, summary, status=None):
        super().__init__(summary)
        self.summary = summary
        self.status = status


def get_config():
    """Devuelve {'url', 'key', 'secret'} o None si falta algo o la URL no es HTTPS válida."""
    url = (os.environ.get(ENV_URL) or "").strip().rstrip("/")
    key = (os.environ.get(ENV_KEY) or "").strip()
    secret = (os.environ.get(ENV_SECRET) or "").strip()
    if not (url and key and secret):
        return None
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return None
    return {"url": url, "key": key, "secret": secret}


def missing_config_message():
    faltan = [name for name in (ENV_URL, ENV_KEY, ENV_SECRET) if not (os.environ.get(name) or "").strip()]
    if faltan:
        return "Falta configuración de WooCommerce: defina %s en el entorno." % ", ".join(faltan)
    return "%s debe ser una URL https:// válida (sin usuario ni contraseña)." % ENV_URL


def sanitize(text, config=None, limit=240):
    text = _URL_RE.sub("[url]", str(text or ""))
    if config:
        for secret in (config.get("key"), config.get("secret")):
            if secret:
                text = text.replace(secret, "[oculto]")
    return text[:limit]


class WooClient:
    def __init__(self, config):
        self.config = config

    @staticmethod
    def _headers(with_body):
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if with_body:
            headers["Content-Type"] = "application/json"
        return headers

    def request(self, method, path, params=None, payload=None):
        url = self.config["url"] + API_PREFIX + path.lstrip("/")
        try:
            response = requests.request(
                method, url, params=params, json=payload, headers=self._headers(payload is not None),
                auth=(self.config["key"], self.config["secret"]),
                timeout=HTTP_TIMEOUT, allow_redirects=False)
        except requests.RequestException as exc:
            raise WooApiError("Error de red: %s" % type(exc).__name__) from None
        status = response.status_code
        try:
            data = response.json()
        except ValueError:
            data = None
        if 200 <= status < 300:
            return data
        # Diagnóstico interno: primeros 200 caracteres de la respuesta, sin URLs ni credenciales.
        _logger.warning("WooCommerce %s %s -> HTTP %s: %s", method, path.split("?")[0], status,
                        sanitize(getattr(response, "text", ""), self.config, limit=200))
        detalle = ""
        if isinstance(data, dict):
            detalle = " %s %s" % (data.get("code") or "", data.get("message") or "")
        raise WooApiError(sanitize("HTTP %s%s" % (status, detalle), self.config), status)

    def find_by_sku(self, sku):
        """Producto o variación de Woo con ese SKU exacto, o None."""
        items = self.request("GET", "products", params={"sku": sku}) or []
        for item in items:
            if isinstance(item, dict) and (item.get("sku") or "").strip().upper() == sku.upper():
                return item
        return None

    def find_variation_by_sku(self, product_id, sku):
        items = self.request("GET", "products/%s/variations" % int(product_id), params={"sku": sku}) or []
        for item in items:
            if isinstance(item, dict) and (item.get("sku") or "").strip().upper() == sku.upper():
                return item
        return None
