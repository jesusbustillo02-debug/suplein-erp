# -*- coding: utf-8 -*-
"""Precio en promoción con fecha límite: validaciones, publicación y vencimiento automático."""
import json
import os
import time
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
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

    # --- validaciones ---------------------------------------------------------------
    def test_validaciones_precio_promo(self):
        p = self._producto("TEST-PR-VAL", precio=50000)
        tmpl = p.product_tmpl_id
        for malo in (50000, 60000, -1):
            with self.subTest(precio=malo), self.assertRaises(ValidationError):
                tmpl.suplein_promo_price = malo
        tmpl.suplein_promo_price = 40000          # válido, sin fecha = indefinida
        self.assertTrue(tmpl.suplein_promo_activa)
        with self.assertRaises(ValidationError):  # bajar el precio regular por debajo de la promo
            tmpl.list_price = 40000
        tmpl.suplein_promo_price = 0              # 0 = sin promoción
        self.assertFalse(tmpl.suplein_promo_activa)

    def test_fecha_sin_precio_rechazada(self):
        p = self._producto("TEST-PR-FECHA")
        with self.assertRaises(ValidationError):
            p.product_tmpl_id.suplein_promo_end_date = fields.Datetime.now() + timedelta(days=1)

    # --- publicación ----------------------------------------------------------------
    def test_publica_promo_vigente_con_fecha(self):
        p = self._con_stock("TEST-PR-PUB")
        self._sync(p)
        base = self._payload("TEST-PR-PUB")
        self.assertEqual((base["price_cop"], base["promo_price_cop"], base["promo_ends_at"]),
                         (50000, None, None))
        fin = (fields.Datetime.now() + timedelta(days=3)).replace(microsecond=0)
        # Editar los campos encola solo, sin esperar al cron.
        p.product_tmpl_id.write({"suplein_promo_price": 39900, "suplein_promo_end_date": fin})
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
        p.product_tmpl_id.suplein_promo_price = 30000
        data = self._payload("TEST-PR-INDEF")
        self.assertEqual((data["promo_price_cop"], data["promo_ends_at"]), (30000, None))

    # --- vencimiento automático -----------------------------------------------------
    def test_vencimiento_lo_detecta_el_cron(self):
        p = self._con_stock("TEST-PR-VENCE")
        fin = (fields.Datetime.now() + timedelta(hours=2)).replace(microsecond=0)
        p.product_tmpl_id.write({"suplein_promo_price": 35000, "suplein_promo_end_date": fin})
        self.assertEqual(self._payload("TEST-PR-VENCE")["promo_price_cop"], 35000)
        Snap = self.env["suplein.medusa.catalog.snapshot"]
        n = len(self._eventos("TEST-PR-VENCE"))
        # Pasa el tiempo: la promoción venció.
        with patch.object(fields.Datetime, "now", return_value=fin + timedelta(minutes=1)):
            self.assertFalse(p.product_tmpl_id._suplein_promo_vigente())
            Snap._cron_sincronizar_catalogo()
        self.assertEqual(len(self._eventos("TEST-PR-VENCE")), n + 1)
        data = self._payload("TEST-PR-VENCE")
        self.assertEqual((data["promo_price_cop"], data["promo_ends_at"], data["price_cop"]),
                         (None, None, 50000))
        self.assertEqual(self._foto("TEST-PR-VENCE").promo_publicada, 0)
        # Ya publicado el vencimiento: el cron no repite.
        with patch.object(fields.Datetime, "now", return_value=fin + timedelta(minutes=11)):
            Snap._cron_sincronizar_catalogo()
        self.assertEqual(len(self._eventos("TEST-PR-VENCE")), n + 1)

    def test_promo_ya_vencida_no_se_publica(self):
        p = self._con_stock("TEST-PR-PASADA")
        pasado = fields.Datetime.now() - timedelta(days=1)
        p.product_tmpl_id.write({"suplein_promo_price": 30000, "suplein_promo_end_date": pasado})
        self._sync(p)
        self.assertIsNone(self._payload("TEST-PR-PASADA")["promo_price_cop"])

    # --- compatibilidad ---------------------------------------------------------------
    def test_sin_promo_dedupe_key_y_retiro_compatibles(self):
        p = self._con_stock("TEST-PR-COMPAT")
        self._sync(p)
        self.assertEqual(self._eventos("TEST-PR-COMPAT").dedupe_key,
                         "catalog:TEST-PR-COMPAT:r1:s5:p50000:pub")
        p.product_tmpl_id.suplein_promo_price = 40000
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
    """`POST /suplein/medusa/v1/catalog/promo`: Medusa Admin fija o quita la promoción sin bucle."""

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
        """Simula que la cola de salida ya entregó los eventos (si no, hay pendientes con la promo vieja)."""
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
        self.assertEqual(p.product_tmpl_id.suplein_promo_price, 0)
        self.assertEqual(len(self._eventos("TEST-PM-AUTH")), 1)

    def test_solo_post(self):
        self.assertIn(self.url_open(PROMO_URL).status_code, (404, 405))

    # --- activar --------------------------------------------------------------------
    def test_activar_promo_con_fecha_sin_bucle(self):
        p = self._producto("TEST-PM-ON")
        antes = len(self._eventos("TEST-PM-ON"))
        fin = self._fin(days=3)
        res = self._post({"sku": "TEST-PM-ON", "promo_price_cop": 98000, "promo_ends_at": self._iso(fin)})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json(), {"ok": True, "sku": "TEST-PM-ON", "price_cop": 100000,
                                      "promo_price_cop": 98000, "promo_ends_at": self._iso(fin)})
        tmpl = p.product_tmpl_id
        self.assertEqual((tmpl.suplein_promo_price, tmpl.suplein_promo_end_date), (98000, fin))
        self.assertEqual(tmpl.list_price, 100000)
        # Sin eco hacia Medusa: no hay evento nuevo y la foto ya refleja precio y fecha exactos.
        self.assertEqual(len(self._eventos("TEST-PM-ON")), antes)
        foto = self._foto("TEST-PM-ON")
        self.assertEqual((foto.promo_publicada, foto.promo_fin_publicada), (98000, fin))
        self.assertEqual(self.Snap._sincronizar_catalogo(product_ids=[p.id])["encolados"], 0)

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
        self.assertEqual((p.product_tmpl_id.suplein_promo_price, p.product_tmpl_id.suplein_promo_end_date),
                         (70000, False))
        self.assertEqual(self._foto("TEST-PM-INDEF").promo_publicada, 70000)
        self.assertEqual(len(self._eventos("TEST-PM-INDEF")), 1)

    def test_variante_con_price_extra_y_hermana(self):
        attr = self.env["product.attribute"].create({"name": "Sabor promo test", "create_variant": "always"})
        v1, v2 = self.env["product.attribute.value"].create([
            {"name": "Vainilla", "attribute_id": attr.id}, {"name": "Chocolate", "attribute_id": attr.id}])
        tmpl = self.env["product.template"].create({
            "name": "Producto con variantes", "type": "consu", "is_storable": True, "list_price": 100000,
            "attribute_line_ids": [(0, 0, {"attribute_id": attr.id, "value_ids": [(6, 0, [v1.id, v2.id])]})]})
        tmpl.product_variant_ids.filtered(
            lambda v: v2 in v.product_template_attribute_value_ids.product_attribute_value_id
        ).product_template_attribute_value_ids.price_extra = 5000
        va, vb = tmpl.product_variant_ids.sorted("id")
        if vb.price_extra != 5000:
            va, vb = vb, va
        va.default_code, vb.default_code = "TEST-PM-VA", "TEST-PM-VB"
        for v in (va, vb):
            self.env["stock.quant"]._update_available_quantity(v, self.bq, 3)
        self.Snap._sincronizar_catalogo(product_ids=[va.id, vb.id])
        self._enviado("TEST-PM-VA", "TEST-PM-VB")
        self.assertEqual((va.price_extra, vb.price_extra), (0, 5000))
        res = self._post({"sku": "TEST-PM-VB", "promo_price_cop": 95000, "promo_ends_at": None})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["price_cop"], 105000)
        self.assertEqual(tmpl.suplein_promo_price, 90000)  # plantilla = promo publicada - extra
        self.assertEqual(self._foto("TEST-PM-VB").promo_publicada, 95000)
        self.assertEqual(len(self._eventos("TEST-PM-VB")), 1)  # la variante editada: sin eco
        # La hermana sí cambió en Odoo (90000) y Medusa no lo sabe: un solo evento.
        eventos_a = self._eventos("TEST-PM-VA")
        self.assertEqual(len(eventos_a), 2)
        self.assertEqual(json.loads(eventos_a[-1].payload_json)["promo_price_cop"], 90000)
        # Precio base de la variante con extra por debajo del regular de esa variante.
        malo = self._post({"sku": "TEST-PM-VB", "promo_price_cop": 105000, "promo_ends_at": None})
        self.assertEqual(malo.status_code, 400)

    def test_con_eventos_pendientes_se_reenvia_estado_actual(self):
        """Si hay un evento viejo sin enviar, llevaría la promo anterior y pisaría a Medusa."""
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
                p.product_tmpl_id.write({"suplein_promo_price": 80000, "suplein_promo_end_date": self._fin(days=1)})
                self.Snap._sincronizar_catalogo(product_ids=[p.id])
                self._enviado("TEST-PM-OFF")
                n = len(self._eventos("TEST-PM-OFF"))
                res = self._post({"sku": "TEST-PM-OFF", "promo_price_cop": valor, "promo_ends_at": None})
                self.assertEqual(res.status_code, 200, res.text)
                self.assertEqual((res.json()["promo_price_cop"], res.json()["promo_ends_at"]), (None, None))
                self.assertEqual((p.product_tmpl_id.suplein_promo_price, p.product_tmpl_id.suplein_promo_end_date),
                                 (0, False))
                foto = self._foto("TEST-PM-OFF")
                self.assertEqual((foto.promo_publicada, foto.promo_fin_publicada), (0, False))
                self.assertEqual(len(self._eventos("TEST-PM-OFF")), n)

    # --- validaciones -----------------------------------------------------------------
    def test_validaciones_400(self):
        p = self._producto("TEST-PM-VAL")
        servicio = self.env["product.product"].create({
            "name": "Servicio promo", "default_code": "TEST-PM-SERV", "type": "service", "list_price": 30000})
        fin = self._iso(self._fin(days=1))
        casos = {
            "igual al regular": {"sku": "TEST-PM-VAL", "promo_price_cop": 100000, "promo_ends_at": None},
            "mayor al regular": {"sku": "TEST-PM-VAL", "promo_price_cop": 120000, "promo_ends_at": None},
            "negativo": {"sku": "TEST-PM-VAL", "promo_price_cop": -5, "promo_ends_at": None},
            "decimal": {"sku": "TEST-PM-VAL", "promo_price_cop": 9999.5, "promo_ends_at": None},
            "texto": {"sku": "TEST-PM-VAL", "promo_price_cop": "9000", "promo_ends_at": None},
            "booleano": {"sku": "TEST-PM-VAL", "promo_price_cop": True, "promo_ends_at": None},
            "fecha sin precio": {"sku": "TEST-PM-VAL", "promo_price_cop": None, "promo_ends_at": fin},
            "fecha con precio 0": {"sku": "TEST-PM-VAL", "promo_price_cop": 0, "promo_ends_at": fin},
            "fecha inválida": {"sku": "TEST-PM-VAL", "promo_price_cop": 50000, "promo_ends_at": "mañana"},
            "sin promo_price_cop": {"sku": "TEST-PM-VAL"},
            "sku inválido": {"sku": "con espacios", "promo_price_cop": 5000},
            "servicio": {"sku": "TEST-PM-SERV", "promo_price_cop": 20000, "promo_ends_at": None},
        }
        for nombre, payload in casos.items():
            with self.subTest(caso=nombre):
                res = self._post(payload)
                self.assertEqual(res.status_code, 400, res.text)
                self.assertFalse(res.json()["ok"])
        self.assertEqual((p.product_tmpl_id.suplein_promo_price, p.product_tmpl_id.suplein_promo_end_date), (0, False))
        self.assertEqual(servicio.product_tmpl_id.suplein_promo_price, 0)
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
            p.product_tmpl_id.with_user(bridge).write({"suplein_promo_price": 1000})

    # --- vencimiento ----------------------------------------------------------------
    def test_cron_vence_promo_creada_desde_medusa(self):
        p = self._producto("TEST-PM-CRON")
        fin = self._fin(hours=2)
        res = self._post({"sku": "TEST-PM-CRON", "promo_price_cop": 85000, "promo_ends_at": self._iso(fin)})
        self.assertEqual(res.status_code, 200, res.text)
        n = len(self._eventos("TEST-PM-CRON"))
        Snap = self.env["suplein.medusa.catalog.snapshot"]
        # Antes del vencimiento el cron no hace nada.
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
        # Ya retirada: el siguiente ciclo no repite.
        with patch.object(fields.Datetime, "now", return_value=fin + timedelta(minutes=11)):
            Snap._cron_sincronizar_catalogo()
        self.assertEqual(len(self._eventos("TEST-PM-CRON")), n + 1)
        self.assertTrue(p.exists())
