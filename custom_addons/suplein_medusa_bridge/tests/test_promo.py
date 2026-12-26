# -*- coding: utf-8 -*-
"""Ofertas independientes y programables por variante: validaciones, publicación, cron de inicio/fin y API."""
import json
import os
import time
from datetime import timedelta
from unittest.mock import patch

from odoo import Command, fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import HttpCase, tagged

from odoo.addons.suplein_medusa_bridge import bridge_security as bs
from odoo.addons.suplein_medusa_bridge.models.suplein_medusa_catalog_snapshot import EVENT_TYPE_CATALOGO

from .test_catalog import CatalogoCommon


@tagged("post_install", "-at_install")
class TestPromo(CatalogoCommon):

    def _payload(self, sku):
        return json.loads(self._eventos(sku)[-1].payload_json)

    def _con_stock(self, sku, precio=50000, **vals):
        p = self._producto(sku, precio=precio, **vals)
        self._stock(p, self.bq, 5)
        return p

    def _con_variantes(self, sku_a, sku_b, precio=100000):
        attr = self.env["product.attribute"].create({
            "name": "Sabor promo %s" % sku_a, "create_variant": "always",
            "value_ids": [Command.create({"name": "Vainilla"}), Command.create({"name": "Chocolate"})]})
        tmpl = self.env["product.template"].create({
            "name": "Producto promo variantes %s" % sku_a, "type": "consu", "is_storable": True,
            "list_price": precio,
            "attribute_line_ids": [Command.create({
                "attribute_id": attr.id, "value_ids": [Command.set(attr.value_ids.ids)]})]})
        va, vb = tmpl.product_variant_ids.sorted("id")
        va.default_code, vb.default_code = sku_a, sku_b
        for v in (va, vb):
            self._stock(v, self.bq, 5)
        return tmpl, va, vb

    # --- validaciones ---------------------------------------------------------------
    def test_validaciones_precio_y_fechas_promo(self):
        p = self._producto("TEST-PR-VAL", precio=50000)
        tmpl = p.product_tmpl_id
        for malo in (50000, 60000, -1):
            with self.subTest(precio=malo), self.assertRaises(ValidationError):
                p.suplein_promo_price = malo
        ahora = fields.Datetime.now().replace(microsecond=0)
        # Fechas sin precio rechazadas.
        with self.assertRaises(ValidationError):
            p.suplein_promo_start_date = ahora + timedelta(hours=1)
        with self.assertRaises(ValidationError):
            p.suplein_promo_end_date = ahora + timedelta(days=1)
        # Inicio >= Fin rechazado.
        with self.assertRaises(ValidationError):
            p.write({"suplein_promo_price": 40000,
                     "suplein_promo_start_date": ahora + timedelta(days=2),
                     "suplein_promo_end_date": ahora + timedelta(days=2)})
        with self.assertRaises(ValidationError):
            p.write({"suplein_promo_price": 40000,
                     "suplein_promo_start_date": ahora + timedelta(days=3),
                     "suplein_promo_end_date": ahora + timedelta(days=1)})
        p.suplein_promo_price = 40000          # válido, sin fecha = indefinida
        self.assertTrue(p.suplein_promo_activa)
        self.assertEqual(p.suplein_promo_state, "active")
        with self.assertRaises(ValidationError):  # bajar el precio regular por debajo de la promo
            tmpl.list_price = 40000
        p.suplein_promo_price = 0              # 0 = sin promoción
        self.assertFalse(p.suplein_promo_activa)
        self.assertEqual(p.suplein_promo_state, "none")

    # --- producto simple (1 variante) delega desde plantilla ------------------------
    def test_producto_simple_editar_desde_plantilla_encola(self):
        p = self._con_stock("TEST-PR-PUB")
        self._sync(p)
        base = self._payload("TEST-PR-PUB")
        self.assertEqual((base["price_cop"], base["promo_price_cop"], base["promo_ends_at"]),
                         (50000, None, None))
        ahora = fields.Datetime.now().replace(microsecond=0)
        inicio = ahora - timedelta(minutes=5)
        fin = ahora + timedelta(days=3)
        # Editar los 3 campos desde product.template actualiza la variante y encola de inmediato.
        p.product_tmpl_id.write({
            "suplein_promo_price": 39900,
            "suplein_promo_start_date": inicio,
            "suplein_promo_end_date": fin,
        })
        self.assertEqual((p.suplein_promo_price, p.suplein_promo_start_date, p.suplein_promo_end_date),
                         (39900, inicio, fin))
        self.assertEqual(len(self._eventos("TEST-PR-PUB")), 2)
        data = self._payload("TEST-PR-PUB")
        self.assertEqual(data["price_cop"], 50000)            # el regular no cambia
        self.assertEqual(data["price"], 50000)
        self.assertEqual(data["promo_price_cop"], 39900)
        self.assertEqual(data["promo_ends_at"], fin.strftime("%Y-%m-%dT%H:%M:%SZ"))
        foto = self._foto("TEST-PR-PUB")
        self.assertEqual((foto.promo_publicada, foto.revision), (39900, 2))
        # Sin cambios: no vuelve a encolar.
        self.assertEqual(self._sync(p)["encolados"], 0)

    def test_promo_indefinida_sin_fecha(self):
        p = self._con_stock("TEST-PR-INDEF")
        p.suplein_promo_price = 30000
        data = self._payload("TEST-PR-INDEF")
        self.assertEqual((data["promo_price_cop"], data["promo_ends_at"]), (30000, None))

    # --- ofertas independientes en producto con 2+ variantes ------------------------
    def test_variantes_ofertas_independientes_y_simultaneas(self):
        _tmpl, va, vb = self._con_variantes("TEST-PV-A", "TEST-PV-B", precio=100000)
        vb.suplein_variant_price = 120000
        self._sync(va, vb)
        antes_b = len(self._eventos("TEST-PV-B"))

        # Oferta solo en variante A: B queda con promo_price_cop: null y sin evento nuevo.
        fin_a = (fields.Datetime.now() + timedelta(days=2)).replace(microsecond=0)
        va.write({"suplein_promo_price": 85000, "suplein_promo_end_date": fin_a})
        data_a = self._payload("TEST-PV-A")
        data_b = self._payload("TEST-PV-B")
        self.assertEqual((data_a["price_cop"], data_a["promo_price_cop"], data_a["promo_ends_at"]),
                         (100000, 85000, fin_a.strftime("%Y-%m-%dT%H:%M:%SZ")))
        self.assertEqual((data_b["price_cop"], data_b["promo_price_cop"], data_b["promo_ends_at"]),
                         (120000, None, None))
        self.assertEqual(len(self._eventos("TEST-PV-B")), antes_b)

        # Oferta distinta en variante B simultáneamente.
        fin_b = (fields.Datetime.now() + timedelta(days=5)).replace(microsecond=0)
        vb.write({"suplein_promo_price": 105000, "suplein_promo_end_date": fin_b})
        data_b2 = self._payload("TEST-PV-B")
        self.assertEqual((data_b2["price_cop"], data_b2["promo_price_cop"], data_b2["promo_ends_at"]),
                         (120000, 105000, fin_b.strftime("%Y-%m-%dT%H:%M:%SZ")))
        # Variante A conserva intacta su oferta y fecha.
        self.assertEqual(self._payload("TEST-PV-A")["promo_price_cop"], 85000)

    # --- programación (inicio futuro) y vencimiento por cron ------------------------
    def test_promo_programada_inicia_y_vence_por_cron_sin_duplicar(self):
        p = self._con_stock("TEST-PR-PROG", precio=60000)
        self._sync(p)
        ahora = fields.Datetime.now().replace(microsecond=0)
        inicio = ahora + timedelta(hours=2)
        fin = ahora + timedelta(hours=6)

        # Antes del inicio: estado programada, se publica promo_price_cop: null.
        p.write({
            "suplein_promo_price": 45000,
            "suplein_promo_start_date": inicio,
            "suplein_promo_end_date": fin,
        })
        self.assertEqual(p.suplein_promo_state, "scheduled")
        self.assertIsNone(self._payload("TEST-PR-PROG")["promo_price_cop"])
        self.assertIsNone(self._payload("TEST-PR-PROG")["promo_ends_at"])
        self.assertEqual(self._foto("TEST-PR-PROG").promo_publicada, 0)

        Snap = self.env["suplein.medusa.catalog.snapshot"]
        n_antes = len(self._eventos("TEST-PR-PROG"))

        # Todavía antes del inicio: el cron no encola nada.
        with patch.object(fields.Datetime, "now", return_value=inicio - timedelta(minutes=5)):
            Snap._cron_sincronizar_catalogo()
        self.assertEqual(len(self._eventos("TEST-PR-PROG")), n_antes)

        # Llega la fecha de inicio: el cron detecta la transición y encola la oferta activa.
        with patch.object(fields.Datetime, "now", return_value=inicio + timedelta(minutes=1)):
            self.assertTrue(p._suplein_promo_vigente())
            Snap._cron_sincronizar_catalogo()
        self.assertEqual(len(self._eventos("TEST-PR-PROG")), n_antes + 1)
        activo = self._payload("TEST-PR-PROG")
        self.assertEqual((activo["price_cop"], activo["promo_price_cop"], activo["promo_ends_at"]),
                         (60000, 45000, fin.strftime("%Y-%m-%dT%H:%M:%SZ")))
        self.assertEqual(self._foto("TEST-PR-PROG").promo_publicada, 45000)

        # Siguiente corrida del cron mientras sigue activa: 0 duplicados.
        with patch.object(fields.Datetime, "now", return_value=inicio + timedelta(minutes=11)):
            Snap._cron_sincronizar_catalogo()
        self.assertEqual(len(self._eventos("TEST-PR-PROG")), n_antes + 1)

        # Llega la fecha de fin: el cron retira la oferta y publica null.
        with patch.object(fields.Datetime, "now", return_value=fin + timedelta(minutes=1)):
            self.assertFalse(p._suplein_promo_vigente())
            self.assertEqual(p._suplein_promo_estado(), "expired")
            Snap._cron_sincronizar_catalogo()
        self.assertEqual(len(self._eventos("TEST-PR-PROG")), n_antes + 2)
        vencido = self._payload("TEST-PR-PROG")
        self.assertEqual((vencido["price_cop"], vencido["promo_price_cop"], vencido["promo_ends_at"]),
                         (60000, None, None))
        self.assertEqual(self._foto("TEST-PR-PROG").promo_publicada, 0)

        # Siguiente corrida tras vencer: 0 duplicados.
        with patch.object(fields.Datetime, "now", return_value=fin + timedelta(minutes=11)):
            Snap._cron_sincronizar_catalogo()
        self.assertEqual(len(self._eventos("TEST-PR-PROG")), n_antes + 2)

    def test_promo_ya_vencida_no_se_publica(self):
        p = self._con_stock("TEST-PR-PASADA")
        pasado = fields.Datetime.now() - timedelta(days=1)
        p.write({"suplein_promo_price": 30000, "suplein_promo_end_date": pasado})
        self._sync(p)
        self.assertIsNone(self._payload("TEST-PR-PASADA")["promo_price_cop"])

    # --- compatibilidad ---------------------------------------------------------------
    def test_sin_promo_dedupe_key_y_retiro_compatibles(self):
        p = self._con_stock("TEST-PR-COMPAT")
        self._sync(p)
        self.assertEqual(self._eventos("TEST-PR-COMPAT").dedupe_key,
                         "catalog:TEST-PR-COMPAT:r1:s5:p50000:pub")
        p.suplein_promo_price = 40000
        self.assertTrue(self._eventos("TEST-PR-COMPAT")[-1].dedupe_key.endswith(":p50000:q40000:pub"))
        p.sale_ok = False
        self._sync(p)
        retiro = self._payload("TEST-PR-COMPAT")
        self.assertEqual((retiro["publish"], retiro["available"], retiro["promo_price_cop"]),
                         (False, 0, None))


PROMO_SECRET = "promo-secret-" + "k" * 40
PROMO_URL = "/suplein/medusa/v1/catalog/promo"


@tagged("post_install", "-at_install")
class TestPromoDesdeMedusa(HttpCase):
    """`POST /suplein/medusa/v1/catalog/promo`: Medusa Admin fija o quita la oferta en la variante exacta."""

    def setUp(self):
        super().setUp()
        env_patch = patch.dict(os.environ, {bs.ENV_WEBHOOK_SECRET: PROMO_SECRET})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        company = self.env.company
        wh = self.env["stock.warehouse"].search([("code", "=", "BQ"), ("company_id", "=", company.id)],
                                                limit=1)
        self.bq = (wh or self.env["stock.warehouse"].create({"name": "Bodega test BQ", "code": "BQ"})).lot_stock_id
        self.Snap = self.env["suplein.medusa.catalog.snapshot"]._entorno_puente()
        self.Outbox = self.env["suplein.medusa.outbox"]

    # --- utilidades -----------------------------------------------------------------
    def _producto(self, sku, precio=100000, stock=5, publicar=True, **vals):
        p = self.env["product.product"].create(dict({
            "name": "Producto promo %s" % sku, "default_code": sku, "type": "consu",
            "is_storable": True, "list_price": precio}, **vals))
        if stock:
            self.env["stock.quant"]._update_available_quantity(p, self.bq, stock)
        if publicar:
            self.Snap._sincronizar_catalogo(product_ids=[p.id])
            self._enviado(sku)
        return p

    def _eventos(self, sku):
        return self.Outbox.search([("event_type", "=", EVENT_TYPE_CATALOGO),
                                   ("dedupe_key", "=like", "catalog:%s:r%%" % sku)], order="id asc")

    def _enviado(self, *skus):
        for sku in skus:
            self._eventos(sku).write({"state": "enviado"})

    def _foto(self, sku):
        return self.env["suplein.medusa.catalog.snapshot"].search([("sku", "=", sku)])

    def _post(self, payload, secret=PROMO_SECRET, ts=None, raw=None):
        body = raw if raw is not None else json.dumps(payload).encode("utf-8")
        ts = int(time.time()) if ts is None else ts
        headers = {"Content-Type": "application/json", bs.HEADER_TIMESTAMP: str(ts),
                   bs.HEADER_SIGNATURE: bs.compute_signature(secret, ts, body)}
        res = self.url_open(PROMO_URL, data=body, headers=headers)
        self.env.invalidate_all()
        return res

    def _fin(self, **delta):
        return (fields.Datetime.now() + timedelta(**delta)).replace(microsecond=0)

    @staticmethod
    def _iso(dt):
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    # --- autenticación -------------------------------------------------------------
    def test_firma_invalida_401(self):
        p = self._producto("TEST-PM-AUTH")
        payload = {"sku": "TEST-PM-AUTH", "promo_price_cop": 80000, "promo_ends_at": None}
        self.assertEqual(self._post(payload, secret="otro-secreto-" + "q" * 40).status_code, 401)
        stale = int(time.time()) - (bs.MAX_SKEW_SECONDS + 60)
        self.assertEqual(self._post(payload, ts=stale).status_code, 401)
        self.assertEqual(p.suplein_promo_price, 0)
        self.assertEqual(len(self._eventos("TEST-PM-AUTH")), 1)

    def test_solo_post(self):
        self.assertIn(self.url_open(PROMO_URL).status_code, (404, 405))

    # --- activar (con y sin promo_starts_at) ----------------------------------------
    def test_activar_promo_con_fecha_sin_bucle(self):
        p = self._producto("TEST-PM-ON")
        antes = len(self._eventos("TEST-PM-ON"))
        fin = self._fin(days=3)
        res = self._post({"sku": "TEST-PM-ON", "promo_price_cop": 98000, "promo_ends_at": self._iso(fin)})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json(), {
            "ok": True, "sku": "TEST-PM-ON", "price_cop": 100000,
            "promo_price_cop": 98000, "promo_starts_at": None, "promo_ends_at": self._iso(fin),
        })
        self.assertEqual((p.suplein_promo_price, p.suplein_promo_start_date, p.suplein_promo_end_date),
                         (98000, False, fin))
        self.assertEqual(p.lst_price, 100000)
        self.assertEqual(len(self._eventos("TEST-PM-ON")), antes)
        foto = self._foto("TEST-PM-ON")
        self.assertEqual((foto.promo_publicada, foto.promo_fin_publicada), (98000, fin))
        self.assertEqual(self.Snap._sincronizar_catalogo(product_ids=[p.id])["encolados"], 0)

    def test_promo_programada_via_api_con_promo_starts_at(self):
        p = self._producto("TEST-PM-PROG")
        inicio = self._fin(hours=2)
        fin = self._fin(days=2)
        res = self._post({
            "sku": "TEST-PM-PROG", "promo_price_cop": 79000,
            "promo_starts_at": self._iso(inicio), "promo_ends_at": self._iso(fin),
        })
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["promo_starts_at"], self._iso(inicio))
        self.assertEqual((p.suplein_promo_price, p.suplein_promo_start_date, p.suplein_promo_end_date),
                         (79000, inicio, fin))
        # Aún programada: la foto mantiene 0 y al llegar `inicio` el cron la publica.
        self.assertEqual(self._foto("TEST-PM-PROG").promo_publicada, 0)
        n = len(self._eventos("TEST-PM-PROG"))
        Snap = self.env["suplein.medusa.catalog.snapshot"]
        with patch.object(fields.Datetime, "now", return_value=inicio + timedelta(minutes=1)):
            Snap._cron_sincronizar_catalogo()
        eventos = self._eventos("TEST-PM-PROG")
        self.assertEqual(len(eventos), n + 1)
        self.assertEqual(json.loads(eventos[-1].payload_json)["promo_price_cop"], 79000)

    def test_acepta_fecha_con_offset(self):
        self._producto("TEST-PM-TZ")
        fin = self._fin(days=2)
        res = self._post({"sku": "TEST-PM-TZ", "promo_price_cop": 90000,
                          "promo_ends_at": (fin - timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%S-05:00")})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["promo_ends_at"], self._iso(fin))

    def test_promo_indefinida(self):
        p = self._producto("TEST-PM-INDEF")
        res = self._post({"sku": "TEST-PM-INDEF", "promo_price_cop": 70000, "promo_ends_at": None})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual((res.json()["promo_price_cop"], res.json()["promo_ends_at"]), (70000, None))
        self.assertEqual((p.suplein_promo_price, p.suplein_promo_end_date), (70000, False))
        self.assertEqual(self._foto("TEST-PM-INDEF").promo_publicada, 70000)
        self.assertEqual(len(self._eventos("TEST-PM-INDEF")), 1)

    def test_variante_via_api_no_afecta_hermanas(self):
        attr = self.env["product.attribute"].create({"name": "Sabor promo test", "create_variant": "always"})
        v1, v2 = self.env["product.attribute.value"].create([
            {"name": "Vainilla", "attribute_id": attr.id}, {"name": "Chocolate", "attribute_id": attr.id}])
        tmpl = self.env["product.template"].create({
            "name": "Producto con variantes", "type": "consu", "is_storable": True, "list_price": 100000,
            "attribute_line_ids": [(0, 0, {"attribute_id": attr.id, "value_ids": [(6, 0, [v1.id, v2.id])]})]})
        va, vb = tmpl.product_variant_ids.sorted("id")
        vb.suplein_variant_price = 105000
        va.default_code, vb.default_code = "TEST-PM-VA", "TEST-PM-VB"
        for v in (va, vb):
            self.env["stock.quant"]._update_available_quantity(v, self.bq, 3)
        self.Snap._sincronizar_catalogo(product_ids=[va.id, vb.id])
        self._enviado("TEST-PM-VA", "TEST-PM-VB")
        res = self._post({"sku": "TEST-PM-VB", "promo_price_cop": 95000, "promo_ends_at": None})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["price_cop"], 105000)
        # Solo cambió la variante B; la hermana A permanece intacta y sin eventos nuevos.
        self.assertEqual(vb.suplein_promo_price, 95000)
        self.assertEqual(va.suplein_promo_price, 0)
        self.assertEqual(self._foto("TEST-PM-VB").promo_publicada, 95000)
        self.assertEqual(self._foto("TEST-PM-VA").promo_publicada, 0)
        self.assertEqual(len(self._eventos("TEST-PM-VB")), 1)
        self.assertEqual(len(self._eventos("TEST-PM-VA")), 1)
        # Promo igual al regular de la variante B (105000) rechazada.
        malo = self._post({"sku": "TEST-PM-VB", "promo_price_cop": 105000, "promo_ends_at": None})
        self.assertEqual(malo.status_code, 400)

    def test_con_eventos_pendientes_se_reenvia_estado_actual(self):
        p = self._producto("TEST-PM-PEND")
        self.env["stock.quant"]._update_available_quantity(p, self.bq, 2)
        self.Snap._sincronizar_catalogo(product_ids=[p.id])  # stock 7 pendiente
        pendientes = self._eventos("TEST-PM-PEND").filtered(lambda e: e.state == "pendiente")
        self.assertTrue(pendientes)
        res = self._post({"sku": "TEST-PM-PEND", "promo_price_cop": 60000, "promo_ends_at": None})
        self.assertEqual(res.status_code, 200, res.text)
        ultimo = json.loads(self._eventos("TEST-PM-PEND")[-1].payload_json)
        self.assertEqual((ultimo["promo_price_cop"], ultimo["available"]), (60000, 7))
        self.assertEqual(self._eventos("TEST-PM-PEND").filtered(lambda e: e.state == "pendiente"),
                         self._eventos("TEST-PM-PEND")[-1])

    # --- quitar ---------------------------------------------------------------------
    def test_quitar_promo_con_null_y_cero(self):
        p = self._producto("TEST-PM-OFF")
        for valor in (None, 0):
            with self.subTest(valor=valor):
                p.write({"suplein_promo_price": 80000,
                         "suplein_promo_start_date": self._fin(hours=-1),
                         "suplein_promo_end_date": self._fin(days=1)})
                self.Snap._sincronizar_catalogo(product_ids=[p.id])
                self._enviado("TEST-PM-OFF")
                n = len(self._eventos("TEST-PM-OFF"))
                res = self._post({"sku": "TEST-PM-OFF", "promo_price_cop": valor, "promo_ends_at": None})
                self.assertEqual(res.status_code, 200, res.text)
                self.assertEqual((res.json()["promo_price_cop"], res.json()["promo_starts_at"],
                                  res.json()["promo_ends_at"]), (None, None, None))
                self.assertEqual((p.suplein_promo_price, p.suplein_promo_start_date, p.suplein_promo_end_date),
                                 (0, False, False))
                foto = self._foto("TEST-PM-OFF")
                self.assertEqual((foto.promo_publicada, foto.promo_fin_publicada), (0, False))
                self.assertEqual(len(self._eventos("TEST-PM-OFF")), n)

    # --- validaciones -----------------------------------------------------------------
    def test_validaciones_400(self):
        p = self._producto("TEST-PM-VAL")
        servicio = self.env["product.product"].create({
            "name": "Servicio promo", "default_code": "TEST-PM-SERV", "type": "service", "list_price": 30000})
        inicio = self._iso(self._fin(days=2))
        fin = self._iso(self._fin(days=1))
        casos = {
            "igual al regular": {"sku": "TEST-PM-VAL", "promo_price_cop": 100000, "promo_ends_at": None},
            "mayor al regular": {"sku": "TEST-PM-VAL", "promo_price_cop": 120000, "promo_ends_at": None},
            "negativo": {"sku": "TEST-PM-VAL", "promo_price_cop": -5, "promo_ends_at": None},
            "decimal": {"sku": "TEST-PM-VAL", "promo_price_cop": 9999.5, "promo_ends_at": None},
            "texto": {"sku": "TEST-PM-VAL", "promo_price_cop": "9000", "promo_ends_at": None},
            "booleano": {"sku": "TEST-PM-VAL", "promo_price_cop": True, "promo_ends_at": None},
            "fin sin precio": {"sku": "TEST-PM-VAL", "promo_price_cop": None, "promo_ends_at": fin},
            "inicio sin precio": {"sku": "TEST-PM-VAL", "promo_price_cop": None, "promo_starts_at": inicio},
            "fecha con precio 0": {"sku": "TEST-PM-VAL", "promo_price_cop": 0, "promo_ends_at": fin},
            "inicio >= fin": {"sku": "TEST-PM-VAL", "promo_price_cop": 50000,
                              "promo_starts_at": inicio, "promo_ends_at": fin},
            "fecha inválida": {"sku": "TEST-PM-VAL", "promo_price_cop": 50000, "promo_ends_at": "mañana"},
            "inicio inválido": {"sku": "TEST-PM-VAL", "promo_price_cop": 50000, "promo_starts_at": "ayer"},
            "sin promo_price_cop": {"sku": "TEST-PM-VAL"},
            "sku inválido": {"sku": "con espacios", "promo_price_cop": 5000},
            "servicio": {"sku": "TEST-PM-SERV", "promo_price_cop": 20000, "promo_ends_at": None},
        }
        for nombre, payload in casos.items():
            with self.subTest(caso=nombre):
                res = self._post(payload)
                self.assertEqual(res.status_code, 400, res.text)
                self.assertFalse(res.json()["ok"])
        self.assertEqual((p.suplein_promo_price, p.suplein_promo_start_date, p.suplein_promo_end_date),
                         (0, False, False))
        self.assertEqual(servicio.suplein_promo_price, 0)
        self.assertEqual(len(self._eventos("TEST-PM-VAL")), 1)
        self.assertIn("precio de venta", self._post(casos["igual al regular"]).json()["message"])

    def test_sku_inexistente_404(self):
        res = self._post({"sku": "TEST-PM-NO-EXISTE", "promo_price_cop": 5000, "promo_ends_at": None})
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.json(), {"ok": False, "error": "sku_not_found"})

    def test_usuario_tecnico_no_puede_escribir_productos(self):
        """La escritura de promo no amplía los permisos del usuario técnico."""
        p = self._producto("TEST-PM-ACL")
        bridge = self.env.ref("suplein_medusa_bridge.user_medusa_bridge")
        with self.assertRaises(AccessError):
            p.with_user(bridge).write({"suplein_promo_price": 1000})

    # --- vencimiento ----------------------------------------------------------------
    def test_cron_vence_promo_creada_desde_medusa(self):
        p = self._producto("TEST-PM-CRON")
        fin = self._fin(hours=2)
        res = self._post({"sku": "TEST-PM-CRON", "promo_price_cop": 85000, "promo_ends_at": self._iso(fin)})
        self.assertEqual(res.status_code, 200, res.text)
        n = len(self._eventos("TEST-PM-CRON"))
        Snap = self.env["suplein.medusa.catalog.snapshot"]
        Snap._cron_sincronizar_catalogo()
        self.assertEqual(len(self._eventos("TEST-PM-CRON")), n)
        with patch.object(fields.Datetime, "now", return_value=fin + timedelta(minutes=1)):
            Snap._cron_sincronizar_catalogo()
        eventos = self._eventos("TEST-PM-CRON")
        self.assertEqual(len(eventos), n + 1)
        data = json.loads(eventos[-1].payload_json)
        self.assertEqual((data["promo_price_cop"], data["promo_ends_at"], data["price_cop"]),
                         (None, None, 100000))
        self.assertEqual(self._foto("TEST-PM-CRON").promo_publicada, 0)
        with patch.object(fields.Datetime, "now", return_value=fin + timedelta(minutes=11)):
            Snap._cron_sincronizar_catalogo()
        self.assertEqual(len(self._eventos("TEST-PM-CRON")), n + 1)
        self.assertTrue(p.exists())
