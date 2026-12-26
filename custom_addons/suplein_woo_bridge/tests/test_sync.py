# -*- coding: utf-8 -*-
import os
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import tagged

from .common import ENV, WooCommon


@tagged("post_install", "-at_install")
class TestWooSync(WooCommon):

    # --- enlace por SKU -------------------------------------------------------------
    def test_enlaza_por_sku_existente_sin_duplicar(self):
        self.woo.products[77] = {"id": 77, "sku": "TEST-W-LINK", "type": "simple"}
        tmpl = self.producto("TEST-W-LINK", price=45000)
        self.sync(tmpl)
        self.assertEqual(tmpl.suplein_woo_product_id, 77)
        self.assertFalse([c for c in self.woo.writes() if c[0] == "POST"])
        self.assertEqual(self.woo.products[77]["regular_price"], "45000")
        self.assertEqual(len(self.woo.products), 1)

    def test_no_duplica_si_sku_es_variacion(self):
        self.woo.variations[(5, 6)] = {"id": 6, "sku": "TEST-W-VAR", "parent_id": 5}
        tmpl = self.producto("TEST-W-VAR")
        job = self.sync(tmpl)
        self.assertEqual(job.state, "error")
        self.assertFalse(self.woo.writes())

    # --- creación -------------------------------------------------------------------
    def test_crea_en_borrador(self):
        tmpl = self.producto("TEST-W-NEW", price=80000, qty=7)
        job = self.sync(tmpl)
        post = [c for c in self.woo.writes() if c[0] == "POST"]
        self.assertEqual(len(post), 1)
        body = post[0][3]
        self.assertEqual((body["status"], body["type"], body["sku"]), ("draft", "simple", "TEST-W-NEW"))
        self.assertEqual((body["regular_price"], body["stock_quantity"], body["stock_status"]),
                         ("80000", 7, "instock"))
        self.assertEqual(job.state, "sent")
        self.assertTrue(tmpl.suplein_woo_product_id)

    def test_crea_variable_con_variaciones_en_borrador(self):
        tmpl, va, vb = self.variable("TEST-W-VA", "TEST-W-VB")
        vb.suplein_variant_price = 90000
        self.stock(va, 3)
        self.sync(tmpl)
        parent = self.woo.products[tmpl.suplein_woo_product_id]
        self.assertEqual((parent["type"], parent["status"]), ("variable", "draft"))
        self.assertTrue(parent["attributes"][0]["variation"])
        variaciones = {v["sku"]: v for v in self.woo.variations.values()}
        self.assertEqual(variaciones["TEST-W-VA"]["regular_price"], "100000")
        self.assertEqual(variaciones["TEST-W-VB"]["regular_price"], "90000")
        self.assertEqual(variaciones["TEST-W-VA"]["stock_status"], "instock")
        self.assertEqual(variaciones["TEST-W-VB"]["stock_status"], "outofstock")
        self.assertTrue(va.suplein_woo_variation_id and vb.suplein_woo_variation_id)

    # --- precios --------------------------------------------------------------------
    def test_actualiza_precio_regular_y_por_variante(self):
        tmpl = self.producto("TEST-W-PR", price=50000)
        self.sync(tmpl)
        tmpl.list_price = 55000     # el write encola solo
        self.Outbox._procesar_pendientes()
        self.assertEqual(self.woo.products[tmpl.suplein_woo_product_id]["regular_price"], "55000")
        vt, va, vb = self.variable("TEST-W-PV1", "TEST-W-PV2")
        self.sync(vt)
        vb.suplein_variant_price = 123000   # encola solo
        self.Outbox._procesar_pendientes()
        precios = {v["sku"]: v["regular_price"] for v in self.woo.variations.values()}
        self.assertEqual(precios["TEST-W-PV2"], "123000")
        self.assertEqual(precios["TEST-W-PV1"], "100000")

    # --- promociones ----------------------------------------------------------------
    def test_promo_activa_con_fecha_y_limpieza_al_vencer(self):
        fin = fields.Datetime.now() + timedelta(days=2)
        tmpl = self.producto("TEST-W-PROMO", price=50000, suplein_promo_price=40000, suplein_promo_end_date=fin)
        self.sync(tmpl)
        woo = self.woo.products[tmpl.suplein_woo_product_id]
        self.assertEqual(woo["sale_price"], "40000")
        self.assertEqual(woo["date_on_sale_to_gmt"], fin.strftime("%Y-%m-%dT%H:%M:%S"))
        # La promoción vence: el cron lo detecta y limpia la oferta.
        tmpl.product_variant_id.with_context(suplein_woo_skip=True).write(
            {"suplein_promo_end_date": fields.Datetime.now() - timedelta(minutes=1)})
        self.Outbox._detectar_cambios()
        self.Outbox._procesar_pendientes()
        woo = self.woo.products[tmpl.suplein_woo_product_id]
        self.assertEqual((woo["sale_price"], woo["date_on_sale_to_gmt"]), ("", ""))

    def test_promo_programada_se_activa_por_cron_en_woo(self):
        ahora = fields.Datetime.now().replace(microsecond=0)
        inicio = ahora + timedelta(hours=2)
        fin = ahora + timedelta(days=2)
        tmpl = self.producto("TEST-W-PROG", price=50000, suplein_promo_price=39000,
                             suplein_promo_start_date=inicio, suplein_promo_end_date=fin)
        self.sync(tmpl)
        woo = self.woo.products[tmpl.suplein_woo_product_id]
        self.assertEqual((woo["sale_price"], woo["date_on_sale_to_gmt"]), ("", ""))
        # Llega la fecha de inicio: el cron lo detecta y publica la oferta.
        with patch.object(fields.Datetime, "now", return_value=inicio + timedelta(minutes=1)):
            self.Outbox._detectar_cambios()
            self.Outbox._procesar_pendientes()
        woo = self.woo.products[tmpl.suplein_woo_product_id]
        self.assertEqual((woo["sale_price"], woo["date_on_sale_to_gmt"]),
                         ("39000", fin.strftime("%Y-%m-%dT%H:%M:%S")))

    def test_promo_indefinida_y_sin_promo(self):
        tmpl = self.producto("TEST-W-PI", price=50000, suplein_promo_price=30000)
        self.sync(tmpl)
        woo = self.woo.products[tmpl.suplein_woo_product_id]
        self.assertEqual((woo["sale_price"], woo["date_on_sale_to_gmt"]), ("30000", ""))
        tmpl.suplein_promo_price = 0
        self.Outbox._procesar_pendientes()
        self.assertEqual(woo["sale_price"], "")

    # --- inventario -----------------------------------------------------------------
    def test_stock_instock_outofstock_y_deteccion_por_cron(self):
        tmpl = self.producto("TEST-W-STK", qty=4)
        self.sync(tmpl)
        woo = self.woo.products[tmpl.suplein_woo_product_id]
        self.assertEqual((woo["stock_quantity"], woo["stock_status"], woo["manage_stock"]), (4, "instock", True))
        self.stock(tmpl.product_variant_id, 0)
        self.Outbox._detectar_cambios()
        self.Outbox._procesar_pendientes()
        self.assertEqual((woo["stock_quantity"], woo["stock_status"]), (0, "outofstock"))

    def test_stock_sin_cambios_no_encola(self):
        tmpl = self.producto("TEST-W-NOCH", qty=2)
        self.sync(tmpl)
        self.assertFalse(self.Outbox._detectar_cambios().filtered(lambda t: t == tmpl))

    # --- archivado ------------------------------------------------------------------
    def test_archivado_pasa_a_draft_sin_borrar(self):
        tmpl = self.producto("TEST-W-ARC")
        self.sync(tmpl)
        woo_id = tmpl.suplein_woo_product_id
        self.woo.products[woo_id]["status"] = "publish"
        tmpl.active = False
        self.Outbox._procesar_pendientes()
        self.assertEqual(self.woo.products[woo_id]["status"], "draft")
        self.assertFalse([c for c in self.woo.calls if c[0] == "DELETE"])

    def test_archivado_sin_enlace_no_hace_nada(self):
        tmpl = self.producto("TEST-W-ARC2")
        tmpl.active = False     # el alta ya había encolado un trabajo
        self.Outbox._procesar_pendientes()
        self.assertEqual(self.Outbox.search([("product_tmpl_id", "=", tmpl.id)]).state, "skipped")
        self.assertFalse(self.woo.calls)

    # --- exclusiones ----------------------------------------------------------------
    def test_ignora_servicios_sin_sku_y_excluidos(self):
        servicio = self.producto("TEST-W-SRV", type="service", is_storable=False)
        sin_sku = self.env["product.template"].create({"name": "Sin SKU woo", "type": "consu", "list_price": 10})
        excluido = self.producto("TEST-W-EXC", suplein_woo_sync_exclude=True)
        self.assertFalse(self.Outbox.search([("product_tmpl_id", "in", (servicio | sin_sku | excluido).ids)]))
        self.Outbox._procesar_pendientes()
        self.assertFalse([c for c in self.woo.calls if c[3] and c[3].get("sku") in ("TEST-W-SRV", "TEST-W-EXC")])
        # Excluido después de encolado: el trabajo se omite al procesar.
        tmpl = self.producto("TEST-W-EXC2")
        job = self.Outbox.search([("product_tmpl_id", "=", tmpl.id)])
        tmpl.with_context(suplein_woo_skip=True).suplein_woo_sync_exclude = True
        self.Outbox._procesar_pendientes()
        self.assertEqual(job.state, "skipped")
        self.assertFalse(self.woo.writes())

    # --- dry_run --------------------------------------------------------------------
    def test_dry_run_no_escribe_y_registra_payload(self):
        self.set_dry_run(True)
        tmpl = self.producto("TEST-W-DRY", price=70000, qty=2)
        job = self.Outbox.search([("product_tmpl_id", "=", tmpl.id)])
        self.Outbox._procesar_pendientes()
        self.assertFalse(self.woo.writes())
        self.assertEqual((job.state, job.dry_run), ("skipped", True))
        self.assertEqual(self.payload(job)[0]["body"]["regular_price"], "70000")
        self.assertEqual(self.payload(job)[0]["method"], "POST")

    def test_dry_run_por_defecto_es_simulacion(self):
        self.env["ir.config_parameter"].set_param("suplein_woo.dry_run", "")
        self.assertTrue(self.Outbox._dry_run_activo())
        self.env["ir.config_parameter"].set_param("suplein_woo.dry_run", "1")
        self.assertTrue(self.Outbox._dry_run_activo())

    # --- configuración y errores ----------------------------------------------------
    def test_sin_credenciales_deja_aviso_y_reintenta(self):
        tmpl = self.producto("TEST-W-NOCFG")
        job = self.Outbox.search([("product_tmpl_id", "=", tmpl.id)])
        with patch.dict(os.environ, {"SUPLEIN_WOO_CONSUMER_SECRET": ""}):
            res = self.Outbox._procesar_pendientes()
        self.assertTrue(res["omitido"])
        self.assertEqual(job.state, "pending")
        self.assertIn("SUPLEIN_WOO_CONSUMER_SECRET", job.last_error)
        self.assertGreater(job.next_retry_at, fields.Datetime.now())
        self.assertFalse(self.woo.calls)

    def test_url_no_https_se_rechaza(self):
        tmpl = self.producto("TEST-W-HTTP")
        job = self.Outbox.search([("product_tmpl_id", "=", tmpl.id)])
        with patch.dict(os.environ, dict(ENV, SUPLEIN_WOO_URL="http://woo.invalid")):
            self.assertTrue(self.Outbox._procesar_pendientes()["omitido"])
        self.assertIn("https", job.last_error)

    def test_error_http_backoff_exponencial_y_saneado(self):
        tmpl = self.producto("TEST-W-ERR")
        job = self.Outbox.search([("product_tmpl_id", "=", tmpl.id)])
        self.woo.fail_with = 500
        self.Outbox._procesar_pendientes()
        self.assertEqual((job.state, job.attempts), ("error", 1))
        self.assertNotIn("https", job.last_error)
        self.assertNotIn("ck_test_key", job.last_error)
        espera1 = job.next_retry_at - fields.Datetime.now()
        job.next_retry_at = fields.Datetime.now() - timedelta(seconds=1)
        self.Outbox._procesar_pendientes()
        self.assertEqual(job.attempts, 2)
        self.assertGreater(job.next_retry_at - fields.Datetime.now(), espera1)
        self.woo.fail_with = None
        job.next_retry_at = fields.Datetime.now() - timedelta(seconds=1)
        self.Outbox._procesar_pendientes()
        self.assertEqual(job.state, "sent")

    def test_encolar_fusiona_trabajos_abiertos(self):
        tmpl = self.producto("TEST-W-MERGE")
        tmpl.list_price = 51000
        tmpl.list_price = 52000
        self.assertEqual(len(self.Outbox.search([("product_tmpl_id", "=", tmpl.id)])), 1)

    def test_probar_conexion_y_catalogo(self):
        self.woo.products[1] = {"id": 1, "sku": "X"}
        res = self.Outbox.action_probar_conexion()
        self.assertEqual(res["params"]["type"], "success")
        self.assertEqual(self.woo.calls[-1][2], {"per_page": 1})
        self.producto("TEST-W-CAT")
        res = self.Outbox.action_encolar_catalogo()
        self.assertEqual(res["params"]["type"], "success")


@tagged("post_install", "-at_install")
class TestWooCabeceras(WooCommon):

    def test_cabeceras_en_get_post_y_put(self):
        from odoo.addons.suplein_woo_bridge.woo_client import USER_AGENT, WooClient, get_config
        client = WooClient(get_config())
        client.request("GET", "products", params={"per_page": 1})
        client.request("POST", "products", payload={"name": "x"})
        pid = list(self.woo.products)[-1]
        client.request("PUT", "products/%s" % pid, payload={"name": "y"})
        self.assertEqual(len(self.woo.headers_seen), 3)
        for h in self.woo.headers_seen:
            self.assertEqual(h["Accept"], "application/json")
            self.assertEqual(h["User-Agent"], USER_AGENT)
        self.assertNotIn("Content-Type", self.woo.headers_seen[0])
        self.assertEqual(self.woo.headers_seen[1]["Content-Type"], "application/json")
        self.assertEqual(self.woo.headers_seen[2]["Content-Type"], "application/json")

    def test_error_registra_respuesta_sin_credenciales(self):
        self.woo.fail_with = 406
        with self.assertLogs("odoo.addons.suplein_woo_bridge.woo_client", "WARNING") as cm:
            res = self.Outbox.action_probar_conexion()
        self.assertEqual(res["params"]["type"], "danger")
        self.assertIn("HTTP 406", res["params"]["message"])
        self.assertTrue(any("respuesta de prueba" in m for m in cm.output))
        self.assertFalse(any("ck_test_key" in m or "cs_test_secret" in m or "https://" in m for m in cm.output))


@tagged("post_install", "-at_install")
class TestWooSimplesPorVariante(WooCommon):

    def test_variantes_existentes_como_simples_se_enlazan_y_actualizan(self):
        tmpl, va, vb = self.variable("TEST-W-SA", "TEST-W-SB", price=100000)
        vb.suplein_variant_price = 90000
        va.suplein_promo_price = 70000
        vb.suplein_promo_price = 60000
        self.stock(va, 6)
        self.woo.products[11] = {"id": 11, "sku": "TEST-W-SA", "type": "simple", "status": "publish"}
        self.woo.products[12] = {"id": 12, "sku": "TEST-W-SB", "type": "simple", "status": "publish"}
        job = self.sync(tmpl)
        self.assertEqual(job.state, "sent", job.last_error)
        self.assertEqual((va.suplein_woo_simple_product_id, vb.suplein_woo_simple_product_id), (11, 12))
        self.assertFalse(tmpl.suplein_woo_product_id)
        self.assertEqual(len(self.woo.products), 2)           # sin duplicar
        self.assertFalse(self.woo.variations)
        self.assertFalse([c for c in self.woo.writes() if c[0] == "POST"])
        a, b = self.woo.products[11], self.woo.products[12]
        self.assertEqual((a["regular_price"], a["sale_price"], a["stock_quantity"], a["stock_status"]),
                         ("100000", "70000", 6, "instock"))
        self.assertEqual((b["regular_price"], b["sale_price"], b["stock_status"]), ("90000", "60000", "outofstock"))
        self.assertEqual(a["status"], "publish")              # no se despublica al actualizar
        # Cambio posterior: sigue actualizando por el ID guardado, sin nuevas búsquedas.
        self.woo.calls.clear()
        va.suplein_variant_price = 105000
        self.Outbox._procesar_pendientes()
        self.assertEqual(self.woo.products[11]["regular_price"], "105000")
        self.assertFalse([c for c in self.woo.calls if c[0] == "GET"])

    def test_hermana_inexistente_se_crea_como_simple_draft(self):
        tmpl, va, vb = self.variable("TEST-W-SC", "TEST-W-SD")
        self.woo.products[21] = {"id": 21, "sku": "TEST-W-SC", "type": "simple"}
        self.sync(tmpl)
        nuevo = self.woo.products[vb.suplein_woo_simple_product_id]
        self.assertEqual((nuevo["sku"], nuevo["type"], nuevo["status"]), ("TEST-W-SD", "simple", "draft"))
        self.assertEqual(len([p for p in self.woo.products.values() if p["sku"] == "TEST-W-SD"]), 1)
        self.sync(tmpl)                                        # reproceso: no duplica
        self.assertEqual(len(self.woo.products), 2)

    def test_archivado_de_plantilla_y_de_variante_pasa_a_draft(self):
        tmpl, va, vb = self.variable("TEST-W-SE", "TEST-W-SF")
        self.woo.products[31] = {"id": 31, "sku": "TEST-W-SE", "type": "simple", "status": "publish"}
        self.woo.products[32] = {"id": 32, "sku": "TEST-W-SF", "type": "simple", "status": "publish"}
        self.sync(tmpl)
        vb.active = False
        self.Outbox._procesar_pendientes()
        self.assertEqual((self.woo.products[32]["status"], self.woo.products[31]["status"]), ("draft", "publish"))
        tmpl.active = False
        self.Outbox._procesar_pendientes()
        self.assertEqual(self.woo.products[31]["status"], "draft")
        self.assertFalse([c for c in self.woo.calls if c[0] == "DELETE"])
