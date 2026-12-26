# -*- coding: utf-8 -*-
"""Foto del catálogo publicado en Medusa y detección incremental de cambios (Fase 2).

Por SKU guarda el último stock disponible y el precio base (COP entero) que se encolaron hacia Medusa.
`_sincronizar_catalogo` compara el estado actual de los productos con `suplein_publicar_web` contra
esta foto y encola en `suplein.medusa.outbox` **solo** los SKUs cuyo stock, precio o publicación cambió.

Reglas (CLAUDE.md §3.1):
- Stock = Σ(`quantity` − `reserved_quantity`) de los quants en **todas** las ubicaciones internas
  (`usage = 'internal'`) de todas las bodegas activas de la compañía (BQ, RM...). Se resta el stock de
  seguridad de la compañía y, si aplica, las unidades libres de lotes vencidos. Nunca se publica un
  número negativo.
- Alcance: productos activos y vendibles (`sale_ok`) con SKU y `suplein_publicar_web` (marcado por
  defecto en todo producto almacenable; excluye servicios, HIST-*, el descuento por puntos y envíos).
- Precio = `list_price + price_extra` (precio final al público, COP entero). Nunca se suma IVA.
- Promoción: propia por variante (`product.product`: `suplein_promo_price`, `suplein_promo_start_date`,
  `suplein_promo_end_date`). Vigente solo si `0 < promo < lst_price`, `(not start or now >= start)` y
  `(not end or now < end)`. Si está programada o vencida publica `promo_price_cop: null` y
  `promo_ends_at: null`. El cron detecta automáticamente tanto el inicio como el vencimiento.
- Solo lee stock: jamás escribe en `stock.quant`, movimientos ni ventas.
- Todo se ejecuta como el usuario técnico del puente (`with_user`), nunca con `sudo()`.
"""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import AccessError
from odoo.tools import float_round

_logger = logging.getLogger(__name__)

EVENT_TYPE_CATALOGO = "catalog.sku.updated"
BRIDGE_USER_XMLID = "suplein_medusa_bridge.user_medusa_bridge"
# Valor de `location` en el payload: el disponible suma todas las ubicaciones internas activas.
ALCANCE_STOCK = "all_internal"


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
    promo_publicada = fields.Integer(string="Promoción publicada (COP)", readonly=True,
                                     help="Precio en promoción publicado; 0 = sin promoción vigente al encolar.")
    promo_fin_publicada = fields.Datetime(string="Promoción publicada hasta", readonly=True)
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
    def _ubicaciones_stock_web(self, company=None):
        """Ubicaciones internas (`usage = 'internal'`) de las bodegas activas de la compañía.

        Incluye las ubicaciones internas archivadas de esas bodegas (p. ej. Entrada/Salida de rutas
        en varios pasos): si guardan unidades, esas unidades existen físicamente."""
        company = company or self.env.company
        bodegas = self.env["stock.warehouse"].search([("company_id", "=", company.id)])
        if not bodegas:
            return self.env["stock.location"]
        return self.env["stock.location"].with_context(active_test=False).search([
            ("usage", "=", "internal"), ("warehouse_id", "in", bodegas.ids)])

    @api.model
    def _vencido_libre_por_producto(self, products, ubicaciones):
        """Unidades libres (no reservadas) en lotes vencidos dentro de las ubicaciones.

        Depende de `stock.lot.estado_vencimiento` (módulo `suplein_vencimientos`). Los lotes `sin_fecha`
        y vigentes nunca se descuentan. Si el campo no existe, no descuenta nada.
        """
        if not products or "estado_vencimiento" not in self.env["stock.lot"]._fields:
            return {}
        quants = self.env["stock.quant"].search([
            ("product_id", "in", products.ids),
            ("location_id", "in", ubicaciones.ids),
            ("lot_id.estado_vencimiento", "=", "vencido"),
        ])
        res = {}
        for quant in quants:
            libre = max(0.0, quant.quantity - quant.reserved_quantity)
            res[quant.product_id.id] = res.get(quant.product_id.id, 0.0) + libre
        return res

    @api.model
    def _calcular_disponible_web(self, products, company=None, ubicaciones=None):
        """Disponible web por producto: Σ(quantity − reserved_quantity) en todas las ubicaciones
        internas de las bodegas activas − vencidos libres − stock de seguridad, mínimo 0.

        Lee los quants directamente (sin `free_qty`), así ningún contexto heredado (`warehouse_id`,
        `location`, `lot_id`...) puede reducir el alcance.

        :returns: dict {product_id: int >= 0}
        """
        company = company or self.env.company
        if not products:
            return {}
        if ubicaciones is None:
            ubicaciones = self._ubicaciones_stock_web(company)
        libres, vencidos = {}, {}
        if ubicaciones:
            quants = self.env["stock.quant"].search([
                ("product_id", "in", products.ids), ("location_id", "in", ubicaciones.ids)])
            for quant in quants:
                libres[quant.product_id.id] = (libres.get(quant.product_id.id, 0.0)
                                               + quant.quantity - quant.reserved_quantity)
            if company.suplein_medusa_excluir_vencidos:
                vencidos = self._vencido_libre_por_producto(products, ubicaciones)
        seguridad = max(0, company.suplein_medusa_stock_seguridad)
        res = {}
        for product in products:
            qty = libres.get(product.id, 0.0) - vencidos.get(product.id, 0.0) - seguridad
            res[product.id] = max(0, int(float_round(qty, precision_digits=0, rounding_method="DOWN")))
        return res

    @api.model
    def _precio_base(self, product):
        """Precio base regular publicado (precio final al público, COP entero; nunca suma IVA)."""
        return int(float_round(product.list_price + product.price_extra, precision_digits=0))

    @api.model
    def _promo_vigente(self, product, now=None):
        """Promoción vigente de la variante: (precio COP entero, vence UTC naive o False); (0, False) si
        no hay, está programada (`start > now`) o ya venció (`end <= now`). `list_price` y
        `suplein_variant_price` nunca se alteran."""
        if not product._suplein_promo_vigente(now):
            return 0, False
        precio = int(float_round(product.suplein_promo_price, precision_digits=0))
        regular = self._precio_base(product)
        if precio <= 0 or precio >= regular:
            return 0, False
        fin = product.suplein_promo_end_date
        return precio, (fin.replace(microsecond=0) if fin else False)

    # ------------------------------------------------------------------
    # Detección de cambios y encolado
    # ------------------------------------------------------------------
    @api.model
    def _sincronizar_catalogo(self, product_ids=None, forzar=False):
        """Compara productos publicables con la foto y encola solo los SKUs que cambiaron.

        :param product_ids: limita el análisis a estos productos (y a sus fotos); None = catálogo completo.
        :param forzar: encola una revisión nueva de cada SKU publicable aunque no haya cambiado
            (republicación completa desde el botón manual).
        :returns: dict de estadísticas.
        """
        company = self.env.company
        ubicaciones = self._ubicaciones_stock_web(company)
        if not ubicaciones:
            _logger.warning("Puente Medusa: la compañía no tiene bodegas activas con ubicaciones "
                            "internas; sincronización de catálogo omitida.")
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

        activos = candidatos.filtered(lambda p: p.active and p.product_tmpl_id.active and p.sale_ok)
        publicables = activos.filtered("default_code")
        sin_sku = activos - publicables
        if sin_sku:
            _logger.warning("Puente Medusa: %s productos publicables sin SKU (ids %s) no se sincronizan.",
                            len(sin_sku), sin_sku.ids[:20])

        disponibles = self._calcular_disponible_web(publicables, company, ubicaciones)
        ahora = fields.Datetime.now()
        deseado = {p.default_code: (p, disponibles[p.id], self._precio_base(p),
                                    self._promo_vigente(p, ahora)) for p in publicables}
        por_sku = {f.sku: f for f in fotos}

        stats = {"omitido": False, "evaluados": len(deseado), "encolados": 0, "sin_cambio": 0,
                 "retirados": 0, "sin_sku": len(sin_sku)}
        for sku in sorted(deseado):
            product, stock, precio, (promo, promo_fin) = deseado[sku]
            foto = por_sku.get(sku)
            if (not forzar and foto and foto.publicado and foto.stock_publicado == stock
                    and foto.precio_publicado == precio and foto.product_id == product
                    and foto.promo_publicada == promo
                    and (foto.promo_fin_publicada or False) == promo_fin):
                stats["sin_cambio"] += 1
                continue
            self._encolar_cambio(foto, sku, product, company, True, stock, precio, promo, promo_fin)
            stats["encolados"] += 1
        for sku in sorted(set(por_sku) - set(deseado)):
            foto = por_sku[sku]
            if foto.publicado:
                # Despublicado, archivado, no vendible o SKU renombrado: Medusa lo retira (disponible 0).
                self._encolar_cambio(foto, sku, foto.product_id, company, False, 0,
                                     foto.precio_publicado)
                stats["encolados"] += 1
                stats["retirados"] += 1
        if stats["encolados"]:
            _logger.info("Puente Medusa: catálogo, %s SKUs encolados (%s retirados), %s sin cambio.",
                         stats["encolados"], stats["retirados"], stats["sin_cambio"])
        return stats

    @api.model
    def _encolar_cambio(self, foto, sku, product, company, publicado, stock, precio,
                       promo=0, promo_fin=False):
        revision = (foto.revision if foto else 0) + 1
        payload = {
            "sku": sku,
            "publish": publicado,
            "available": stock,
            # `price` se conserva por compatibilidad; `price_cop` es el nombre explícito (list_price).
            "price": precio,
            "price_cop": precio,
            # Promoción vigente (entero COP) o null; `price_cop` sigue siendo el precio regular.
            "promo_price_cop": promo or None,
            "promo_ends_at": (promo_fin.strftime("%Y-%m-%dT%H:%M:%SZ")
                              if promo and promo_fin else None),
            "currency": "COP",
            "location": ALCANCE_STOCK,
            "revision": revision,
        }
        dedupe_key = "catalog:%s:r%s:s%s:p%s%s:%s" % (
            sku, revision, stock, precio, ":q%s" % promo if promo else "",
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
            "promo_publicada": promo or 0,
            "promo_fin_publicada": promo_fin or False,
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
    def _cron_sincronizar_catalogo(self, forzar=False):
        """Cron periódico (incremental) o republicación completa (`forzar`), como usuario técnico."""
        Snapshot = self._entorno_puente()
        if Snapshot is None:
            _logger.warning("Puente Medusa: falta el usuario técnico; sincronización de catálogo omitida.")
            return {"omitido": True, "encolados": 0}
        return Snapshot._sincronizar_catalogo(forzar=forzar)

    @api.model
    def _sincronizar_desde_inventario(self, product_ids):
        """Disparo tras validar un movimiento en una ubicación interna. Nunca bloquea la operación de bodega: ante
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
        """Botón «Sincronizar catálogo/stock a outbox» (solo administradores): republica **todos**
        los SKUs vendibles publicables con su `price_cop` y su `available` total, cambien o no."""
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Solo un administrador puede forzar la sincronización del catálogo."))
        stats = self._cron_sincronizar_catalogo(forzar=True)
        if stats.get("omitido"):
            mensaje, tipo = _("Sincronización omitida: no hay bodegas activas o falta el usuario técnico."), "warning"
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
