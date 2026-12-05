# -*- coding: utf-8 -*-
"""Seguimiento de recompra de suplementos.

Regla de consumo: 1 servicio = 1 día.
    dias_consumo_estimados = round(unidades_compradas × número_de_servicios) + servicios_arrastrados

Los seguimientos se crean automáticamente al confirmar una venta (`sale.order.action_confirm`)
y, de forma manual o por cron, con "Sincronizar desde ventas" (solo compras aún vigentes).
Ambos caminos solo LEEN ventas (ORM, permisos del usuario, sin sudo) y crean registros de este
modelo; nunca escriben en sale.order, sale.order.line, res.partner, product.* ni stock.

Arrastre de servicios: cada seguimiento se enlaza con la compra anterior del mismo cliente y
producto. Si el día de la nueva compra a la anterior aún le quedaban servicios
(servicios_totales − días transcurridos > 0), se suman a la nueva compra.

Alertas escalonadas (listas para automatizar WhatsApp/SMS): aviso a 15, 7 y 0 días del fin
estimado, con flags `aviso_XX_enviado` para registrar cada envío.
"""
import logging
from collections import defaultdict
from datetime import timedelta

from odoo import api, fields, models
from odoo.modules import module as odoo_module
from odoo.exceptions import UserError

from .labsmobile_service import MAX_LEN as SMS_MAX_LEN

_logger = logging.getLogger(__name__)

ESTADOS_ABIERTOS = ("pendiente", "por_vencer")
DIAS_POR_VENCER = 15
HITOS_AVISO = ("15d", "7d", "0d")
ESTADOS_CERRADOS = ("recompra_realizada", "descartado")
# El aviso "se acaba hoy" se sigue enviando hasta 3 días tarde (p. ej. si el cron no corrió);
# a un cliente agotado hace más tiempo no se le escribe "hoy se acaba".
AVISO_0D_DIAS_GRACIA = 3
SMS_PLANTILLAS = {
    "15d": "Hola{nombre}! Tu {producto} ({servicios} servicios) se acaba en {dias}. "
           "Pide tu recompra a SUPLEIN y no pares tu progreso.",
    "7d": "Hola{nombre}! Te quedan {dias} de {producto} ({servicios} servicios). "
          "Asegura hoy tu recompra con SUPLEIN.",
    "0d": "Hola{nombre}! Hoy se acaba tu {producto} ({servicios} servicios). "
          "Escribenos y te lo reponemos con SUPLEIN.",
}


class SupleinReventaSeguimiento(models.Model):
    _name = "suplein.reventa.seguimiento"
    _description = "Seguimiento de reventa SUPLEIN"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "fecha_fin_estimada asc, id desc"

    partner_id = fields.Many2one("res.partner", string="Cliente", required=True, index=True,
                                 tracking=True, ondelete="restrict")
    product_id = fields.Many2one("product.product", string="Producto", required=True, index=True,
                                 ondelete="restrict")
    sale_order_id = fields.Many2one("sale.order", string="Orden de venta", index=True,
                                    ondelete="set null", readonly=True)
    sale_order_line_id = fields.Many2one("sale.order.line", string="Línea de venta", index=True,
                                         ondelete="set null", readonly=True, copy=False)
    company_id = fields.Many2one("res.company", string="Compañía", required=True,
                                 default=lambda self: self.env.company)
    user_id = fields.Many2one("res.users", string="Responsable", tracking=True,
                              default=lambda self: self.env.user)
    fecha_compra = fields.Date(string="Fecha de compra", required=True,
                               default=fields.Date.context_today)
    unidades_compradas = fields.Float(string="Unidades compradas", default=1.0,
                                      digits="Product Unit of Measure")

    servicios_por_unidad = fields.Integer(related="product_id.suplein_servings_effective",
                                          string="Número de servicios",
                                          help="Servicios por unidad (casilla «Número de "
                                               "servicios» del producto o de su variante) "
                                               "usados para calcular este seguimiento.")

    # Compra anterior del mismo cliente y producto (por fecha_compra, id). La mantiene
    # _enlazar_compras_previas() al crear, modificar o borrar seguimientos.
    seguimiento_anterior_id = fields.Many2one(
        "suplein.reventa.seguimiento", string="Compra anterior", index=True, readonly=True,
        ondelete="set null", copy=False)
    servicios_comprados = fields.Integer(
        string="Servicios comprados", compute="_compute_fechas", store=True, recursive=True,
        help="round(unidades compradas × número de servicios).")
    servicios_arrastrados = fields.Integer(
        string="Servicios restantes de la compra anterior", compute="_compute_fechas", store=True,
        recursive=True,
        help="Servicios que aún le quedaban al cliente de su compra anterior en la fecha de esta "
             "compra (0 si ya se le había acabado).")
    servicios_totales = fields.Integer(
        string="Servicios disponibles", compute="_compute_fechas", store=True, recursive=True,
        help="Servicios comprados + servicios restantes de la compra anterior.")
    dias_consumo_estimados = fields.Integer(
        string="Días de consumo estimados", compute="_compute_fechas", store=True, recursive=True,
        help="1 servicio = 1 día.")
    fecha_fin_estimada = fields.Date(string="Fin estimado", compute="_compute_fechas", store=True,
                                     recursive=True, index=True)
    fecha_aviso_15d = fields.Date(string="Aviso 15 días", compute="_compute_fechas", store=True,
                                  recursive=True, help="Fin estimado − 15 días.")
    fecha_aviso_7d = fields.Date(string="Aviso 7 días", compute="_compute_fechas", store=True,
                                 recursive=True, help="Fin estimado − 7 días.")
    fecha_aviso_0d = fields.Date(string="Aviso 0 días", compute="_compute_fechas", store=True,
                                 recursive=True, help="Día en que se acaba el producto.")

    # Dependen de "hoy": se guardan para poder filtrar y el cron diario los recalcula.
    dias_restantes = fields.Integer(
        string="Días restantes", compute="_compute_alerta", store=True,
        help="Días hasta el fin estimado respecto a hoy (negativo = ya se agotó).")
    alerta_reventa = fields.Selection([
        ("sin_alerta", "En consumo (> 15 días)"),
        ("aviso_15d", "Aviso 15 días (8–15 días)"),
        ("aviso_7d", "Aviso 7 días (1–7 días)"),
        ("aviso_0d", "Aviso 0 días (Se acaba hoy)"),
        ("agotado", "Producto agotado (< 0 días)"),
    ], string="Alerta de reventa", compute="_compute_alerta", store=True, index=True,
        help="Solo en seguimientos abiertos (pendiente / por vencer).")
    aviso_15d_enviado = fields.Boolean(string="Aviso 15 días enviado", copy=False, tracking=True)
    aviso_7d_enviado = fields.Boolean(string="Aviso 7 días enviado", copy=False, tracking=True)
    aviso_0d_enviado = fields.Boolean(string="Aviso 0 días enviado", copy=False, tracking=True)
    aviso_sms_pendiente = fields.Selection(
        [("15d", "Aviso 15 días"), ("7d", "Aviso 7 días"), ("0d", "Aviso 0 días")],
        string="SMS pendiente", compute="_compute_aviso_sms_pendiente",
        help="Aviso que el cron enviaría hoy por SMS (el hito más avanzado alcanzado y no enviado).")

    estado = fields.Selection([
        ("pendiente", "Pendiente"),
        ("por_vencer", "Por vencer"),
        ("contactado", "Contactado"),
        ("recompra_realizada", "Recompra realizada"),
        ("descartado", "Descartado"),
    ], string="Estado", default="pendiente", required=True, tracking=True, index=True)
    notas = fields.Text(string="Notas")

    _sql_constraints = [
        ("sale_order_line_unique", "unique(sale_order_line_id)",
         "Ya existe un seguimiento para esta línea de venta."),
    ]

    @api.depends("partner_id", "product_id", "fecha_compra")
    def _compute_display_name(self):
        for rec in self:
            rec.display_name = " / ".join(filter(None, [
                rec.partner_id.display_name, rec.product_id.default_code or rec.product_id.name]))

    @api.depends("fecha_compra", "unidades_compradas", "product_id.suplein_servings_per_unit_variant",
                 "product_id.product_tmpl_id.suplein_servings_per_unit", "product_id.type",
                 "seguimiento_anterior_id", "seguimiento_anterior_id.fecha_compra",
                 "seguimiento_anterior_id.servicios_totales")
    def _compute_fechas(self):
        for rec in self:
            comprados = int(round((rec.unidades_compradas or 0.0)
                                  * (rec.product_id.suplein_servings_effective or 0)))
            arrastrados = 0
            anterior = rec.seguimiento_anterior_id
            if anterior and anterior.fecha_compra and rec.fecha_compra:
                # Lo que quedaba de la compra anterior (con su propio arrastre) el día de esta compra.
                dias_transcurridos = max(0, (rec.fecha_compra - anterior.fecha_compra).days)
                arrastrados = max(0, anterior.servicios_totales - dias_transcurridos)
            dias = max(0, comprados) + arrastrados
            rec.servicios_comprados = comprados
            rec.servicios_arrastrados = arrastrados
            rec.servicios_totales = dias
            rec.dias_consumo_estimados = dias
            if rec.fecha_compra:
                fin = rec.fecha_compra + timedelta(days=dias)
                rec.fecha_fin_estimada = rec.fecha_aviso_0d = fin
                rec.fecha_aviso_15d = fin - timedelta(days=15)
                rec.fecha_aviso_7d = fin - timedelta(days=7)
            else:
                rec.fecha_fin_estimada = rec.fecha_aviso_0d = False
                rec.fecha_aviso_15d = rec.fecha_aviso_7d = False

    @api.model
    def _alerta_para(self, dias):
        if dias < 0:
            return "agotado"
        if dias == 0:
            return "aviso_0d"
        if dias <= 7:
            return "aviso_7d"
        if dias <= 15:
            return "aviso_15d"
        return "sin_alerta"

    @api.depends("fecha_fin_estimada", "estado")
    def _compute_alerta(self):
        hoy = fields.Date.context_today(self)
        for rec in self:
            dias = (rec.fecha_fin_estimada - hoy).days if rec.fecha_fin_estimada else 0
            rec.dias_restantes = dias
            rec.alerta_reventa = (self._alerta_para(dias)
                                  if rec.estado in ESTADOS_ABIERTOS and rec.fecha_fin_estimada
                                  else False)

    def _refrescar_alertas(self):
        """Recalcula los campos que dependen de la fecha de hoy (dias_restantes, alerta_reventa)."""
        for fname in ("dias_restantes", "alerta_reventa"):
            self.env.add_to_compute(self._fields[fname], self)
        self.flush_recordset(["dias_restantes", "alerta_reventa"])

    # ------------------------------------------------------------------
    # Cadena de compras (cliente + producto)
    # ------------------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records._enlazar_compras_previas()
        return records

    def write(self, vals):
        claves = {"partner_id", "product_id", "fecha_compra"}
        pares_previos = self._pares() if claves & set(vals) else set()
        res = super().write(vals)
        if pares_previos:
            self._enlazar_compras_previas(pares_previos | self._pares())
        return res

    def unlink(self):
        pares = self._pares()
        res = super().unlink()
        self._enlazar_compras_previas(pares)
        return res

    def _pares(self):
        return {(r.partner_id.id, r.product_id.id) for r in self if r.partner_id and r.product_id}

    @api.model
    def _enlazar_compras_previas(self, pares=None):
        """Enlaza cada seguimiento con la compra inmediatamente anterior del mismo cliente y
        producto (orden fecha_compra, id). Solo escribe cuando el enlace cambia (idempotente)."""
        pares = self._pares() if pares is None else pares
        if not pares:
            return 0
        todos = self.search([("partner_id", "in", list({p for p, _ in pares})),
                             ("product_id", "in", list({q for _, q in pares}))],
                            order="fecha_compra asc, id asc")
        anterior, cambios = {}, 0
        for rec in todos:
            clave = (rec.partner_id.id, rec.product_id.id)
            if clave not in pares:
                continue
            previo = anterior.get(clave, self.browse())
            if rec.seguimiento_anterior_id != previo:
                rec.seguimiento_anterior_id = previo
                cambios += 1
            anterior[clave] = rec
        return cambios

    # ------------------------------------------------------------------
    # Acciones de estado y de avisos
    # ------------------------------------------------------------------
    def action_marcar_contactado(self):
        self.filtered(lambda r: r.estado in ESTADOS_ABIERTOS).write({"estado": "contactado"})
        return True

    def action_marcar_recompra(self):
        self.filtered(lambda r: r.estado != "recompra_realizada").write({"estado": "recompra_realizada"})
        return True

    def action_descartar(self):
        self.write({"estado": "descartado"})
        return True

    def action_reabrir(self):
        self.write({"estado": "pendiente"})
        self._update_estados()
        return True

    def action_marcar_aviso_enviado(self, hito):
        """Registra el envío de un aviso ('15d', '7d' o '0d'). Pensado para que la futura
        automatización de WhatsApp/SMS lo llame tras cada envío correcto."""
        if hito not in HITOS_AVISO:
            raise UserError("Hito de aviso no válido: %s (use 15d, 7d o 0d)." % hito)
        self.write({"aviso_%s_enviado" % hito: True})
        return True

    def action_marcar_aviso_15d_enviado(self):
        return self.action_marcar_aviso_enviado("15d")

    def action_marcar_aviso_7d_enviado(self):
        return self.action_marcar_aviso_enviado("7d")

    def action_marcar_aviso_0d_enviado(self):
        return self.action_marcar_aviso_enviado("0d")

    def _update_estados(self):
        """pendiente -> por_vencer cuando dias_restantes <= 15 (incluye los ya agotados, que
        siguen abiertos hasta contactarlos); por_vencer -> pendiente si vuelve a > 15."""
        hoy = fields.Date.context_today(self)
        abiertos = self.filtered(lambda r: r.estado in ESTADOS_ABIERTOS and r.fecha_fin_estimada)
        vencen = abiertos.filtered(lambda r: (r.fecha_fin_estimada - hoy).days <= DIAS_POR_VENCER)
        vencen.filtered(lambda r: r.estado == "pendiente").write({"estado": "por_vencer"})
        (abiertos - vencen).filtered(lambda r: r.estado == "por_vencer").write({"estado": "pendiente"})
        return len(vencen)

    # ------------------------------------------------------------------
    # Registro desde ventas (idempotente, solo lectura de ventas)
    # ------------------------------------------------------------------
    @api.model
    def _sale_lines_domain(self):
        return [
            ("order_id.state", "=", "sale"),
            ("order_id.company_id", "=", self.env.company.id),
            ("display_type", "=", False),
            ("product_id", "!=", False),
            ("product_uom_qty", ">", 0),
        ]

    @api.model
    def _fecha_linea(self, line):
        return fields.Date.context_today(self, line.order_id.date_order)

    @api.model
    def _clave_linea(self, line):
        return (line.order_id.partner_id.commercial_partner_id.id, line.product_id.id)

    @api.model
    def _lineas_a_importar(self, pares=None, forzar=None):
        """Simula la cadena de compras por cliente y producto (1 servicio = 1 día, con arrastre)
        y devuelve las líneas confirmadas a registrar: las de cada tramo continuo de consumo
        que sigue vigente hoy (fin >= hoy) o que contiene una línea de `forzar`. Así se ignoran
        las compras históricas ya agotadas sin perder el arrastre de las que alimentan la vigente.
        """
        forzar = forzar or self.env["sale.order.line"]
        domain = self._sale_lines_domain()
        if pares is not None:
            if not pares:
                return self.env["sale.order.line"]
            domain += [("order_id.partner_id.commercial_partner_id", "in", list({p for p, _ in pares})),
                       ("product_id", "in", list({q for _, q in pares}))]
        lines = self.env["sale.order.line"].search(domain).filtered(
            lambda l: l.product_id.suplein_servings_effective > 0)
        grupos = defaultdict(list)
        for line in lines:
            clave = self._clave_linea(line)
            if pares is None or clave in pares:
                grupos[clave].append(line)

        hoy = fields.Date.context_today(self)
        resultado = self.env["sale.order.line"]
        for grupo in grupos.values():
            grupo.sort(key=lambda l: (self._fecha_linea(l), l.id))
            tramos, tramo, fin = [], [], None
            for line in grupo:
                fecha = self._fecha_linea(line)
                arrastre = max(0, (fin - fecha).days) if fin else 0
                if tramo and not arrastre:
                    tramos.append((tramo, fin))
                    tramo = []
                servicios = int(round(line.product_uom_qty * line.product_id.suplein_servings_effective))
                fin = fecha + timedelta(days=servicios + arrastre)
                tramo.append(line)
            if tramo:
                tramos.append((tramo, fin))
            for tramo, fin_tramo in tramos:
                if fin_tramo >= hoy or any(l in forzar for l in tramo):
                    resultado |= self.env["sale.order.line"].concat(*tramo)
        return resultado

    @api.model
    def _crear_desde_lineas(self, lines):
        """Crea un seguimiento por línea que aún no lo tenga (nunca duplica por línea)."""
        ya = set(self.search([("sale_order_line_id", "in", lines.ids)]).sale_order_line_id.ids)
        vals_list = []
        for line in lines.sorted(lambda l: (self._fecha_linea(l), l.id)):
            if line.id in ya:
                continue
            order = line.order_id
            vals_list.append({
                "partner_id": order.partner_id.commercial_partner_id.id,
                "product_id": line.product_id.id,
                "sale_order_id": order.id,
                "sale_order_line_id": line.id,
                "company_id": order.company_id.id,
                "user_id": order.user_id.id or self.env.user.id,
                "fecha_compra": self._fecha_linea(line),
                "unidades_compradas": line.product_uom_qty,
            })
        return self.create(vals_list) if vals_list else self.browse()

    @api.model
    def _registrar_desde_ordenes(self, orders):
        """Llamado al confirmar ventas: registra sus líneas con servicios > 0 (y las compras
        vigentes previas del mismo cliente/producto que aportan arrastre)."""
        if not self.has_access("create"):
            _logger.info("suplein_reventa: el usuario %s no puede crear seguimientos; la "
                         "venta puede importarse luego con Sincronizar desde ventas.", self.env.uid)
            return self.browse()
        lines = orders.order_line.filtered(
            lambda l: not l.display_type and l.product_id and l.product_uom_qty > 0
            and l.product_id.suplein_servings_effective > 0 and l.order_id.state == "sale")
        if not lines:
            return self.browse()
        pares = {self._clave_linea(l) for l in lines}
        nuevos = self._crear_desde_lineas(self._lineas_a_importar(pares, forzar=lines))
        self._post_registro()
        return nuevos

    @api.model
    def _actualizar_fecha_desde_ordenes(self, orders):
        """Alinea fecha_compra con la fecha del pedido (date_order) de cada seguimiento."""
        if not orders.ids or not self.has_access("write"):
            return 0
        segs = self.search([("sale_order_id", "in", orders.ids)])
        cambiados = self.browse()
        for seg in segs:
            fecha = fields.Date.context_today(self, seg.sale_order_id.date_order)
            if seg.fecha_compra != fecha:
                seg.fecha_compra = fecha
                cambiados |= seg
        if cambiados:
            self._post_registro()
        return len(cambiados)

    @api.model
    def _post_registro(self):
        recompras = self._detect_recompras()
        abiertos = self.search([("estado", "in", ESTADOS_ABIERTOS)])
        abiertos._update_estados()
        abiertos._refrescar_alertas()
        return recompras

    @api.model
    def action_sync_from_sales(self):
        """Botón: el cliente web ejecuta como acción lo que devuelve, así que se responde
        con una notificación (un dict de conteos provocaría un error en la interfaz)."""
        res = self._sync_from_sales()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "Seguimientos sincronizados",
                "message": "%(creados)s nuevos (solo compras vigentes), %(existentes)s ya "
                           "existentes, %(recompras)s recompras detectadas." % res,
                "type": "success",
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }

    @api.model
    def _sync_from_sales(self):
        """Importa solo compras con servicios vigentes hoy (fin estimado >= hoy)."""
        lines = self._lineas_a_importar()
        existentes = self.search_count([("sale_order_line_id", "in", lines.ids)])
        nuevos = self._crear_desde_lineas(lines)
        # Autorreparación: garantiza la cadena de compras de todos los seguimientos.
        self.search([])._enlazar_compras_previas()
        recompras = self._post_registro()
        return {"creados": len(nuevos), "existentes": existentes, "recompras": recompras}

    @api.model
    def _detect_recompras(self):
        """Marca como recompra_realizada los seguimientos abiertos que ya tienen una compra
        posterior del mismo cliente y producto: el seguimiento vigente pasa a ser el de la
        última compra, que incluye los servicios que aún quedaban de esta."""
        abiertos = self.search([("estado", "in", ESTADOS_ABIERTOS)])
        recompradas = self.search([("seguimiento_anterior_id", "in", abiertos.ids)]).seguimiento_anterior_id
        recompradas.write({"estado": "recompra_realizada"})
        return len(recompradas)

    @api.model
    def _cron_actualizar_reventa(self):
        """Diario: recalcula días restantes, alerta y estado. No importa ventas (eso ocurre al
        confirmarlas o con el botón), para no repoblar el panel con compras anteriores."""
        abiertos = self.search([("estado", "in", ESTADOS_ABIERTOS)])
        abiertos._update_estados()
        self.search([])._refrescar_alertas()
        self._cron_enviar_avisos_sms()

    # ------------------------------------------------------------------
    # Avisos por SMS (LabsMobile)
    # ------------------------------------------------------------------
    @api.depends("dias_restantes", "estado", "fecha_fin_estimada",
                 "aviso_15d_enviado", "aviso_7d_enviado", "aviso_0d_enviado")
    def _compute_aviso_sms_pendiente(self):
        for rec in self:
            rec.aviso_sms_pendiente = rec._sms_hito_pendiente()

    def _sms_hito_pendiente(self):
        """Hito más avanzado alcanzado y aún no enviado. Si ya salió un aviso posterior, los
        anteriores no se envían (un cliente registrado con 5 días restantes recibe solo el de 7)."""
        self.ensure_one()
        if self.estado in ESTADOS_CERRADOS or not self.fecha_fin_estimada:
            return False
        dias = (self.fecha_fin_estimada - fields.Date.context_today(self)).days
        if dias <= 0:
            return "0d" if dias >= -AVISO_0D_DIAS_GRACIA and not self.aviso_0d_enviado else False
        if dias <= 7:
            return "7d" if not (self.aviso_7d_enviado or self.aviso_0d_enviado) else False
        if dias <= 15:
            return "15d" if not (self.aviso_15d_enviado or self.aviso_7d_enviado
                                 or self.aviso_0d_enviado) else False
        return False

    def _sms_mensaje(self, hito):
        """Texto del aviso con variables del cliente y del producto, GSM-7 y <= 155 caracteres.
        Si no cabe, se acorta el nombre del producto y nunca el resto del mensaje."""
        self.ensure_one()
        if hito not in SMS_PLANTILLAS:
            raise UserError("Hito de aviso no válido: %s (use 15d, 7d o 0d)." % hito)
        svc = self.env["suplein.labsmobile.service"]
        nombre = svc.sanitize_gsm((self.partner_id.name or "").split(" ")[0], 20).title()
        dias = max(0, (self.fecha_fin_estimada - fields.Date.context_today(self)).days
                   if self.fecha_fin_estimada else 0)
        valores = {
            "nombre": (" " + nombre) if nombre else "",
            "servicios": self.product_id.suplein_servings_effective,
            "dias": "1 dia" if dias == 1 else "%s dias" % dias,
        }
        producto = svc.sanitize_gsm(
            self.product_id.with_context(display_default_code=False).display_name, 155)
        base = len(svc.sanitize_gsm(SMS_PLANTILLAS[hito].format(producto="", **valores), 1000))
        espacio = max(10, SMS_MAX_LEN - base)
        if len(producto) > espacio:
            producto = svc.sanitize_gsm(producto, espacio)
        return svc.sanitize_gsm(SMS_PLANTILLAS[hito].format(producto=producto, **valores))

    def _sms_destino(self):
        """Móvil normalizado (573XXXXXXXXX) o (False, motivo) sin exponer el número."""
        self.ensure_one()
        partner = self.partner_id
        if "phone_sanitized_blacklisted" in partner._fields and partner.phone_sanitized_blacklisted:
            return False, "lista_negra"
        svc = self.env["suplein.labsmobile.service"]
        msisdn = svc.normalize_phone_co(partner.mobile) or svc.normalize_phone_co(partner.phone)
        return (msisdn, None) if msisdn else (False, "telefono_invalido")

    def _enviar_aviso_sms(self, hito, force_test=False, manual=False):
        """Envía el aviso `hito`. Marca aviso_XX_enviado y deja nota en el chatter solo si el
        envío fue real y LabsMobile lo aceptó. Devuelve el dict de resultado del servicio."""
        self.ensure_one()
        msisdn, motivo = self._sms_destino()
        if not msisdn:
            res = {"ok": False, "dry_run": force_test, "code": None, "error": motivo}
        else:
            mensaje = self._sms_mensaje(hito)
            res = self.env["suplein.labsmobile.service"]._send_sms(msisdn, mensaje, force_test=force_test)
            if res["ok"] and not res["dry_run"]:
                self.action_marcar_aviso_enviado(hito)
                self.message_post(body="SMS de aviso %s enviado por LabsMobile: %s" % (hito, mensaje))
            elif res["ok"] and manual:
                self.message_post(body="SMS de prueba %s (simulación, no entregado): %s" % (hito, mensaje))
        if manual and not res["ok"]:
            self.message_post(body="SMS de aviso %s no enviado (%s)." % (hito, res["error"]))
        return res

    def _notificacion(self, titulo, mensaje, tipo):
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"title": titulo, "message": mensaje, "type": tipo,
                           "next": {"type": "ir.actions.client", "tag": "soft_reload"}}}

    def action_enviar_sms_ahora(self):
        """Botón: envía ya el aviso pendiente (mismas reglas que el cron)."""
        self.ensure_one()
        hito = self._sms_hito_pendiente()
        if not hito:
            raise UserError(self._sms_motivo_sin_pendiente())
        res = self._enviar_aviso_sms(hito, manual=True)
        if res["ok"]:
            if res["dry_run"]:
                return self._notificacion("SMS en simulación", "LabsMobile validó el aviso %s (test=1); "
                                          "no se entregó ni se marcó como enviado." % hito, "warning")
            return self._notificacion("SMS enviado", "Aviso %s enviado y marcado." % hito, "success")
        return self._notificacion("SMS no enviado", "Motivo: %s." % res["error"], "danger")

    def _sms_hito_por_dias(self):
        """Hito que corresponde a los días restantes, haya sido enviado o no (para pruebas)."""
        dias = ((self.fecha_fin_estimada - fields.Date.context_today(self)).days
                if self.fecha_fin_estimada else 99)
        return "0d" if dias <= 0 else "7d" if dias <= 7 else "15d"

    def _sms_motivo_sin_pendiente(self):
        """Explica al operador por qué hoy no hay SMS que enviar (sin datos del cliente)."""
        self.ensure_one()
        if self.estado in ESTADOS_CERRADOS:
            return "El seguimiento está cerrado (%s); no se envían avisos." % dict(
                self._fields["estado"].selection)[self.estado]
        if not self.fecha_fin_estimada:
            return "El seguimiento no tiene fecha de fin estimada."
        dias = (self.fecha_fin_estimada - fields.Date.context_today(self)).days
        if dias > 15:
            return ("Aún no hay aviso que enviar: quedan %s días. El aviso de 15 días corresponde al %s."
                    % (dias, self.fecha_aviso_15d.strftime("%d/%m/%Y")))
        if dias < -AVISO_0D_DIAS_GRACIA:
            return ("El producto se agotó hace %s días; ya no se envía el aviso de \"se acaba hoy\"."
                    % -dias)
        return ("El aviso que corresponde hoy (%s) ya está marcado como enviado. Use \"Probar SMS "
                "(test)\" para validar el mensaje sin enviarlo." % self._sms_hito_por_dias())

    def action_probar_sms(self):
        """Botón: prueba el aviso pendiente (o el que corresponde por días) con test=1; no marca nada."""
        self.ensure_one()
        hito = self._sms_hito_pendiente() or self._sms_hito_por_dias()
        res = self._enviar_aviso_sms(hito, force_test=True, manual=True)
        if res["ok"]:
            return self._notificacion("Prueba de SMS", "LabsMobile validó el aviso %s (test=1)." % hito, "success")
        return self._notificacion("Prueba de SMS fallida", "Motivo: %s." % res["error"], "danger")

    @api.model
    def _cron_enviar_avisos_sms(self):
        """Envía los avisos pendientes de 15, 7 y 0 días. Solo registra métricas agregadas."""
        stats = defaultdict(int)
        cfg = self.env["suplein.labsmobile.service"]._get_config()
        if not (cfg["username"] and cfg["api_token"]):
            _logger.warning("suplein_reventa: LabsMobile sin credenciales; avisos SMS omitidos.")
            return dict(stats)
        hoy = fields.Date.context_today(self)
        candidatos = self.search([("estado", "not in", ESTADOS_CERRADOS),
                                  ("fecha_fin_estimada", "!=", False),
                                  ("fecha_fin_estimada", "<=", hoy + timedelta(days=15))])
        en_test = bool(odoo_module.current_test) or self.env.registry.in_test_mode()
        for rec in candidatos:
            hito = rec._sms_hito_pendiente()
            if not hito:
                continue
            res = rec._enviar_aviso_sms(hito)
            if res["ok"]:
                stats["simulados" if res["dry_run"] else "enviados_%s" % hito] += 1
                if not res["dry_run"] and not en_test:
                    # Confirma cada envío real: si algo falla después, no se repite el SMS.
                    self.env.cr.commit()
            else:
                stats[res["error"] or "fallidos"] += 1
        _logger.info("suplein_reventa: avisos SMS %s (simulacion=%s)", dict(stats), cfg["dry_run"])
        return dict(stats)
