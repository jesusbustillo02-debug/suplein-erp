# Programa de Embajadores (Bloque 1, Odoo) — Plan de implementación

**Objetivo:** Odoo como fuente única de embajadores, enlaces `/e/<slug>`, códigos, visitas, comisiones y pagos, sincronizado con Medusa por el puente HMAC existente.

**Arquitectura:** `suplein_medusa_bridge` **depende de** `suplein_embajadores` (igual que de `suplein_puntos` y `suplein_reventa`). El módulo nuevo tiene las reglas y el libro de comisiones y no sabe nada de Medusa; el puente aporta `medusa_customer_id`, la señal de «entregado», los endpoints y el evento `ambassador.updated`.

**Especificación:** mensaje del 2026-12-22. Los contratos de entrada marcados con (*) se dedujeron porque el texto llegó cortado; quedaron confirmados después.

## Restricciones globales
- Nunca `stock.quant`, ni reescribir ventas, contactos o puntos históricos. Sin migraciones de datos.
- Usuario técnico `medusa_bridge_integration` con ACL + `ir.rule`; sudo solo dentro de `suplein.embajador.comision._suplein_interno()`, para operadores humanos sin permiso sobre el libro.
- Pedidos manuales: pueden tener comisión en Odoo, jamás generan salidas a Medusa.
- Odoo 18: `<list>`, `invisible`/`readonly`/`required` directos.

## Decisiones
| Tema | Decisión |
|---|---|
| Base comisionable | Σ `price_subtotal` (sin IVA) de líneas `type='consu'` + líneas negativas (canje de puntos y descuentos); servicios positivos excluidos; mínimo 0 |
| Tasa | Se congela al crear la comisión; la base se actualiza mientras siga pendiente (al confirmar y al entregar) |
| Prioridad de atribución | Código de descuento usado > enlace/cookie |
| Conversión | visitas convertidas / visitas únicas |
| Alias | 30 días; reservan slug y código, y siguen atribuyendo |
| Cooldown | `res.company.suplein_embajador_cooldown_dias` (7); solo aplica al cambio desde `/cuenta` |
| Atribución inválida o fallida | Nunca rechaza un pedido web pagado: se registra sin embajador |

## Contratos
- Salida `ambassador.updated`: el de la especificación; `dedupe_key = ambassador:<id>:r<rev>`.
- (*) `POST /suplein/medusa/v1/ambassadors/apply`: evento `ambassador.applied` con `{customer, application}`; pasa por la bandeja idempotente.
- (*) `POST /suplein/medusa/v1/ambassadors/visit`: `{slug, visitor_hash, landing_path}` → `200 {ok, slug, coupon_code, unique}` | `404`.
- (*) `POST /suplein/medusa/v1/ambassadors/username`: `{medusa_customer_id, slug}` → `200` | `400 slug_invalid/slug_reserved` | `404` | `409 slug_taken/not_active` | `429 cooldown`.
- `POST /suplein/medusa/v1/ambassadors/summary` (confirmado 2026-12-22): resumen para `/cuenta`, solo pedidos web y sin datos del comprador.
- (*) `orders/create`: `order.ambassador_slug` y `order.ambassador_visitor_hash` opcionales; el código llega en `coupon_code`.

## Tareas
- [x] 1. `suplein_embajadores`: modelos, seguridad, vistas, cron de cuadre y tests de reglas.
- [x] 2. Puente: `ambassador.updated`, endpoints, atribución, entrega y tests HTTP/aislamiento.
- [x] 3. Instalación en `suplein_erp` (puerto 8169), regresión completa y huella de datos históricos idéntica.
- [x] 4. README.

## Foco de revisión (cada punto lleva test)
1. Código de un embajador pausado en un pedido pagado: el pedido entra, sin comisión.
2. Pedido `pending` entregado sin confirmar: la comisión no se aprueba.
3. Cancelar y volver a confirmar: una sola comisión, de nuevo pendiente.
4. Dos embajadores que piden el mismo slug, o uno reservado por un alias vigente.
5. Pedido cancelado cuya comisión estaba en una liquidación en borrador: no se paga.

## Revisión de seguridad del diff (2026-12-22)
| Escenario | Resultado |
|---|---|
| Registrarse en la tienda con el correo sin verificar de un embajador creado a mano para controlar su usuario y código | **Corregido**: el perfil de embajador es motivo de protección (SEC-03) |
| Un vendedor reasigna la comisión de un pedido atribuido por la tienda, también enviando la marca de contexto por RPC | **Corregido**: solo gerentes; la marca solo vale para el usuario técnico |
| Editar o crear comisiones por RPC | Bloqueado por ACL y por `write` |
| Pagar dos veces, o pagar una comisión cancelada | Bloqueado: `FOR UPDATE` y validación de estado |
| Embajador que elige como usuario el código de una promoción que solo existe en Medusa | **Pendiente en Medusa**: Odoo solo conoce `BIENVENIDO10`; la tienda debe rechazar esa colisión |
| Auto-referido con una segunda cuenta (otro correo y otro teléfono) | No detectable; un gerente puede rechazar la comisión |

Usos de sudo nuevos: `suplein.embajador.comision._suplein_interno()` y el cambio de `state` en `suplein.embajador.liquidacion.action_confirmar_pago()`.
