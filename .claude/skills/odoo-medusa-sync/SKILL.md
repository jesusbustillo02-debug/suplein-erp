---
name: odoo-medusa-sync
description: Reglas de integración y Fuente Única de Verdad entre suplein-erp (Odoo 18) y suplein-platform (Medusa v2), incluido SKU puente, firma HMAC, idempotencia y mapeo de suplein-premium. Úsala al tocar cualquier sincronización, webhook, pedido o precio entre ambos sistemas.
---

# Puente Odoo ↔ Medusa v2

## Fuente Única de Verdad
| Dominio | Manda **Odoo 18** | Manda **Medusa v2** |
|---|---|---|
| Stock real | Bodega Barranquilla | — |
| Precio | Base regular (COP) | Suplein Premium, combos -10%, cupón `BIENVENIDO10`, Puntos de Disciplina |
| Abastecimiento | Compras a proveedores, costos, lotes/vencimientos | — |
| Ventas | Manuales (WhatsApp/mostrador) | Ventas web |
| Contenido | — | SEO, descripciones web, FAQs, `servings`, imágenes (Cloudflare R2) |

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
