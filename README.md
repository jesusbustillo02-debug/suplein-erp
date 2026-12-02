# suplein-erp

ERP de **SUPLEIN** (suplementos deportivos en Colombia, moneda COP) sobre **Odoo 18 Community**.

## Arquitectura

Proyecto independiente de `suplein-platform`, con su propio stack Docker:

| Servicio   | Imagen       | Puerto local        |
|------------|--------------|---------------------|
| Odoo web   | `odoo:18.0`  | `127.0.0.1:8069`    |
| Odoo longpolling | `odoo:18.0` | `127.0.0.1:8072` |
| PostgreSQL | `postgres:16`| `127.0.0.1:5433`    |

Todos los puertos se publican solo en `127.0.0.1` (sin exposición a la red).

## Estructura

```
config/          Plantillas y configuración de Odoo (odoo.conf real NO se versiona)
custom_addons/   Módulos propios suplein_* versionados en Git
oca_addons/      Módulos auditados de la comunidad OCA 18.0 (no versionados)
backups/         Respaldos .zip / .sql locales (nunca versionados)
scripts/         Utilidades de importación, validación y respaldo
.claude/skills/  Skills de desarrollo y ciberseguridad para Claude Code
```

## Seguridad

`.env`, `config/odoo.conf`, claves/certificados, respaldos y datos (`*.csv`, `*.xlsx`, `*.sql`...) están bloqueados en `.gitignore`. Solo se versionan las plantillas `.env.example` y `config/odoo.conf.example`.

## Comandos diarios de Docker

Primera vez: copiar las plantillas y rellenar secretos locales (nunca se versionan).

```bash
cp .env.example .env                          # definir POSTGRES_PASSWORD
cp config/odoo.conf.example config/odoo.conf  # definir admin_passwd
```

```bash
docker compose up -d                 # levantar el stack
docker compose ps                    # estado y healthchecks
docker compose logs -f odoo          # logs de Odoo en vivo
docker compose down                  # apagar (los volúmenes se conservan)

# Actualizar un módulo custom
docker compose exec odoo odoo -d suplein_erp -u <modulo> --stop-after-init
```

Respaldo local (PowerShell, con el stack encendido):

```powershell
.\scripts\backup-local.ps1
```

Genera `backups/suplein_erp_YYYY-MM-DD_HHmm.zip` con la BD (`dump.sql`) + `filestore` (adjuntos/imágenes) + `manifest.json`, listo para restaurar en Contabo desde el Database Manager. El script valida el zip y nunca imprime la Master Password. Los `.zip` están ignorados por Git.

Importar el catálogo maestro (idempotente; usa el ORM de Odoo dentro del contenedor):

```powershell
docker compose exec -T odoo mkdir -p /tmp/suplein_import
docker cp backups/import/master-catalog-sku.json suplein-erp-odoo:/tmp/suplein_import/master-catalog-sku.json
docker cp scripts/import_catalog_odoo.py suplein-erp-odoo:/tmp/suplein_import/import_catalog_odoo.py
# DRY_RUN=1 simula y hace rollback; DRY_RUN=0 persiste (re-ejecutable sin duplicar)
docker compose exec -T -e DRY_RUN=1 odoo bash -c 'odoo shell -d suplein_erp --no-http --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD < /tmp/suplein_import/import_catalog_odoo.py'
docker compose exec -T odoo rm -rf /tmp/suplein_import
```

Busca por `default_code` (SKU), crea/actualiza categorías, 69 productos físicos (`type='consu'`, `is_storable=True`, lotes + vencimiento) y el servicio `SUPLEIN-PREMIUM-ANUAL`, y verifica conteos y precios antes de hacer commit.

Importar clientes (desde `backups/import/Contacto (res.partner).xlsx`; idempotente, no imprime datos personales):

```powershell
docker compose exec -T odoo mkdir -p /tmp/suplein_step23
docker cp "backups/import/Contacto (res.partner).xlsx" suplein-erp-odoo:/tmp/suplein_step23/contacts.xlsx
docker cp scripts/import_customers_odoo.py suplein-erp-odoo:/tmp/suplein_step23/import_customers_odoo.py
# DRY_RUN=1 simula (rollback); DRY_RUN=0 persiste. Re-ejecutable sin duplicar.
docker compose exec -T -e DRY_RUN=1 odoo bash -c 'odoo shell -d suplein_erp --no-http --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD < /tmp/suplein_step23/import_customers_odoo.py'
```

Costos, proveedores e inventario inicial por lote/vencimiento (Bodega Barranquilla, `STOCK_LOCATION`, por defecto `BQ/Existencias`):

```powershell
docker cp scripts/import_initial_stock_odoo.py suplein-erp-odoo:/tmp/suplein_step23/import_initial_stock_odoo.py
# 1) Exportar plantilla (83 variantes físicas) y copiarla a backups/import/
docker compose exec -T -e MODE=export odoo bash -c 'odoo shell -d suplein_erp --no-http --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD < /tmp/suplein_step23/import_initial_stock_odoo.py'
docker cp suplein-erp-odoo:/tmp/suplein_step23/inventario_inicial_plantilla.csv backups/import/inventario_inicial_plantilla.csv
# 2) Rellenar costo_unitario_cop, cantidad_real, numero_lote, fecha_vencimiento (YYYY-MM-DD), proveedor; luego:
docker cp backups/import/inventario_inicial_plantilla.csv suplein-erp-odoo:/tmp/suplein_step23/inventario_inicial_plantilla.csv
docker compose exec -T -e DRY_RUN=1 odoo bash -c 'odoo shell -d suplein_erp --no-http --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD < /tmp/suplein_step23/import_initial_stock_odoo.py'
# 3) Carga real: repetir con DRY_RUN=0. Al terminar: docker compose exec -T odoo rm -rf /tmp/suplein_step23
```

Cantidad > 0 exige lote y vencimiento; el stock se aplica con `stock.quant` + `action_apply_inventory()` como conteo absoluto (re-ejecutable). Todo el contenido de `backups/` está fuera de Git.

Sincronizar contactos con dirección y migrar el historial de ventas (sin tocar inventario):

```powershell
docker compose exec -T odoo mkdir -p /tmp/suplein_mig
docker cp "backups/import/Contacto (res.partner).xlsx" suplein-erp-odoo:/tmp/suplein_mig/contactos.xlsx
docker cp "backups/import/Orden de venta (sale.order).xlsx" suplein-erp-odoo:/tmp/suplein_mig/ventas.xlsx
docker cp scripts/sync_customers_address_odoo.py suplein-erp-odoo:/tmp/suplein_mig/sync.py
docker cp scripts/import_historical_sales_odoo.py suplein-erp-odoo:/tmp/suplein_mig/sales.py
# DRY_RUN=1 simula (rollback); repetir con DRY_RUN=0 para persistir. Primero contactos, luego ventas.
docker compose exec -T -e DRY_RUN=1 odoo bash -c 'odoo shell -d suplein_erp --no-http --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD < /tmp/suplein_mig/sync.py'
docker compose exec -T -e DRY_RUN=1 odoo bash -c 'odoo shell -d suplein_erp --no-http --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD < /tmp/suplein_mig/sales.py'
docker compose exec -T odoo rm -rf /tmp/suplein_mig
```

- `sync_customers_address_odoo.py`: empareja por email → últimos 10 dígitos del teléfono → nombre; actualiza calle/ciudad/departamento/país y completa email/teléfono vacíos. Filas repetidas del mismo contacto: gana la primera.
- `import_historical_sales_odoo.py`: una línea por orden con el servicio `HIST-VENTA-ODOO` (sin impuestos, sin stock), clave idempotente = referencia original (`name` / `client_order_ref`), respeta el estado original (confirmada / cancelada / borrador), conserva `date_order`, deja una nota interna y adelanta la secuencia `sale.order`. Aborta si `stock.quant`/`stock.picking`/`stock.move`/`stock.lot` cambian.

Enriquecer las ventas históricas con productos, cantidades, costos y márgenes (export "Reporte del análisis de ventas (sale.report)" de Odoo Online; sin tocar inventario):

```powershell
docker compose exec -T odoo mkdir -p /tmp/suplein_sale_report
docker cp "backups/import/Reporte del análisis de ventas (sale.report).xlsx" suplein-erp-odoo:/tmp/suplein_sale_report/report.xlsx
docker cp scripts/enrich_historical_sales_odoo.py suplein-erp-odoo:/tmp/suplein_sale_report/enrich.py
# DRY_RUN=1 simula (rollback); repetir con DRY_RUN=0 para persistir (re-ejecutable).
docker compose exec -T -e DRY_RUN=1 odoo bash -c 'odoo shell -d suplein_erp --no-http --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD < /tmp/suplein_sale_report/enrich.py'
docker compose exec -T odoo rm -rf /tmp/suplein_sale_report
```

Reemplaza la línea genérica `HIST-VENTA-ODOO` por las líneas reales (SKU → alias heredados → nombre → producto histórico no almacenable `HIST-...`), con la orden momentáneamente en borrador y `skip_procurement` (nunca `action_confirm`), conserva estado y `date_order`, y deja una nota interna con unidades, subtotal, costo, ganancia y margen. Al final congela la facturación histórica (`qty_to_invoice = 0`, "Nada que facturar", sin crear facturas) y bloquea las órdenes. Compara `stock.quant`/`stock.picking`/`stock.move`/`stock.lot` antes y después y aborta si cambian.

Cargar costo e inventario actual en `BQ/Existencias` (export "Variante del producto (product.product)" de Odoo Online):

```powershell
docker compose exec -T odoo mkdir -p /tmp/suplein_variants
docker cp "backups/import/Variante del producto (product.product).xlsx" suplein-erp-odoo:/tmp/suplein_variants/variants.xlsx
docker cp scripts/sync_variant_inventory_odoo.py suplein-erp-odoo:/tmp/suplein_variants/sync.py
# DRY_RUN=1 simula (rollback); repetir con DRY_RUN=0 para persistir (re-ejecutable).
docker compose exec -T -e DRY_RUN=1 odoo bash -c 'odoo shell -d suplein_erp --no-http --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD < /tmp/suplein_variants/sync.py'
docker compose exec -T odoo rm -rf /tmp/suplein_variants
```

Empareja solo por SKU (nunca crea productos), actualiza `standard_price` si el costo es > 0 y fija el stock total de cada variante en la ubicación con `stock.quant` + `action_apply_inventory()` solo si hay diferencia. Usa el lote del archivo o `MIG-BQ-<SKU>`; el vencimiento solo se asigna si el archivo trae una fecha válida (nunca se inventa; Odoo pondría "hoy" por defecto y se anula). Aborta si las ventas históricas cambian.

## Módulos propios (`custom_addons/`)

> `.gitignore` excluye `*.csv` (exportaciones con datos), con una única excepción: `custom_addons/*/security/ir.model.access.csv`, que cada `__manifest__.py` necesita para instalarse desde un clon limpio. No agregues otros CSV dentro de los módulos.

### `suplein_metricas` — SUPLEIN Métricas y Tablero Comercial

Tablero de KPIs (COP) en el menú **Métricas SUPLEIN** (y en Ventas → Reportes): ingresos confirmados, órdenes confirmadas/borrador/canceladas, ticket promedio, unidades vendidas, clientes (con teléfono `+57` y con dirección/ciudad), unidades en stock, variantes con stock y valoración (`cantidad × standard_price`) de la ubicación elegida (por defecto `BQ/Existencias`). El botón **Actualizar métricas** solo lee datos con el ORM y escribe únicamente en el registro del tablero. Acceso: gerentes de Ventas e Inventario y administradores.

```powershell
# Instalar / actualizar + tests (puerto alterno para no chocar con el servidor en marcha)
docker compose exec -T odoo bash -c 'odoo -d suplein_erp -u suplein_metricas --test-enable --test-tags /suplein_metricas --stop-after-init --http-port=8079 --gevent-port=8078 --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD'
docker compose restart odoo
```

### `suplein_reventa` — SUPLEIN Seguimiento de Reventa

Estima cuándo se le acaba el suplemento a cada cliente y prioriza a quién contactar para la recompra (menú **Ventas → Reventa → Seguimientos de recompra**).

- **Producto** (pestaña Ventas): `suplein_servings_per_unit` (30 por defecto), `suplein_daily_servings` (1.0) y `suplein_reorder_lead_days` (7). Cada variante puede tener su propio valor (`suplein_servings_per_unit_variant`; 0 = usar el del producto), útil en productos multivariante como 150/300 g. La acción opcional *Sugerir servicios por unidad (SKU/nombre)* (Productos → Acción) toma el valor del sufijo del SKU (`-60S`) o del nombre: en la plantilla si tiene una sola variante y en cada variante si tiene varias.
- **Seguimiento** (`suplein.reventa.seguimiento`): días de consumo = `max(1, round(unidades × servicios / max(0.1, tomas_día)))`, fin estimado, fecha sugerida de contacto (fin − anticipación), días restantes y estado (pendiente / por vencer / contactado / recompra realizada / descartado), con colores, chatter y actividades.
- **Arrastre de servicios** (desde 18.0.1.2.0): cada seguimiento se enlaza con la compra anterior del mismo cliente y producto. Si a esa compra aún le quedaban servicios el día de la nueva (`servicios disponibles − días transcurridos × tomas/día > 0`), se suman: `días = round((servicios comprados + servicios restantes) / tomas_día)`. Es acumulativo en la cadena y una compra ya agotada aporta 0. Ej.: 60 servicios a 2/día comprados hace 10 días + nueva compra de 60 → 40 + 60 = 100 servicios → 50 días. El seguimiento anterior queda como *recompra realizada* y el vigente es el de la última compra.
- **Sincronizar desde ventas** (botón y cron diario): crea un seguimiento por línea confirmada de producto almacenable (único por línea, idempotente), rehace la cadena de compras, marca recompras cuando el cliente vuelve a comprar el mismo producto y pasa a *por vencer* cuando `días restantes ≤ anticipación`. Solo lee ventas; no modifica órdenes, clientes, productos ni stock.

```powershell
docker compose exec -T odoo bash -c 'odoo -d suplein_erp -u suplein_reventa --test-enable --test-tags /suplein_reventa --stop-after-init --http-port=8079 --gevent-port=8078 --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD'
docker compose restart odoo
```

### `suplein_puntos` — SUPLEIN Puntos por Compra

Libro de movimientos de puntos por cliente (menú **Ventas → Puntos**: *Movimientos de puntos* y *Saldos de clientes*; pestaña **Puntos SUPLEIN** en la ficha del cliente).

- **Regla** (por compañía, en Ajustes → Compañías → pestaña *Puntos SUPLEIN*): `puntos = redondeo½↑(monto COP ÷ COP por punto × multiplicador)`, con 1.000 COP por punto y multiplicador 1.0 (estándar) o 1.5 (**Suplein Premium**, casilla `suplein_es_premium` del cliente, heredada por sus contactos). Ej.: compra de $150.000 → 150 puntos estándar / 225 Premium.
- **Movimientos** (`suplein.puntos.movimiento`): *Compra* (calculada), *Redención* (se registra en negativo y no puede dejar el saldo bajo cero) y *Ajuste manual* (± con motivo obligatorio; solo gerentes de Ventas). Multiplicador y puntos se fijan al crear el movimiento: cambiar después el nivel del cliente o la regla no reescribe el historial. Los movimientos no se editan (solo el motivo); se corrigen con un ajuste. Borrar: solo administradores.
- **Saldo** `res.partner.suplein_puntos_saldo`: suma almacenada de los movimientos; se actualiza sola.
- **Desde ventas**: al confirmar una orden se crea su movimiento de compra (`amount_total`, desactivable en la compañía). El botón *Sincronizar desde ventas* (gerentes) registra las órdenes confirmadas que aún no lo tengan, incluidas las históricas: es idempotente (una compra por orden, con índice único en la base) y solo lee `sale.order`. Instalar el módulo **no** otorga puntos por las ventas históricas; eso pasa solo al pulsar el botón.
- Fuente de verdad: los *Puntos de Disciplina* de la tienda web siguen en Medusa (ver `CLAUDE.md`); este módulo cubre los puntos por compra registrados en Odoo.

```powershell
docker compose exec -T odoo bash -c 'odoo -d suplein_erp -u suplein_puntos --test-enable --test-tags /suplein_puntos --stop-after-init --http-port=8079 --gevent-port=8078 --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD'
docker compose restart odoo
```

Odoo: <http://localhost:8069>. La Master Password local se consulta directamente en `config/odoo.conf` (clave `admin_passwd`); no se imprime ni se versiona.
