# -*- coding: utf-8 -*-
"""Utilidades de prueba: un WooCommerce falso en memoria. Cero llamadas reales a suplein.com."""
import json
import os
from unittest.mock import patch

from odoo import Command
from odoo.tests import TransactionCase

REQ = "odoo.addons.suplein_woo_bridge.woo_client.requests.request"
ENV = {
    "SUPLEIN_WOO_URL": "https://woo.invalid",
    "SUPLEIN_WOO_CONSUMER_KEY": "ck_test_key",
    "SUPLEIN_WOO_CONSUMER_SECRET": "cs_test_secret",
}


class FakeResponse:
    def __init__(self, status, data, text="respuesta de prueba"):
        self.text = text
        self.status_code = status
        self._data = data

    def json(self):
        return self._data


class FakeWoo:
    """products: {id: dict}; variations: {(pid, vid): dict}. Registra todas las llamadas."""

    def __init__(self):
        self.products, self.variations, self.calls = {}, {}, []
        self.next_id = 1000
        self.fail_with = None
        self.headers_seen = []

    def _id(self):
        self.next_id += 1
        return self.next_id

    def __call__(self, method, url, params=None, json=None, headers=None, auth=None, timeout=None, allow_redirects=None):
        assert url.startswith("https://woo.invalid/wp-json/wc/v3/"), url
        assert auth == ("ck_test_key", "cs_test_secret")
        assert headers["Accept"] == "application/json" and headers["User-Agent"].startswith("Mozilla/5.0")
        assert (json is None) or headers["Content-Type"] == "application/json"
        self.headers_seen.append(headers)
        path = url.split("/wp-json/wc/v3/")[1].strip("/")
        self.calls.append((method, path, params, json))
        if self.fail_with:
            return FakeResponse(self.fail_with, {"code": "woocommerce_rest_error", "message": "boom https://x.y/z"})
        parts = path.split("/")
        if parts == ["products"]:
            if method == "GET":
                sku = (params or {}).get("sku")
                if sku is None:
                    return FakeResponse(200, list(self.products.values())[:(params or {}).get("per_page", 10)])
                found = [dict(p) for p in self.products.values() if p.get("sku") == sku]
                found += [dict(v, type="variation") for (pid, _v), v in self.variations.items()
                          if v.get("sku") == sku]
                return FakeResponse(200, found)
            pid = self._id()
            self.products[pid] = dict(json, id=pid, type=json.get("type", "simple"))
            return FakeResponse(201, self.products[pid])
        if len(parts) == 2 and method == "PUT":
            self.products[int(parts[1])].update(json)
            return FakeResponse(200, self.products[int(parts[1])])
        if len(parts) == 3 and parts[2] == "variations":
            pid = int(parts[1])
            if method == "GET":
                return FakeResponse(200, [dict(v) for (p, _), v in self.variations.items()
                                          if p == pid and v.get("sku") == (params or {}).get("sku")])
            vid = self._id()
            self.variations[(pid, vid)] = dict(json, id=vid, parent_id=pid)
            return FakeResponse(201, self.variations[(pid, vid)])
        if len(parts) == 4 and parts[2] == "variations" and method == "PUT":
            self.variations[(int(parts[1]), int(parts[3]))].update(json)
            return FakeResponse(200, {})
        return FakeResponse(404, {"code": "no_route", "message": "no"})

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]


class WooCommon(TransactionCase):

    def setUp(self):
        super().setUp()
        self.woo = FakeWoo()
        for patcher in (patch(REQ, self.woo), patch.dict(os.environ, ENV)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.Outbox = self.env["suplein.woo.outbox"]
        # La BD de pruebas es la real: aislar de trabajos y líneas base reales (se revierte al terminar).
        self.Outbox.search([]).unlink()
        self.env["product.product"].with_context(active_test=False, suplein_woo_skip=True).search([
            ("suplein_woo_last_qty", ">=", 0)]).write({"suplein_woo_last_qty": -1})
        self.set_dry_run(False)
        self.wh = self.env["stock.warehouse"].search([], limit=1)

    def set_dry_run(self, on):
        self.env["ir.config_parameter"].set_param("suplein_woo.dry_run", "1" if on else "0")

    def producto(self, sku, price=50000, qty=0, **vals):
        tmpl = self.env["product.template"].create(dict({
            "name": "Prod Woo %s" % sku, "type": "consu", "is_storable": True,
            "list_price": price, "default_code": sku}, **vals))
        if qty:
            self.stock(tmpl.product_variant_id, qty)
        return tmpl

    def stock(self, product, qty):
        self.env["stock.quant"].with_context(inventory_mode=True).create({
            "product_id": product.id, "location_id": self.wh.lot_stock_id.id,
            "inventory_quantity": qty}).action_apply_inventory()

    def variable(self, sku_a, sku_b, price=100000):
        attr = self.env["product.attribute"].create({
            "name": "Tamaño woo test", "create_variant": "always",
            "value_ids": [Command.create({"name": "2LB"}), Command.create({"name": "5LB"})]})
        tmpl = self.env["product.template"].create({
            "name": "Proteina Woo variable", "type": "consu", "is_storable": True, "list_price": price,
            "attribute_line_ids": [Command.create({
                "attribute_id": attr.id, "value_ids": [Command.set(attr.value_ids.ids)]})]})
        va, vb = tmpl.product_variant_ids.sorted("id")
        va.default_code, vb.default_code = sku_a, sku_b
        return tmpl, va, vb

    def sync(self, *templates):
        """Encola y procesa; devuelve los trabajos."""
        jobs = self.Outbox._enqueue(self.env["product.template"].union(*templates), "test")
        self.Outbox._procesar_pendientes()
        return jobs

    def payload(self, job):
        return json.loads(job.payload_json)
