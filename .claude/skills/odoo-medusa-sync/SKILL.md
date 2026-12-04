---
name: odoo-medusa-sync
description: Reglas de integración y Fuente Única de Verdad entre suplein-erp (Odoo 18) y suplein-platform (Medusa v2), incluido SKU puente, firma HMAC, idempotencia y mapeo de suplein-premium. Úsala al tocar cualquier sincronización, webhook, pedido o precio entre ambos sistemas.
---

# Puente Odoo ↔ Medusa v2

## Fuente Única de Verdad
| Dominio | Manda **Odoo 18** | Manda **Medusa v2** |
|---|---|---|
| Stock real | Total de las ubicaciones internas de todas las bodegas activas (BQ + RM) | — |
| Precio | Base regular (COP, precio final al público) | Suplein Premium, combos -10%, cupón `BIENVENIDO10` |
| Puntos | Saldo, reglas y movimientos (`suplein_puntos`) | Solo consulta y solicita canjes a Odoo |
| Abastecimiento | Compras a proveedores, costos, lotes/vencimientos | — |
| Ventas | Manuales (WhatsApp/mostrador): nunca salen hacia Medusa | Ventas web (entran a Odoo) |
| Contenido | — | SEO, descripciones web, FAQs, `servings`, imágenes (Cloudflare R2) |

## Decisiones cerradas (Fase 0, 2026-12-03)
- **Puntos:** Odoo es el único dueño del saldo y de las reglas; Medusa no guarda saldo paralelo. Los canjes web se registran en `suplein.puntos.movimiento` (un canje, un reverso, una compra y una anulación por pedido, con índices únicos).
- **Disponibilidad web (revisado 2026-12-04):** Σ(`quantity` − `reserved_quantity`) de los quants en todas las ubicaciones internas de las bodegas activas, menos vencidos y stock de seguridad, mínimo 0; payload con `available` y `price_cop`. Nunca escribir en `stock.quant`.
- **Pago pendiente:** `orders/create` acepta `payment_status` (`pending`/`captured`, defecto `captured`); `pending` deja la orden en cotización y se confirma con un reenvío `captured` (otro `event_id`) o en Ventas.
- **IVA:** precio Medusa = precio final. Al crear el `sale.order` web, cada línea refleja lo cobrado (impuesto con precio incluido o línea sin recargo); **nunca** sumar 19 % encima.
- **Dirección:** pedidos Medusa → Odoo. Hacia Medusa solo salen estados de pedidos con `medusa_order_id`; los pedidos manuales de Odoo jamás.
- **Servicios y cupones:** líneas `type='service'` (membresía, descuento por puntos, envío) no generan puntos ni cuentan para el tope 15 % / 10 %. Los cupones llegan aplicados en el precio neto de cada línea; el tope se calcula sobre ese neto.
- **Cancelación:** devuelve el canje y anula los puntos ganados del pedido, una sola vez.

## Puente: SKU
`default_code` (Odoo) = `sku` (Medusa). Único, en MAYÚSCULAS, sin espacios ni tildes (`^[A-Z0-9][A-Z0-9-]*$`). Validar con constraint en Odoo y en el importador.

## Seguridad Zero Trust del puente
- Usuario de integración dedicado, permisos mínimos, sin UI.
- Firma `HMAC-SHA256` calculada sobre el **raw body** (bytes sin re-serializar) + cabecera `X-Suplein-Timestamp`; rechazar si |now − timestamp| > 5 minutos (anti-replay).
- Comparación en tiempo constante: `hmac.compare_digest` (Python) / `crypto.timingSafeEqual` (Node).
- Idempotencia: `medusa_order_id` con constraint UNIQUE en PostgreSQL; los reintentos no duplican pedidos.
- Tabla de cola/bitácora (estado, intentos, último error sin datos sensibles, timestamps) con reintentos y backoff.
- Secreto compartido solo por variable de entorno; nunca en logs ni commits.

## Casos especiales
- `suplein-premium` → producto `type='service'` (no almacenable), $30.000 COP/año.
- Desde Bold se reciben precios finales pagados y descuentos reales para el cuadre de caja: Odoo registra lo realmente cobrado, no recalcula descuentos.
