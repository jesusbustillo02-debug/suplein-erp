# CLAUDE.md — suplein-erp

Guía obligatoria para todo trabajo en este repositorio.

## 1. Contexto de negocio
SUPLEIN vende suplementos deportivos en Barranquilla / Soledad, Colombia. Moneda: `COP`.
- ~69 productos físicos / ~83 variantes en *Bodega Barranquilla*.
- Servicio `suplein-premium`: $30.000 COP/año.
- ~50 clientes iniciales.
- **Sin Facturación Electrónica DIAN en Odoo.**

## 2. Stack
`odoo:18.0` Community + `postgres:16` en Docker. Proyecto **totalmente independiente** de `suplein-platform` (Medusa v2): repos, redes, bases de datos y puertos separados.

## 3. Fuente Única de Verdad
| Odoo 18 manda | Medusa v2 manda |
|---|---|
| Stock real (total de las ubicaciones internas de todas las bodegas activas) | SEO, descripciones web, FAQs, `servings` |
| Precio base regular (COP, precio final al público) | Precios Suplein Premium, combos -10%, cupón `BIENVENIDO10` |
| Compras, costos, lotes/vencimientos | Imágenes (Cloudflare R2) |
| Ventas manuales (WhatsApp/mostrador) | Experiencia de checkout (consulta y aplica puntos vía Odoo) |
| **Puntos: saldo, reglas y movimientos** (`suplein_puntos`) | — |

**SKU puente:** `default_code` (Odoo) = `sku` (Medusa); único, MAYÚSCULAS, sin espacios ni tildes. Detalle en la skill `odoo-medusa-sync`.

### 3.1 Decisiones cerradas de la integración Medusa v2 (Fase 0, 2026-12-03)
1. **Fuente única de puntos:** Odoo (`suplein_puntos`) es el **único** dueño del saldo y de las reglas de puntos (500 pts / $10.000, 1,5x Premium, 100 pts = $60, topes 15 % / 10 %). Medusa **no** guarda saldo paralelo: consulta y solicita canjes a Odoo; el libro `suplein.puntos.movimiento` es la única verdad.
2. **Almacenes (revisado 2026-12-04):** la web publica el disponible **total** = Σ(`quantity` − `reserved_quantity`), mínimo 0, de todas las ubicaciones internas (`usage = 'internal'`) de todas las bodegas activas (`BQ` y `RM`). Los pedidos web se despachan desde `BQ`. Publicar disponibilidad nunca escribe en `stock.quant`.
3. **Precios e IVA:** los precios publicados en Medusa son **precios finales al público** (IVA incluido si aplica). Al registrar un pedido web en Odoo se respeta lo realmente cobrado: **nunca** sumar 19 % encima.
4. **Dirección de pedidos:** Medusa → Odoo para pedidos web (idempotencia por `medusa_order_id` único). Los pedidos creados manualmente en Odoo **jamás** se envían a Medusa; Odoo solo devuelve a Medusa estados de pedidos que nacieron en Medusa.
5. **Servicios y cupones en puntos:** los productos `type='service'` (`SUPLEIN-PREMIUM-ANUAL`, el descuento por puntos y futuros envíos) **no generan puntos ni cuentan** para el tope de canje. El tope se calcula sobre el precio neto realmente pagado después de cupones: los pedidos web llegan con el cupón ya aplicado en el precio de cada línea.
6. **Cancelaciones:** cancelar un pedido devuelve su canje y anula los puntos que ganó (una sola vez por pedido); los movimientos existentes nunca se reescriben.

## 4. Reglas de desarrollo Odoo 18
- Nunca tocar el core; extender con `_inherit`.
- Módulos propios en `custom_addons/` con prefijo `suplein_`.
- Vistas `<list>` (no `<tree>`); `invisible`/`readonly`/`required` directos (sin `attrs` ni `states`); `<chatter/>`.
- Almacenables: `type='consu'` + `is_storable=True`; servicios: `type='service'`.
- Todo cambio se prueba en local (tests + actualización de módulo) antes de darse por bueno.

## 5. Matriz de ciberseguridad (no negociable)
1. Database Manager bloqueado en producción (`list_db = False`; Caddy bloquea `/web/database/*`).
2. RPC cerrados (`/xmlrpc/*`, `/jsonrpc/*`) hacia el exterior.
3. Cero `.sudo()` genérico y cero SQL inyectable (ORM / `%s` parametrizado).
4. Puente con HMAC-SHA256 + anti-replay + idempotencia (`medusa_order_id` único).
5. PostgreSQL aislado: sin puertos publicados en producción.
6. 2FA y mínimo privilegio (`ir.model.access` + `ir.rule`).
7. Backups cifrados fuera del VPS (R2 privado).

## 6. Skills disponibles (`.claude/skills/`)
| Skill | Cuándo invocarla |
|---|---|
| `odoo-18-dev` | Crear/modificar módulos, vistas, modelos, tests; comandos Docker de módulos |
| `odoo-18-security` | Escribir o revisar accesos, reglas, controladores, SQL, QWeb |
| `odoo-medusa-sync` | Cualquier integración con Medusa: SKU, pedidos, precios |
| `docker-contabo-erp` | Docker, `odoo.conf`, Caddy, puertos, backups, producción |
| `writing-plans` | Antes de tocar código en tareas de varios pasos |
| `systematic-debugging` | Ante bugs, fallos de tests o comportamiento inesperado |
| `security-audit` | Revisión de seguridad de diffs/PRs antes de integrar |

## 7. Secretos
**Nunca** leer en consola, imprimir ni versionar: `.env`, `config/odoo.conf`, archivos de `backups/` ni llaves privadas (`*.pem`, `*.key`, `*.p12`). Solo se trabajan las plantillas `.example`.
