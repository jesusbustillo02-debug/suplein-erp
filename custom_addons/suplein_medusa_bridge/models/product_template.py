# -*- coding: utf-8 -*-
"""Flag de publicación web (`suplein_publicar_web`).

Solo los productos almacenables de catálogo pueden publicarse en Medusa. Nunca se publican:
servicios (`SUPLEIN-PREMIUM-ANUAL`, envíos...), consumibles no almacenables, productos históricos
`HIST-*`, el descuento por puntos `SUPLEIN-PUNTOS-DESCUENTO` ni ítems de envío `ENVIO-*`.

El valor se calcula al crear el producto o al cambiar su tipo / almacenable / SKU; mientras tanto
un usuario puede desmarcarlo a mano (p. ej. un producto descontinuado). Nunca puede marcarse en un
producto no elegible (restricción).
"""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)

SKU_PREFIJOS_EXCLUIDOS = ("HIST-", "ENVIO-")
SKUS_EXCLUIDOS = frozenset({"SUPLEIN-PUNTOS-DESCUENTO", "SUPLEIN-PREMIUM-ANUAL"})


def sku_excluido_web(code):
    return bool(code) and (code in SKUS_EXCLUIDOS or code.startswith(SKU_PREFIJOS_EXCLUIDOS))


class ProductTemplate(models.Model):
    _inherit = "product.template"

    suplein_publicar_web = fields.Boolean(
        string="Publicar en tienda web",
        compute="_compute_suplein_publicar_web", store=True, readonly=False, index=True,
        help="Si está marcado, el stock disponible (todas las bodegas internas) y el precio base se sincronizan "
             "con la tienda web (Medusa). Nunca aplica a servicios, productos HIST-*, el descuento por "
             "puntos ni ítems de envío.")

    def _suplein_es_elegible_web(self):
        self.ensure_one()
        if self.type != "consu" or not self.is_storable:
            return False
        variantes = self.with_context(active_test=False).product_variant_ids
        codigos = variantes.mapped("default_code") or [self.default_code]
        return not any(sku_excluido_web(c) for c in codigos)

    @api.depends("type", "is_storable", "product_variant_ids.default_code")
    def _compute_suplein_publicar_web(self):
        for template in self:
            template.suplein_publicar_web = template._suplein_es_elegible_web()

    @api.constrains("suplein_publicar_web", "type", "is_storable")
    def _check_suplein_publicar_web(self):
        for template in self:
            if template.suplein_publicar_web and not template._suplein_es_elegible_web():
                raise ValidationError(_(
                    "«%(name)s» no puede publicarse en la tienda web: solo aplica a productos almacenables "
                    "de catálogo (nunca servicios, HIST-*, SUPLEIN-PUNTOS-DESCUENTO ni ítems de envío).",
                    name=template.display_name))

    @api.model
    def _suplein_inicializar_publicar_web(self):
        """Fija el estado inicial del flag (instalación / migración). Solo escribe `suplein_publicar_web`:
        nunca precios, stock ni otros campos. Idempotente."""
        templates = self.with_context(active_test=False).search([])
        a_marcar = templates.filtered(lambda t: t._suplein_es_elegible_web() and not t.suplein_publicar_web)
        a_desmarcar = templates.filtered(lambda t: not t._suplein_es_elegible_web() and t.suplein_publicar_web)
        if a_marcar:
            a_marcar.write({"suplein_publicar_web": True})
        if a_desmarcar:
            a_desmarcar.write({"suplein_publicar_web": False})
        publicados = templates.filtered("suplein_publicar_web")
        _logger.info("Puente Medusa: publicar_web inicial: %s plantillas publicables de %s "
                     "(%s marcadas, %s desmarcadas).", len(publicados), len(templates),
                     len(a_marcar), len(a_desmarcar))
        return {"total": len(templates), "publicables": len(publicados),
                "marcadas": len(a_marcar), "desmarcadas": len(a_desmarcar)}
