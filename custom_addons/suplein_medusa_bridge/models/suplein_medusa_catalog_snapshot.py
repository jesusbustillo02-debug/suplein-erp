# -*- coding: utf-8 -*-
"""Foto del catálogo publicado en Medusa y detección incremental de cambios (Fase 2).

Por SKU guarda el último stock disponible y el precio base (COP entero) que se encolaron hacia Medusa.
`_sincronizar_catalogo` compara el estado actual de los productos con `suplein_publicar_web` contra
esta foto y encola en `suplein.medusa.outbox` **solo** los SKUs cuyo stock, precio o publicación cambió.

Reglas (Fase 0, CLAUDE.md §3.1):
- Stock = `free_qty` leído exclusivamente en `BQ/Existencias` (y sus sububicaciones). `RM/Existencias`
  nunca cuenta. Se resta el stock de seguridad de la compañía y, si aplica, las unidades libres de lotes
  vencidos. Nunca se publica un número negativo.
- Precio = `list_price + price_extra` (precio final al público, COP entero). Nunca se suma IVA.
- Solo lee stock: jamás escribe en `stock.quant`, movimientos ni ventas.
- Todo se ejecuta como el usuario técnico del puente (`with_user`), nunca con `sudo()`.
"""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import AccessError
from odoo.tools import float_round

_logger = logging.getLogger(__name__)

EVENT_TYPE_CATALOGO = "catalog.sku.updated"
BQ_WAREHOUSE_CODE = "BQ"
BRIDGE_USER_XMLID = "suplein_medusa_bridge.user_medusa_bridge"
# Claves de contexto que filtran el cálculo de cantidades: se QUITAN (no se ponen en False, porque
# Odoo trata `lot_id=False` como «solo quants sin lote») para leer siempre todo BQ/Existencias.
_CTX_CANTIDADES_FILTROS = ("warehouse_id", "lot_id", "owner_id", "package_id", "from_date", "to_date")


class SupleinMedusaCatalogSnapshot(models.Model):
    _name = "suplein.medusa.catalog.snapshot"
    _description = "Foto del catálogo publicado en Medusa (stock y precio base por SKU)"
    _order = "sku"
    _rec_name = "sku"

    sku = fields.Char(string="SKU", required=True, readonly=True, index=True)
    product_id = fields.Many2one("product.product", string="Producto", readonly=True,
                                 ondelete="set null", index=True)
    company_id = fields.Many2one("res.company", string="Compañía", required=True, readonly=True,
                                 default=lambda self: self.env.company)
    publicado = fields.Boolean(string="Publicado en web", readonly=True)
    stock_publicado = fields.Integer(string="Stock publicado", readonly=True)
    precio_publicado = fields.Integer(string="Precio base publicado (COP)", readonly=True)
    revision = fields.Integer(string="Revisión", readonly=True, default=0,
                              help="Aumenta en 1 cada vez que se encola un cambio para este SKU.")
    last_outbox_id = fields.Many2one("suplein.medusa.outbox", string="Último evento encolado",
                                     readonly=True, ondelete="set null")
    last_change_at = fields.Datetime(string="Último cambio encolado", readonly=True)

    _sql_constraints = [
        ("sku_unique", "UNIQUE(sku)", "Ya existe una foto de catálogo para este SKU."),
    ]

    # ------------------------------------------------------------------
    # Entorno del usuario técnico
    # ------------------------------------------------------------------
    @api.model
    def _entorno_puente(self):
        """Modelo en un entorno limpio del usuario técnico (sin sudo y sin contexto heredado)."""
        bridge_user = self.env.ref(BRIDGE_USER_XMLID, raise_if_not_found=False)
        if not bridge_user:
            return None
        env = self.env(user=bridge_user.id, su=False,
                       context={"allowed_company_ids": [bridge_user.company_id.id]})
        return env[self._name]

    # ------------------------------------------------------------------
    # Cálculos (solo lectura)
    # ------------------------------------------------------------------
    @api.model
    def _ubicacion_bq(self, company=None):
        """Ubicación de existencias de la bodega BQ (`BQ/Existencias`) de la compañía."""
        company = company or self.env.company
        warehouse = self.env["stock.warehouse"].search(
            [("code", "=", BQ_WAREHOUSE_CODE), ("company_id", "=", company.id)], limit=1)
        return warehouse.lot_stock_id

    @api.model
    def _vencido_libre_por_producto(self, products, ubicacion):
        """Unidades libres (no reservadas) en lotes vencidos dentro de la ubicación.

        Depende de `stock.lot.estado_vencimiento` (módulo `suplein_vencimientos`). Los lotes `sin_fecha`
        y vigentes nunca se descuentan. Si el campo no existe, no descuenta nada.
        """
        if not products or "estado_vencimiento" not in self.env["stock.lot"]._fields:
            return {}
        quants = self.env["stock.quant"].search([
            ("product_id", "in", products.ids),
            ("location_id", "child_of", ubicacion.id),
            ("lot_id.estado_vencimiento", "=", "vencido"),
        ])
        res = {}
        for quant in quants:
            libre = max(0.0, quant.quantity - quant.reserved_quantity)
            res[quant.product_id.id] = res.get(quant.product_id.id, 0.0) + libre
        return res

    @api.model
    def _calcular_disponible_web(self, products, company=None, ubicacion=None):
        """Disponible web por producto: `free_qty` en BQ/Existencias − vencidos − stock de seguridad.

        :returns: dict {product_id: int >= 0}
        """
        company = company or self.env.company
        ubicacion = ubicacion or self._ubicacion_bq(company)
        if not products:
            return {}
        if not ubicacion:
            raise ValueError("No existe la bodega BQ con ubicación de existencias para la compañía.")
        seguridad = max(0, company.suplein_medusa_stock_seguridad)
        products.invalidate_recordset(["free_qty"])
        contexto = {k: v for k, v in products.env.context.items() if k not in _CTX_CANTIDADES_FILTROS}
        contexto["location"] = ubicacion.id
        en_bq = products.with_env(products.env(context=contexto))
        vencidos = (self._vencido_libre_por_producto(products, ubicacion)
                    if company.suplein_medusa_excluir_vencidos else {})
        res = {}
        for product in en_bq:
            qty = product.free_qty - vencidos.get(product.id, 0.0) - seguridad
            res[product.id] = max(0, int(float_round(qty, precision_digits=0, rounding_method="DOWN")))
        return res

    @api.model
    def _precio_base(self, product):
        """Precio base regular publicado (precio final al público, COP entero; nunca suma IVA)."""
        return int(float_round(product.list_price + product.price_extra, precision_digits=0))

    # ------------------------------------------------------------------
    # Detección de cambios y encolado
    # ------------------------------------------------------------------
    @api.model
    def _sincronizar_catalogo(self, product_ids=None):
        """Compara productos publicables con la foto y encola solo los SKUs que cambiaron.

        :param product_ids: limita el análisis a estos productos (y a sus fotos); None = catálogo completo.
        :returns: dict de estadísticas.
        """
        company = self.env.company
        ubicacion = self._ubicacion_bq(company)
        if not ubicacion:
            _logger.warning("Puente Medusa: no existe la bodega %s; sincronización de catálogo omitida.",
                            BQ_WAREHOUSE_CODE)
            return {"omitido": True, "encolados": 0}

        Product = self.env["product.product"].with_context(active_test=False)
        if product_ids is None:
            candidatos = Product.search([
                ("product_tmpl_id.suplein_publicar_web", "=", True),
                ("company_id", "in", [False, company.id]),
            ])
            fotos = self.search([("company_id", "=", company.id)])
        else:
            alcance = Product.browse(product_ids).exists()
            candidatos = alcance.filtered(lambda p: p.product_tmpl_id.suplein_publicar_web)
            skus = [c for c in alcance.mapped("default_code") if c]
            fotos = self.search([("company_id", "=", company.id),
                                 "|", ("product_id", "in", alcance.ids), ("sku", "in", skus)])

        activos = candidatos.filtered(lambda p: p.active and p.product_tmpl_id.active)
        publicables = activos.filtered("default_code")
        sin_sku = activos - publicables
        if sin_sku:
            _logger.warning("Puente Medusa: %s productos publicables sin SKU (ids %s) no se sincronizan.",
                            len(sin_sku), sin_sku.ids[:20])

        disponibles = self._calcular_disponible_web(publicables, company, ubicacion)
        deseado = {p.default_code: (p, disponibles[p.id], self._precio_base(p)) for p in publicables}
        por_sku = {f.sku: f for f in fotos}

        stats = {"omitido": False, "evaluados": len(deseado), "encolados": 0, "sin_cambio": 0,
                 "retirados": 0, "sin_sku": len(sin_sku)}
        for sku in sorted(deseado):
            product, stock, precio = deseado[sku]
            foto = por_sku.get(sku)
            if (foto and foto.publicado and foto.stock_publicado == stock
                    and foto.precio_publicado == precio and foto.product_id == product):
                stats["sin_cambio"] += 1
                continue
            self._encolar_cambio(foto, sku, product, company, ubicacion, True, stock, precio)
            stats["encolados"] += 1
        for sku in sorted(set(por_sku) - set(deseado)):
            foto = por_sku[sku]
            if foto.publicado:
                # Despublicado, archivado o SKU renombrado: Medusa lo retira (disponible 0).
                self._encolar_cambio(foto, sku, foto.product_id, company, ubicacion, False, 0,
                                     foto.precio_publicado)
                stats["encolados"] += 1
                stats["retirados"] += 1
        if stats["encolados"]:
            _logger.info("Puente Medusa: catálogo, %s SKUs encolados (%s retirados), %s sin cambio.",
                         stats["encolados"], stats["retirados"], stats["sin_cambio"])
        return stats

    @api.model
    def _encolar_cambio(self, foto, sku, product, company, ubicacion, publicado, stock, precio):
        revision = (foto.revision if foto else 0) + 1
        payload = {
            "sku": sku,
            "publish": publicado,
            "available": stock,
            "price": precio,
            "currency": "COP",
            "location": ubicacion.complete_name,
            "revision": revision,
        }
        dedupe_key = "catalog:%s:r%s:s%s:p%s:%s" % (sku, revision, stock, precio,
                                                    "pub" if publicado else "unpub")
        Outbox = self.env["suplein.medusa.outbox"]
        evento = Outbox._encolar(EVENT_TYPE_CATALOGO, dedupe_key, payload)
        # Las revisiones anteriores aún no enviadas quedan obsoletas: Medusa solo necesita la última.
        obsoletos = Outbox.search([
            ("event_type", "=", EVENT_TYPE_CATALOGO),
            ("state", "in", ("pendiente", "error")),
            ("dedupe_key", "=like", "catalog:%s:r%%" % sku),
            ("id", "!=", evento.id),
        ])
        if obsoletos:
            obsoletos.write({"state": "descartado", "next_retry_at": False,
                             "last_error": "Reemplazado por la revisión %s" % revision})
        vals = {
            "product_id": product.id if product else False,
            "publicado": publicado,
            "stock_publicado": stock,
            "precio_publicado": precio,
            "revision": revision,
            "last_outbox_id": evento.id,
            "last_change_at": fields.Datetime.now(),
        }
        if foto:
            foto.write(vals)
        else:
            self.create(dict(vals, sku=sku, company_id=company.id))
        return evento

    # ------------------------------------------------------------------
    # Disparadores
    # ------------------------------------------------------------------
    @api.model
    def _cron_sincronizar_catalogo(self):
        """Cron periódico: cuadre completo como usuario técnico del puente."""
        Snapshot = self._entorno_puente()
        if Snapshot is None:
            _logger.warning("Puente Medusa: falta el usuario técnico; sincronización de catálogo omitida.")
            return {"omitido": True, "encolados": 0}
        return Snapshot._sincronizar_catalogo()

    @api.model
    def _sincronizar_desde_inventario(self, product_ids):
        """Disparo tras validar un movimiento en BQ. Nunca bloquea la operación de bodega: ante
        cualquier fallo lo registra y el cron periódico hace el cuadre."""
        Snapshot = self._entorno_puente()
        if Snapshot is None or not product_ids:
            return False
        try:
            with self.env.cr.savepoint():
                return Snapshot._sincronizar_catalogo(product_ids=list(product_ids))
        except Exception as exc:  # noqa: BLE001 - jamás debe impedir validar una entrega
            _logger.warning("Puente Medusa: no se pudo encolar el catálogo tras validar inventario (%s); "
                            "el cron lo cuadrará.", type(exc).__name__)
            return False

    @api.model
    def _accion_sincronizar_manual(self):
        """Botón «Sincronizar catálogo/stock a outbox» (solo administradores)."""
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Solo un administrador puede forzar la sincronización del catálogo."))
        stats = self._cron_sincronizar_catalogo()
        if stats.get("omitido"):
            mensaje, tipo = _("Sincronización omitida: falta la bodega BQ o el usuario técnico."), "warning"
        else:
            mensaje = _("%(enc)s SKUs encolados (%(ret)s retirados), %(sin)s sin cambios.",
                        enc=stats["encolados"], ret=stats["retirados"], sin=stats["sin_cambio"])
            tipo = "success"
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": _("Catálogo → cola de salida Medusa"), "message": mensaje,
                       "type": tipo, "sticky": False},
        }
