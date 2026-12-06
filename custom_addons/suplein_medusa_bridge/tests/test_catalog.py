# -*- coding: utf-8 -*-
"""Fase 2: SKU único, flag de publicación web, stock total de todas las bodegas internas y outbox incremental.

Todo se ejecuta dentro de la transacción del test (rollback): los productos, cantidades y movimientos
son de prueba y nunca quedan en la base.
"""
import json
from datetime import timedelta
from unittest.mock import patch

import psycopg2

from odoo import Command, fields
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger

from odoo.addons.suplein_medusa_bridge.models import product_product as pp_mod
from odoo.addons.suplein_medusa_bridge.models.product_template import sku_excluido_web
from odoo.addons.suplein_medusa_bridge.models.suplein_medusa_catalog_snapshot import EVENT_TYPE_CATALOGO

SNAPSHOT_MODEL = "odoo.addons.suplein_medusa_bridge.models.suplein_medusa_catalog_snapshot"


class CatalogoCommon(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.company.write({"suplein_medusa_stock_seguridad": 0, "suplein_medusa_excluir_vencidos": True})
        cls.bridge_user = cls.env.ref("suplein_medusa_bridge.user_medusa_bridge")
        cls.wh_bq = cls._bodega("BQ")
        cls.wh_rm = cls._bodega("RM")
        cls.bq = cls.wh_bq.lot_stock_id
        cls.rm = cls.wh_rm.lot_stock_id
        cls.Snapshot = cls.env["suplein.medusa.catalog.snapshot"]._entorno_puente()
        cls.Outbox = cls.env["suplein.medusa.outbox"]

    @classmethod
    def _bodega(cls, code):
        wh = cls.env["stock.warehouse"].search([("code", "=", code), ("company_id", "=", cls.company.id)], limit=1)
        return wh or cls.env["stock.warehouse"].create({"name": "Bodega test %s" % code, "code": code})

    def _producto(self, sku, precio=50000, **vals):
        return self.env["product.product"].create(dict({
            "name": "Producto prueba %s" % sku, "default_code": sku, "type": "consu",
            "is_storable": True, "list_price": precio,
        }, **vals))

    def _stock(self, product, location, qty, lot=None):
        self.env["stock.quant"]._update_available_quantity(product, location, qty, lot_id=lot)

    def _disponible(self, product):
        return self.Snapshot._calcular_disponible_web(self.Snapshot.env["product.product"].browse(product.id))[product.id]

    def _sync(self, *products):
        return self.Snapshot._sincronizar_catalogo(product_ids=[p.id for p in products])

    def _eventos(self, sku):
        return self.Outbox.search([("event_type", "=", EVENT_TYPE_CATALOGO),
                                   ("dedupe_key", "=like", "catalog:%s:r%%" % sku)], order="id asc")

    def _foto(self, sku):
        return self.env["suplein.medusa.catalog.snapshot"].search([("sku", "=", sku)])


@tagged("post_install", "-at_install")
class TestSkuYPublicacion(CatalogoCommon):

    def test_indice_unico_parcial_existe(self):
        self.env.cr.execute("SELECT indexdef FROM pg_indexes WHERE indexname = %s", (pp_mod.SKU_UNIQUE_INDEX,))
        row = self.env.cr.fetchone()
        self.assertTrue(row, "Falta el índice único parcial de default_code")
        self.assertIn("UNIQUE", row[0])
        self.assertIn("default_code IS NOT NULL", row[0])
        self.assertIn("<>", row[0])

    def test_sku_duplicado_bloqueado_incluso_archivado(self):
        original = self._producto("TEST-BR-DUP")
        with mute_logger("odoo.sql_db"), self.assertRaises(psycopg2.IntegrityError), self.env.cr.savepoint():
            self._producto("TEST-BR-DUP")
            self.env.flush_all()
        original.active = False
        with mute_logger("odoo.sql_db"), self.assertRaises(psycopg2.IntegrityError), self.env.cr.savepoint():
            self._producto("TEST-BR-DUP")
            self.env.flush_all()
        # Sin SKU (NULL o vacío) no choca: el índice es parcial.
        a = self._producto(False)
        b = self._producto(False)
        self.env.flush_all()
        self.assertTrue(a.exists() and b.exists())

    def test_formato_de_sku(self):
        for malo in ("test-sku", "TEST SKU", "TÉST-1", "-TEST", "TEST_1"):
            with self.subTest(sku=malo), self.assertRaises(ValidationError), self.env.cr.savepoint():
                self._producto(malo)
        self.assertTrue(self._producto("PRO-WHE-5LB-TEST"))

    def test_skus_actuales_cumplen_formato(self):
        codigos = self.env["product.product"].with_context(active_test=False).search(
            [("default_code", "!=", False)]).mapped("default_code")
        malos = [c for c in codigos if not pp_mod.SKU_RE.match(c)]
        self.assertFalse(malos, "SKUs existentes fuera de formato: %s" % malos)
        self.assertEqual(len(codigos), len(set(codigos)), "SKUs existentes duplicados")

    def test_flag_publicar_web_por_defecto(self):
        almacenable = self._producto("TEST-BR-PUB")
        servicio = self._producto("TEST-BR-SRV", type="service", is_storable=False)
        consumible = self._producto("TEST-BR-CONSU", is_storable=False)
        historico = self._producto("HIST-TEST-BR")
        envio = self._producto("ENVIO-TEST-BR", type="service", is_storable=False)
        envio_almacenable = self._producto("ENVIO-TEST-BR-2")
        self.assertTrue(almacenable.product_tmpl_id.suplein_publicar_web)
        for p in (servicio, consumible, historico, envio, envio_almacenable):
            with self.subTest(sku=p.default_code):
                self.assertFalse(p.product_tmpl_id.suplein_publicar_web)
        for sku in ("SUPLEIN-PUNTOS-DESCUENTO", "SUPLEIN-PREMIUM-ANUAL", "HIST-VENTA-ODOO", "ENVIO-BQ"):
            self.assertTrue(sku_excluido_web(sku))
        self.assertFalse(sku_excluido_web("PRO-WHE-5LB"))
        # Datos reales: ningún servicio, HIST-* ni el descuento por puntos queda publicable.
        excluidos = self.env["product.template"].with_context(active_test=False).search([
            "|", "|", ("type", "=", "service"), ("default_code", "=like", "HIST-%"),
            ("default_code", "=", "SUPLEIN-PUNTOS-DESCUENTO")])
        self.assertFalse(excluidos.filtered("suplein_publicar_web"))

    def test_flag_no_se_puede_marcar_en_no_elegibles_y_se_puede_desmarcar(self):
        servicio = self._producto("TEST-BR-SRV2", type="service", is_storable=False)
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            servicio.product_tmpl_id.suplein_publicar_web = True
        historico = self._producto("HIST-TEST-BR2")
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            historico.product_tmpl_id.suplein_publicar_web = True
        normal = self._producto("TEST-BR-MANUAL")
        normal.product_tmpl_id.suplein_publicar_web = False
        normal.product_tmpl_id.list_price = 61000
        self.assertFalse(normal.product_tmpl_id.suplein_publicar_web, "La desmarca manual se respeta")
        # Renombrar a HIST-* lo retira automáticamente.
        otro = self._producto("TEST-BR-RENOMBRA")
        otro.default_code = "HIST-TEST-BR-RENOMBRA"
        self.assertFalse(otro.product_tmpl_id.suplein_publicar_web)

    def test_inicializacion_solo_toca_el_flag(self):
        p = self._producto("TEST-BR-INIT", precio=77000)
        self.env.flush_all()
        self.env.cr.execute("UPDATE product_template SET suplein_publicar_web = false WHERE id = %s",
                            (p.product_tmpl_id.id,))
        self.env.invalidate_all()
        stats = self.env["product.template"]._suplein_inicializar_publicar_web()
        self.assertGreaterEqual(stats["marcadas"], 1)
        self.assertTrue(p.product_tmpl_id.suplein_publicar_web)
        self.assertEqual(p.list_price, 77000)
        self.assertEqual(self.env["product.template"]._suplein_inicializar_publicar_web()["marcadas"], 0)


@tagged("post_install", "-at_install")
class TestStockTodasLasBodegas(CatalogoCommon):

    def test_ubicaciones_internas_de_bodegas_activas(self):
        ubicaciones = self.Snapshot._ubicaciones_stock_web(self.company)
        self.assertIn(self.bq, ubicaciones)
        self.assertIn(self.rm, ubicaciones)
        self.assertEqual(set(ubicaciones.mapped("usage")), {"internal"})
        self.assertNotIn(self.env.ref("stock.stock_location_customers"), ubicaciones)
        self.assertNotIn(self.env.ref("stock.stock_location_suppliers"), ubicaciones)
        inactiva = self.env["stock.warehouse"].create({"name": "Bodega test archivada", "code": "TZA"})
        self.assertIn(inactiva.lot_stock_id, self.Snapshot._ubicaciones_stock_web(self.company))
        inactiva.active = False
        self.assertNotIn(inactiva.lot_stock_id.id, self.Snapshot._ubicaciones_stock_web(self.company).ids)

    def test_suma_todas_las_ubicaciones_internas(self):
        p = self._producto("TEST-BR-STOCK")
        self._stock(p, self.bq, 10)
        self._stock(p, self.rm, 7)
        estante = self.env["stock.location"].create({"name": "Estante test", "usage": "internal",
                                                     "location_id": self.bq.id})
        self._stock(p, estante, 2)
        self.assertEqual(self._disponible(p), 19)
        # Un contexto heredado (bodega RM, lot_id=False...) nunca reduce el alcance.
        contaminado = self.Snapshot.env["product.product"].with_context(
            warehouse_id=self.wh_rm.id, location=self.rm.id, lot_id=False, owner_id=False).browse(p.id)
        self.assertEqual(self.Snapshot._calcular_disponible_web(contaminado)[p.id], 19)
        solo_rm = self._producto("TEST-BR-SOLO-RM")
        self._stock(solo_rm, self.rm, 25)
        self.assertEqual(self._disponible(solo_rm), 25)
        sin_stock = self._producto("TEST-BR-SIN-STOCK")
        self.assertEqual(self._disponible(sin_stock), 0)

    def test_reservas_en_cualquier_bodega_reducen_y_nunca_negativo(self):
        p = self._producto("TEST-BR-RES-RM")
        self._stock(p, self.rm, 3)
        self._stock(p, self.bq, -5)  # quant negativo (sobreventa): el total nunca baja de 0
        self.assertEqual(self._disponible(p), 0)
        self._stock(p, self.bq, 9)
        self.assertEqual(self._disponible(p), 7)

    def test_stock_de_seguridad_y_nunca_negativo(self):
        p = self._producto("TEST-BR-SEG")
        self._stock(p, self.bq, 10)
        self.company.suplein_medusa_stock_seguridad = 3
        self.assertEqual(self._disponible(p), 7)
        self.company.suplein_medusa_stock_seguridad = 50
        self.assertEqual(self._disponible(p), 0)
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.company.suplein_medusa_stock_seguridad = -1

    def test_reservas_reducen_el_disponible(self):
        p = self._producto("TEST-BR-RES")
        self._stock(p, self.bq, 10)
        salida = self.env["stock.picking"].create({
            "picking_type_id": self.wh_bq.out_type_id.id,
            "location_id": self.bq.id,
            "location_dest_id": self.env.ref("stock.stock_location_customers").id,
            "move_ids": [Command.create({
                "name": p.name, "product_id": p.id, "product_uom_qty": 4, "product_uom": p.uom_id.id,
                "location_id": self.bq.id,
                "location_dest_id": self.env.ref("stock.stock_location_customers").id})],
        })
        salida.action_confirm()
        salida.action_assign()
        self.assertEqual(self._disponible(p), 6)

    def test_lotes_vencidos_se_excluyen_y_sin_fecha_no(self):
        if "estado_vencimiento" not in self.env["stock.lot"]._fields:
            self.skipTest("suplein_vencimientos no instalado")
        p = self._producto("TEST-BR-LOTES", tracking="lot")
        vencido = self.env["stock.lot"].create({"name": "TEST-BR-L-VENC", "product_id": p.id,
                                                "company_id": self.company.id})
        vencido.expiration_date = fields.Datetime.now() - timedelta(days=3)
        sin_fecha = self.env["stock.lot"].create({"name": "TEST-BR-L-SINF", "product_id": p.id,
                                                  "company_id": self.company.id})
        sin_fecha.expiration_date = False
        self.assertEqual((vencido.estado_vencimiento, sin_fecha.estado_vencimiento), ("vencido", "sin_fecha"))
        self._stock(p, self.bq, 5, lot=vencido)
        self._stock(p, self.bq, 3, lot=sin_fecha)
        self.assertEqual(self._disponible(p), 3)
        self.company.suplein_medusa_excluir_vencidos = False
        self.assertEqual(self._disponible(p), 8)


@tagged("post_install", "-at_install")
class TestSnapshotIncremental(CatalogoCommon):

    def test_solo_encola_cuando_cambia_stock_o_precio(self):
        p = self._producto("TEST-BR-SNAP", precio=50000)
        self._stock(p, self.bq, 10)

        stats = self._sync(p)
        self.assertEqual((stats["encolados"], stats["sin_cambio"]), (1, 0))
        ev1 = self._eventos("TEST-BR-SNAP")
        self.assertEqual(len(ev1), 1)
        self.assertEqual(ev1.dedupe_key, "catalog:TEST-BR-SNAP:r1:s10:p50000:pub")
        self.assertEqual(json.loads(ev1.payload_json), {
            "sku": "TEST-BR-SNAP", "publish": True, "available": 10, "price": 50000, "price_cop": 50000,
            "promo_price_cop": None, "promo_ends_at": None,
            "currency": "COP", "location": "all_internal", "revision": 1})
        foto = self._foto("TEST-BR-SNAP")
        self.assertEqual((foto.stock_publicado, foto.precio_publicado, foto.revision, foto.publicado),
                         (10, 50000, 1, True))

        # Sin cambios: no encola nada.
        self.assertEqual(self._sync(p)["encolados"], 0)
        self.assertEqual(len(self._eventos("TEST-BR-SNAP")), 1)

        # Traslado BQ -> RM: el total no cambia, no se encola nada.
        self._stock(p, self.bq, -4)
        self._stock(p, self.rm, 4)
        self.assertEqual(self._sync(p)["encolados"], 0)

        # Cambio de precio base: encola y deja obsoleta la revisión anterior aún pendiente.
        p.list_price = 52500
        self.assertEqual(self._sync(p)["encolados"], 1)
        ev = self._eventos("TEST-BR-SNAP")
        self.assertEqual(len(ev), 2)
        self.assertEqual(ev[0].state, "descartado")
        self.assertIn("revisión 2", ev[0].last_error)
        self.assertEqual((ev[1].state, json.loads(ev[1].payload_json)["price"]), ("pendiente", 52500))

        # Cambio de stock en BQ: encola.
        self._stock(p, self.bq, -4)
        self.assertEqual(self._sync(p)["encolados"], 1)
        self.assertEqual(json.loads(self._eventos("TEST-BR-SNAP")[-1].payload_json)["available"], 6)
        self.assertEqual(foto.revision, 3)

        # Despublicar: retira el SKU (disponible 0) una sola vez.
        p.product_tmpl_id.suplein_publicar_web = False
        stats = self._sync(p)
        self.assertEqual((stats["encolados"], stats["retirados"]), (1, 1))
        ultimo = json.loads(self._eventos("TEST-BR-SNAP")[-1].payload_json)
        self.assertEqual((ultimo["publish"], ultimo["available"]), (False, 0))
        self.assertEqual(self._sync(p)["encolados"], 0)

        # Volver al mismo estado anterior genera una revisión nueva (no la deduplica contra la vieja).
        p.product_tmpl_id.suplein_publicar_web = True
        self.assertEqual(self._sync(p)["encolados"], 1)
        self.assertTrue(self._eventos("TEST-BR-SNAP")[-1].dedupe_key.startswith("catalog:TEST-BR-SNAP:r5:"))

    def test_cuadre_completo_sobre_catalogo_real(self):
        """El cron recorre el catálogo real: excluye servicios/HIST-* y una segunda pasada no encola nada."""
        # Parte de una foto vacía (solo en esta transacción) para ejercitar la carga inicial completa.
        self.env["suplein.medusa.catalog.snapshot"].search([]).unlink()
        stats = self.env["suplein.medusa.catalog.snapshot"]._cron_sincronizar_catalogo()
        self.assertFalse(stats["omitido"])
        self.assertGreater(stats["encolados"], 0)
        # Cada SKU encolado queda con su evento en la foto (si la base ya tenía ese mismo evento r1,
        # la deduplicación devuelve el existente en lugar de crear otro).
        fotos = self.env["suplein.medusa.catalog.snapshot"].search([])
        self.assertEqual(len(fotos), stats["encolados"])
        nuevos = fotos.mapped("last_outbox_id")
        self.assertEqual(len(nuevos), stats["encolados"])
        self.assertTrue(all(ev.event_type == "catalog.sku.updated" for ev in nuevos))
        for ev in nuevos:
            data = json.loads(ev.payload_json)
            self.assertFalse(sku_excluido_web(data["sku"]), data["sku"])
            self.assertGreaterEqual(data["available"], 0)
            self.assertEqual(ev.create_uid, self.bridge_user)
        self.assertTrue(all(f.create_uid == self.bridge_user for f in fotos))
        self.assertEqual(self.env["suplein.medusa.catalog.snapshot"]._cron_sincronizar_catalogo()["encolados"], 0)

    def test_validar_entrega_en_bq_encola_automaticamente(self):
        bodeguero = new_test_user(self.env, login="bridge_stock_test",
                                  groups="base.group_user,stock.group_stock_user")
        p = self._producto("TEST-BR-PICK", precio=40000)
        proveedor = self.env.ref("stock.stock_location_suppliers")
        clientes = self.env.ref("stock.stock_location_customers")

        def _validar(tipo, origen, destino, qty):
            picking = self.env["stock.picking"].with_user(bodeguero).create({
                "picking_type_id": tipo.id, "location_id": origen.id, "location_dest_id": destino.id,
                "move_ids": [Command.create({
                    "name": p.name, "product_id": p.id, "product_uom_qty": qty, "product_uom": p.uom_id.id,
                    "location_id": origen.id, "location_dest_id": destino.id})],
            })
            picking.action_confirm()
            picking.action_assign()
            picking.move_ids.write({"quantity": qty, "picked": True})
            picking.button_validate()
            self.assertEqual(picking.state, "done")
            return picking

        _validar(self.wh_bq.in_type_id, proveedor, self.bq, 12)
        ev = self._eventos("TEST-BR-PICK")
        self.assertEqual(len(ev), 1)
        self.assertEqual(json.loads(ev.payload_json)["available"], 12)
        self.assertEqual(ev.create_uid, self.bridge_user, "Se encola como el usuario técnico, no el bodeguero")

        # Recepción en RM: también suma al disponible web total.
        _validar(self.wh_rm.in_type_id, proveedor, self.rm, 30)
        ev = self._eventos("TEST-BR-PICK")
        self.assertEqual(len(ev), 2)
        self.assertEqual(json.loads(ev[-1].payload_json)["available"], 42)

        # Entrega desde BQ: encola el nuevo disponible.
        _validar(self.wh_bq.out_type_id, self.bq, clientes, 5)
        ev = self._eventos("TEST-BR-PICK")
        self.assertEqual(len(ev), 3)
        self.assertEqual(json.loads(ev[-1].payload_json)["available"], 37)

    def test_boton_masivo_republica_todos_los_vendibles_con_sku(self):
        p = self._producto("TEST-BR-MASIVO", precio=61000)
        self._stock(p, self.bq, 4)
        self._stock(p, self.rm, 6)
        no_vendible = self._producto("TEST-BR-NO-VENDIBLE")
        self._stock(no_vendible, self.bq, 9)
        no_vendible.sale_ok = False
        Snap = self.env["suplein.medusa.catalog.snapshot"]
        Snap._cron_sincronizar_catalogo()
        self.assertFalse(self._eventos("TEST-BR-NO-VENDIBLE"), "Solo productos vendibles")
        self.assertEqual(Snap._cron_sincronizar_catalogo()["encolados"], 0, "El cron sigue siendo incremental")

        stats = Snap._cron_sincronizar_catalogo(forzar=True)
        publicables = self.env["product.product"].search([
            ("product_tmpl_id.suplein_publicar_web", "=", True), ("sale_ok", "=", True),
            ("default_code", "!=", False)])
        self.assertEqual(stats["encolados"], len(publicables), "Republica todos los SKUs vendibles")
        self.assertEqual(stats["sin_cambio"], 0)
        ultimo = json.loads(self._eventos("TEST-BR-MASIVO")[-1].payload_json)
        self.assertEqual((ultimo["available"], ultimo["price_cop"], ultimo["price"], ultimo["location"]),
                         (10, 61000, 61000, "all_internal"))
        fotos = Snap.search([("sku", "in", publicables.mapped("default_code"))])
        self.assertEqual(len(fotos), len(publicables))

        # Dejar de ser vendible lo retira de la web.
        p.sale_ok = False
        stats = self._sync(p)
        self.assertEqual(stats["retirados"], 1)
        ultimo = json.loads(self._eventos("TEST-BR-MASIVO")[-1].payload_json)
        self.assertEqual((ultimo["publish"], ultimo["available"]), (False, 0))

    def test_fallo_del_puente_no_bloquea_la_validacion(self):
        p = self._producto("TEST-BR-PICK-ERR")
        proveedor = self.env.ref("stock.stock_location_suppliers")
        picking = self.env["stock.picking"].create({
            "picking_type_id": self.wh_bq.in_type_id.id, "location_id": proveedor.id,
            "location_dest_id": self.bq.id,
            "move_ids": [Command.create({
                "name": p.name, "product_id": p.id, "product_uom_qty": 3, "product_uom": p.uom_id.id,
                "location_id": proveedor.id, "location_dest_id": self.bq.id})],
        })
        picking.action_confirm()
        picking.move_ids.write({"quantity": 3, "picked": True})
        with patch(SNAPSHOT_MODEL + ".SupleinMedusaCatalogSnapshot._sincronizar_catalogo",
                   side_effect=RuntimeError("fallo simulado")), mute_logger(SNAPSHOT_MODEL):
            picking.button_validate()
        self.assertEqual(picking.state, "done")
        self.assertFalse(self._eventos("TEST-BR-PICK-ERR"))
        # El cuadre posterior lo recupera.
        self.assertEqual(self._sync(p)["encolados"], 1)

    def test_cron_de_catalogo_configurado(self):
        cron = self.env.ref("suplein_medusa_bridge.ir_cron_suplein_medusa_catalog_sync")
        self.assertTrue(cron.active)
        self.assertEqual((cron.interval_number, cron.interval_type), (10, "minutes"))
        self.assertEqual(cron.code.strip(), "model._cron_sincronizar_catalogo()")
