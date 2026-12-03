# -*- coding: utf-8 -*-
"""Cotización y reserva temporal de puntos para el checkout web (Fase 6).

- Las reglas son las de `suplein_puntos` sin copiarlas: se arma un pedido **virtual** (`new()`,
  nada se escribe) con las mismas líneas que tendría la orden web y se usan
  `_suplein_puntos_topes` / `_suplein_puntos_resumen_canje` / `_suplein_puntos_normalizar`.
- Saldo disponible = saldo del cliente − reservas activas de **otros** carritos (las vencidas no
  cuentan aunque el cron aún no las haya marcado). El override de `_suplein_puntos_resumen_canje`
  aplica esto también a los canjes hechos en Odoo.
- Concurrencia: Odoo trabaja en REPEATABLE READ. Bloquear la fila del cliente (`FOR UPDATE`) no
  basta si nadie la modifica, así que además se incrementa una fila de bloqueo por cliente
  (`suplein.medusa.points.lock`): dos reservas simultáneas del mismo cliente chocan y la segunda
  se reintenta con los datos ya confirmados por la primera.
- Las respuestas solo llevan totales agregados: nunca costos, márgenes ni topes por producto.
"""
import logging
from datetime import timedelta

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

RESERVA_MINUTOS = 20
RESERVA_CART_UNIQUE_INDEX = "suplein_medusa_points_reservation_cart_activa_uniq"


class SupleinMedusaPointsLock(models.Model):
    _name = "suplein.medusa.points.lock"
    _description = "Bloqueo de puntos por cliente (serializa reservas y canjes web)"

    partner_id = fields.Many2one("res.partner", string="Cliente", required=True, readonly=True,
                                 ondelete="cascade")
    version = fields.Integer(string="Versión", readonly=True, default=0)

    _sql_constraints = [
        ("partner_unique", "UNIQUE(partner_id)", "Ya existe un bloqueo de puntos para este cliente."),
    ]

    @api.model
    def _bloquear(self, partner_id):
        """Bloquea al cliente y fuerza un conflicto de serialización con cualquier otra reserva o
        canje web concurrente del mismo cliente. Consultas parametrizadas (sin interpolar datos)."""
        cr = self.env.cr
        cr.execute("SELECT id FROM res_partner WHERE id = %s FOR UPDATE", (partner_id,))
        cr.execute("""
            INSERT INTO suplein_medusa_points_lock (partner_id, version, create_uid, write_uid,
                                                    create_date, write_date)
                 VALUES (%s, 1, %s, %s, (now() at time zone 'UTC'), (now() at time zone 'UTC'))
            ON CONFLICT (partner_id) DO UPDATE
                    SET version = suplein_medusa_points_lock.version + 1,
                        write_uid = EXCLUDED.write_uid, write_date = EXCLUDED.write_date
        """, (partner_id, self.env.uid, self.env.uid))
        self.env["res.partner"].browse(partner_id).invalidate_recordset(["suplein_puntos_saldo"])


class SupleinMedusaPointsReservation(models.Model):
    _name = "suplein.medusa.points.reservation"
    _description = "Reserva temporal de puntos por carrito web"
    _order = "id desc"
    _rec_name = "cart_id"

    cart_id = fields.Char(string="Carrito (Medusa)", required=True, readonly=True, index=True)
    partner_id = fields.Many2one("res.partner", string="Cliente", required=True, readonly=True, index=True,
                                 ondelete="restrict")
    company_id = fields.Many2one("res.company", string="Compañía", required=True, readonly=True,
                                 default=lambda self: self.env.company)
    points_reserved = fields.Integer(string="Puntos reservados", required=True, readonly=True)
    discount_cop = fields.Integer(string="Descuento (COP)", required=True, readonly=True)
    state = fields.Selection([("activa", "Activa"), ("consumida", "Consumida"), ("liberada", "Liberada"),
                              ("vencida", "Vencida")], string="Estado", required=True, default="activa",
                             readonly=True, index=True)
    expires_at = fields.Datetime(string="Vence", required=True, readonly=True, index=True)
    order_id = fields.Many2one("sale.order", string="Orden", readonly=True, ondelete="set null")

    _sql_constraints = [
        ("points_positivos", "CHECK(points_reserved > 0 AND discount_cop >= 0)",
         "Una reserva debe tener puntos positivos."),
    ]

    def init(self):
        super().init()
        # Un solo carrito activo por cart_id (las consumidas/liberadas/vencidas quedan de historial).
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS suplein_medusa_points_reservation_cart_activa_uniq
                ON suplein_medusa_points_reservation (cart_id) WHERE state = 'activa'
        """)

    # ------------------------------------------------------------------
    # Consultas
    # ------------------------------------------------------------------
    @api.model
    def _dominio_vigentes(self, partner_id):
        return [("partner_id", "=", partner_id), ("state", "=", "activa"),
                ("expires_at", ">", fields.Datetime.now())]

    @api.model
    def _puntos_reservados(self, partner_id, excluir_cart_id=None):
        dominio = self._dominio_vigentes(partner_id)
        if excluir_cart_id:
            dominio.append(("cart_id", "!=", excluir_cart_id))
        return sum(self.search(dominio).mapped("points_reserved"))

    @api.model
    def _cliente(self, medusa_customer_id):
        partner = self.env["res.partner"].search([("medusa_customer_id", "=", medusa_customer_id)], limit=1)
        return partner.commercial_partner_id

    @api.model
    def _resumen(self, partner, items, cart_id):
        """Saldo disponible y máximo canjeable para un carrito (pedido virtual, nada se escribe)."""
        orden = self.env["sale.order"]._suplein_medusa_pedido_virtual(partner, items)
        info = orden.with_context(suplein_cart_id=cart_id or False)._suplein_puntos_resumen_canje()
        Mov = self.env["suplein.puntos.movimiento"]
        company = self.env.company
        return {
            "points_balance": int(info["saldo"]),
            "max_redeemable_points": int(info["max_puntos"]),
            "max_discount_cop": int(Mov._puntos_a_cop(info["max_puntos"], company)),
            "cop_per_100_points": self._cop_por_100(),
            "_orden": orden,
        }

    @api.model
    def _cop_por_100(self):
        company = self.env.company
        valor = company.suplein_canje_cop * 100 / (company.suplein_canje_puntos or 100)
        return int(valor) if valor == int(valor) else valor

    @staticmethod
    def _publico(resumen):
        """Solo totales agregados: jamás costos, márgenes ni topes por línea."""
        return {k: v for k, v in resumen.items() if not k.startswith("_")}

    # ------------------------------------------------------------------
    # Endpoints (corren como el usuario técnico)
    # ------------------------------------------------------------------
    @api.model
    def _api_cotizar(self, datos):
        partner = self._cliente(datos["medusa_customer_id"])
        if not partner:
            return 200, {"ok": True, "points_balance": 0, "max_redeemable_points": 0, "max_discount_cop": 0,
                         "cop_per_100_points": self._cop_por_100()}
        resumen = self._resumen(partner, datos["items"], datos["cart_id"])
        cuerpo = dict(self._publico(resumen), ok=True)
        if datos["cart_id"]:
            actual = self.search([("cart_id", "=", datos["cart_id"])] + self._dominio_vigentes(partner.id), limit=1)
            cuerpo["reserved_for_cart"] = actual.points_reserved
        return 200, cuerpo

    @api.model
    def _api_reservar(self, datos):
        partner = self._cliente(datos["medusa_customer_id"])
        if not partner:
            return 404, {"ok": False, "error": "customer_not_found"}
        self.env["suplein.medusa.points.lock"]._bloquear(partner.id)
        cart_id, puntos = datos["cart_id"], datos["points"]
        existentes = self.search([("cart_id", "=", cart_id), ("state", "in", ("activa", "consumida"))])
        if existentes.filtered(lambda r: r.state == "consumida"):
            return 409, {"ok": False, "error": "cart_already_ordered"}
        activa = existentes.filtered(lambda r: r.state == "activa")[:1]
        if activa and activa.partner_id != partner:
            return 409, {"ok": False, "error": "cart_belongs_to_other_customer"}

        resumen = self._resumen(partner, datos["items"], cart_id)
        orden = resumen["_orden"]
        if orden._suplein_puntos_normalizar(puntos) != puntos:
            return 409, dict(self._publico(resumen), ok=False, error="points_not_normalized")
        if puntos > resumen["max_redeemable_points"]:
            return 409, dict(self._publico(resumen), ok=False, error="points_not_available")

        vals = {
            "points_reserved": puntos,
            "discount_cop": self.env["suplein.puntos.movimiento"]._puntos_a_cop(puntos, self.env.company),
            "expires_at": fields.Datetime.now() + timedelta(minutes=RESERVA_MINUTOS),
        }
        if activa:
            activa.write(vals)
        else:
            activa = self.create(dict(vals, cart_id=cart_id, partner_id=partner.id))
        return 200, {
            "ok": True, "cart_id": cart_id, "points_reserved": activa.points_reserved,
            "discount_cop": activa.discount_cop,
            "expires_at": activa.expires_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "points_balance": resumen["points_balance"] - puntos,
        }

    @api.model
    def _api_liberar(self, datos):
        dominio = [("cart_id", "=", datos["cart_id"]), ("state", "=", "activa")]
        activa = self.search(dominio, limit=1)
        if activa and datos["medusa_customer_id"] and activa.partner_id != self._cliente(datos["medusa_customer_id"]):
            return 409, {"ok": False, "error": "cart_belongs_to_other_customer"}
        if activa:
            activa.write({"state": "liberada"})
        return 200, {"ok": True, "cart_id": datos["cart_id"], "released": bool(activa)}

    # ------------------------------------------------------------------
    @api.model
    def _cron_vencer(self):
        """Cada 10 minutos: las reservas activas cuya fecha ya pasó quedan `vencida`."""
        Reserva = self.env["suplein.medusa.customer.snapshot"]._entorno_puente(self._name)
        if Reserva is None:
            return 0
        vencidas = Reserva.search([("state", "=", "activa"), ("expires_at", "<=", fields.Datetime.now())])
        if vencidas:
            vencidas.write({"state": "vencida"})
            _logger.info("Puente Medusa: %s reservas de puntos vencidas.", len(vencidas))
        return len(vencidas)
