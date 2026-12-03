# -*- coding: utf-8 -*-
import logging

import pytz

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

# Zona horaria del negocio (Barranquilla / Soledad) cuando el usuario no tiene una propia,
# p. ej. el usuario del cron.
SUPLEIN_TZ = "America/Bogota"

ESTADOS_VENCIMIENTO = [
    ("sin_fecha", "Sin fecha de vencimiento"),
    ("vigente", "Vigente"),
    ("alerta_60d", "Alerta 60 días"),
    ("alerta_30d", "Alerta 30 días"),
    ("alerta_15d", "Alerta 15 días"),
    ("vencido", "Vencido"),
]
ESTADOS_PROXIMOS = ("alerta_60d", "alerta_30d", "alerta_15d")


class StockLot(models.Model):
    _inherit = "stock.lot"

    dias_restantes = fields.Integer(
        string="Días restantes", compute="_compute_suplein_vencimiento", store=True,
        help="Días calendario (hora de Colombia) entre hoy y la fecha de vencimiento. "
             "Negativo si ya venció. Se recalcula a diario. Sin significado si el lote no tiene fecha.")
    estado_vencimiento = fields.Selection(
        ESTADOS_VENCIMIENTO, string="Estado de vencimiento",
        compute="_compute_suplein_vencimiento", store=True, index=True,
        help="Clasificación según los umbrales de la compañía. Un lote sin fecha de vencimiento "
             "queda como 'Sin fecha' (ni vigente ni vencido).")

    # ------------------------------------------------------------------ helpers
    def _suplein_tz(self):
        return pytz.timezone(self.env.context.get("tz") or self.env.user.tz or SUPLEIN_TZ)

    def _suplein_hoy(self):
        """Fecha local de hoy en la zona horaria del negocio."""
        return fields.Datetime.now().replace(tzinfo=pytz.utc).astimezone(self._suplein_tz()).date()

    def _suplein_fecha_local(self, dt):
        """Convierte un Datetime UTC (naive, como lo guarda Odoo) a la fecha local."""
        return pytz.utc.localize(dt).astimezone(self._suplein_tz()).date()

    @api.model
    def _suplein_clasificar(self, dias, company):
        """Clasifica unos días restantes según los umbrales de ``company``.

        dias <= 0            -> vencido (vence hoy o ya venció: no se vende)
        0 < dias <= crítica  -> alerta_15d
        crítica < dias <= media      -> alerta_30d
        media < dias <= preventiva   -> alerta_60d
        dias > preventiva    -> vigente
        """
        if dias <= 0:
            return "vencido"
        if dias <= company.suplein_venc_umbral_15:
            return "alerta_15d"
        if dias <= company.suplein_venc_umbral_30:
            return "alerta_30d"
        if dias <= company.suplein_venc_umbral_60:
            return "alerta_60d"
        return "vigente"

    # ------------------------------------------------------------------ compute
    @api.depends("expiration_date", "company_id",
                 "company_id.suplein_venc_umbral_60", "company_id.suplein_venc_umbral_30",
                 "company_id.suplein_venc_umbral_15")
    def _compute_suplein_vencimiento(self):
        hoy = self._suplein_hoy()
        for lot in self:
            if not lot.expiration_date:
                lot.dias_restantes = 0
                lot.estado_vencimiento = "sin_fecha"
                continue
            dias = (lot._suplein_fecha_local(lot.expiration_date) - hoy).days
            lot.dias_restantes = dias
            lot.estado_vencimiento = self._suplein_clasificar(dias, lot.company_id or self.env.company)

    # ------------------------------------------------------------------ cron
    @api.model
    def _cron_suplein_recalcular_vencimientos(self):
        """Recalcula a diario ``dias_restantes`` y ``estado_vencimiento``.

        Solo escribe esos dos campos calculados de stock.lot: no toca cantidades (stock.quant),
        movimientos, ventas ni fechas de vencimiento.
        """
        fnames = ["dias_restantes", "estado_vencimiento"]
        lots = self.with_context(active_test=False).search([("expiration_date", "!=", False)])
        for fname in fnames:
            self.env.add_to_compute(self._fields[fname], lots)
        lots._recompute_recordset(fnames)
        lots.flush_recordset(fnames)
        _logger.info("SUPLEIN vencimientos: %s lotes con fecha recalculados", len(lots))
        return True
