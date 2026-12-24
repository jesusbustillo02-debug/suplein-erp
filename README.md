# suplein-erp

ERP de **SUPLEIN** (suplementos deportivos en Colombia, moneda COP) sobre **Odoo 18 Community**.

## Arquitectura

Proyecto independiente de `suplein-platform`, con su propio stack Docker:

| Servicio   | Imagen       | Puerto local        |
|------------|--------------|---------------------|
| Odoo web   | `odoo:18.0`  | `127.0.0.1:8069`    |
| Odoo longpolling | `odoo:18.0` | `127.0.0.1:8072` |
| PostgreSQL | `postgres:16`| `127.0.0.1:5433`    |

Todos los puertos se publican solo en `127.0.0.1` (sin exposición a la red). En producción se usa `docker-compose.prod.yml` (ver *Producción en Contabo*): sin puertos de Odoo ni de PostgreSQL, con Caddy como única entrada.

## Estructura

```
config/          Plantillas de Odoo: odoo.conf.example (local) y odoo.conf.prod.example (producción); el odoo.conf real NO se versiona
deploy/          Producción: init de PostgreSQL (rol sin superusuario); aquí van Caddyfile y backup-recipients.txt del VPS
custom_addons/   Módulos propios suplein_* versionados en Git
oca_addons/      Módulos auditados de la comunidad OCA 18.0 (no versionados)
backups/         Respaldos .zip / .sql locales (nunca versionados)
scripts/         Utilidades de importación, validación y respaldo
.claude/skills/  Skills de desarrollo y ciberseguridad para Claude Code
```

## Seguridad

`.env`, `config/odoo.conf`, claves/certificados, respaldos y datos (`*.csv`, `*.xlsx`, `*.sql`...) están bloqueados en `.gitignore`. Solo se versionan las plantillas `.env.example`, `config/odoo.conf.example`, `config/odoo.conf.prod.example`, `Caddyfile.example` y `docker-compose.prod.yml`.

Remediación de la auditoría 5.1 (detalle en cada módulo):

| ID | Control |
|---|---|
| SEC-01 | SMS solo por `_send_sms` (privado, no invocable por RPC), grupo Ventas o cron, tope diario |
| SEC-02 | Los vendedores no crean movimientos de puntos; compra = orden confirmada y su base; canje = tasa vigente |
| SEC-03 | El teléfono nunca enlaza clientes; contactos con saldo, Premium o usuario solo con `email_verified: true` |
| SEC-04 | `suplein_seguridad`: registro solo por invitación (`b2b`), forzado aunque se cambie en Ajustes |
| SEC-08 | Webhooks del puente con `max_content_length` (64 KB + 1) también para cuerpos *chunked* |
| SEC-12 | `ir.rule`: el usuario técnico solo escribe contactos de entidades enlazadas con Medusa |
| SEC-06/07/09/10/11/14/15 | Plantillas de producción: sin Database Manager ni RPC externos, rol de BD sin superusuario, `proxy_mode`, `workers`, montajes `:ro`, contenedores endurecidos, respaldo cifrado fuera del VPS |
| SEC-05 | Pendiente operativo: activar 2FA (TOTP) en *Preferencias → Seguridad de la cuenta* de cada administrador y gerente |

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

Respaldo local (PowerShell, con el stack encendido; solo en desarrollo, porque usa el Database Manager local):

```powershell
.\scripts\backup-local.ps1
```

Genera `backups/suplein_erp_YYYY-MM-DD_HHmm.zip` con la BD (`dump.sql`) + `filestore` (adjuntos/imágenes) + `manifest.json`. El script valida el zip y nunca imprime la Master Password. Los `.zip` están ignorados por Git. **No sirve para producción**: allí el Database Manager está deshabilitado (`list_db = False` y Caddy bloquea `/web/database/*`); se usa `pg_dump` / `pg_restore` (ver abajo).

## Producción en Contabo

Archivos versionados (plantillas, sin secretos): `docker-compose.prod.yml`, `config/odoo.conf.prod.example`, `Caddyfile.example`, `deploy/postgres-init/01-odoo-app-role.sh` y `scripts/backup-prod.sh`.

1. En el VPS: `.env` desde `.env.example` (incluido `ODOO_DB_PASSWORD`, distinto de `POSTGRES_PASSWORD`), `config/odoo.conf` desde `config/odoo.conf.prod.example` (`chmod 600`; `admin_passwd` como hash pbkdf2) y `deploy/Caddyfile` desde `Caddyfile.example`.
2. `docker compose -f docker-compose.prod.yml up -d`. Solo Caddy publica puertos (80/443). Odoo y PostgreSQL quedan en la red interna; Odoo arranca con el `odoo.conf` montado `:ro` (sin contraseña de BD en argumentos de proceso), `workers` > 0 (límites de memoria y tiempo activos), `proxy_mode = True`, `list_db = False` y `dbfilter = ^suplein_erp$`. Contenedores con `no-new-privileges`, `cap_drop: [ALL]`, `mem_limit`/`pids_limit`; Odoo con raíz de solo lectura y `config/`, `custom_addons/` y `oca_addons/` en `:ro`.
3. Caddy bloquea con 404 `/web/database/*`, `/xmlrpc/*`, `/jsonrpc/*` y `/web/signup`; limita el cuerpo de `/suplein/medusa/v1/*` a 64 KB (25 MB el resto) y añade HSTS y cabeceras de seguridad. Recomendado: permitir el puente solo desde la IP de Medusa (bloque comentado en la plantilla).
4. Validar el Caddyfile antes de usarlo (comando en la cabecera de la plantilla) y fijar las imágenes por digest tras probarlas en staging.

### Producción: rol de BD sin superusuario

Con un volumen nuevo, `deploy/postgres-init/01-odoo-app-role.sh` crea `odoo_app` (`LOGIN NOSUPERUSER NOCREATEDB`) dueño de `suplein_erp`. Para una BD que ya existe (p. ej. la migrada desde local):

1. Crear el rol una vez, de forma interactiva para que la contraseña no quede en el historial: `docker compose -f docker-compose.prod.yml exec db psql -U "$POSTGRES_USER" -d postgres` y dentro `CREATE ROLE odoo_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;` seguido de `\password odoo_app` (el mismo valor de `ODOO_DB_PASSWORD` y de `db_password` en `config/odoo.conf`).
2. Respaldar con `./scripts/backup-prod.sh` y restaurar siguiendo la sección siguiente: `pg_restore --no-owner --role=odoo_app` deja todas las tablas a nombre de `odoo_app`.

### Producción: respaldo y restauración (`pg_dump` / `pg_restore`)

Respaldo diario (cron como root): `./scripts/backup-prod.sh`. Hace `pg_dump -Fc` + tar del filestore, lo **cifra con `age`** usando solo la llave pública (`deploy/backup-recipients.txt`; la privada se guarda fuera del VPS), guarda el SHA-256 y lo sube con `rclone` al bucket **privado** de R2 (`RCLONE_REMOTE`, por defecto `r2:suplein-erp-backups`, con *object lock* o retención). Localmente conserva 7 días. Probar una restauración al mes.

Restauración (con la llave privada en un equipo seguro):

```bash
age -d -i llave-privada.txt suplein_erp_AAAAMMDDTHHMMSSZ.tar.age | tar -xf -      # -> suplein_erp.dump + filestore.tar
docker compose -f docker-compose.prod.yml stop odoo
docker compose -f docker-compose.prod.yml exec -T db sh -c 'dropdb -U "$POSTGRES_USER" --if-exists suplein_erp && createdb -U "$POSTGRES_USER" -O odoo_app suplein_erp'
docker compose -f docker-compose.prod.yml exec -T db sh -c 'pg_restore -U "$POSTGRES_USER" -d suplein_erp --no-owner --role=odoo_app' < suplein_erp.dump
docker compose -f docker-compose.prod.yml run --rm --no-deps --entrypoint sh odoo -c 'rm -rf /var/lib/odoo/filestore/suplein_erp && mkdir -p /var/lib/odoo/filestore && tar -C /var/lib/odoo/filestore -xf -' < filestore.tar
docker compose -f docker-compose.prod.yml start odoo
```

Para pasar la BD local a Contabo se usa el mismo camino: `pg_dump -Fc` en local y `pg_restore` en el VPS (nunca el Database Manager).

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

Cargar solo costos por variante/tamaño (`standard_price`, COP entero) **sin tocar el stock** (exports "Variante del producto (product.product)" y, opcional, "Producto (product.template)"):

```powershell
docker compose exec -T odoo mkdir -p /tmp/suplein_costs
docker cp "backups/import/Variante del producto (product.product).xlsx" suplein-erp-odoo:/tmp/suplein_costs/variants.xlsx
docker cp "backups/import/Producto (product.template).xlsx" suplein-erp-odoo:/tmp/suplein_costs/templates.xlsx
docker cp scripts/sync_variant_costs_odoo.py suplein-erp-odoo:/tmp/suplein_costs/sync.py
# DRY_RUN=1 simula (rollback); DRY_RUN=0 persiste (idempotente: una segunda corrida no cambia nada).
docker compose exec -T -e DRY_RUN=1 odoo bash -c 'odoo shell -d suplein_erp --no-http --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD < /tmp/suplein_costs/sync.py'
docker compose exec -T odoo rm -rf /tmp/suplein_costs
```

`scripts/sync_variant_costs_odoo.py` asigna un solo costo por variante, en este orden: SKU del archivo de variantes → nombre completo de la variante (con su atributo, solo si coincide con una única variante sin costo) → SKU del archivo de productos → nombre de producto solo si tiene **una** variante. Nunca reparte el costo de una plantilla entre tamaños distintos (lo avisa). Omite servicios (`SUPLEIN-PREMIUM-ANUAL`, `HIST-VENTA-ODOO`) y costos ≤ 0. Reporta los productos cuyo costo difiere por tamaño y las variantes almacenables que quedan sin costo. Toma huella de `stock.quant` (cantidad, reserva, ubicación, lote), `stock.picking`, `stock.move`, `sale.order` y `sale.order.line`, y hace rollback si algo cambia.

## Módulos propios (`custom_addons/`)

### `suplein_seguridad` — SUPLEIN Seguridad

Guardas transversales. Hoy: **registro solo por invitación** (SEC-04). Fija `auth_signup.invitation_scope = b2b` al instalar o actualizar, lo fuerza en cualquier escritura posterior (Ajustes, importación o código, con aviso en el log) y `res.users._get_signup_invitation_scope()` devuelve siempre `b2b`, así `/web/signup` responde 404 y las altas no invitadas se rechazan aunque el parámetro se alterara por SQL. Las invitaciones al portal siguen funcionando.

### `suplein_medusa_loyalty` — Puente Medusa + Lealtad de Odoo

Se instala solo (`auto_install`) cuando conviven `suplein_medusa_bridge` y `sale_loyalty`. Los **pedidos web** no pasan por los programas de cupones/lealtad de Odoo al confirmarse (Medusa es dueño de cupones y promociones, §3.1: una promoción automática de Odoo cambiaría lo cobrado). Los pedidos manuales los siguen usando. El usuario técnico solo puede leer `sale.order.coupon.points` y `loyalty.card` de pedidos web (`ir.rule`), nunca códigos de tarjetas de regalo de mostrador.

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

- **Producto** (pestaña Ventas): **Número de servicios** (`suplein_servings_per_unit`, entero; **1 servicio = 1 día**). Por defecto 30 en productos físicos almacenables (`type='consu'` + `is_storable`) y 0 en servicios (`SUPLEIN-PREMIUM-ANUAL`) y no almacenables; con 0 el producto no genera seguimiento. Cada variante puede tener su propio valor (`suplein_servings_per_unit_variant`; 0 = usar el del producto). La acción opcional *Sugerir número de servicios (SKU/nombre)* (Productos → Acción) lo detecta cuando es evidente: `CRE-IMN-50S` → 50, `PRO-HEA-BAR-1S` → 1, "60 servicios" → 60; solo en productos almacenables (servicios y membresías siguen en 0).
- **Consumo** (`suplein.reventa.seguimiento`): fecha de compra = **fecha del pedido** (`date_order`, en la zona horaria del usuario); `días = round(unidades × número de servicios) + servicios arrastrados`; fin estimado = fecha de compra + días. Si se cambia la `date_order` de una venta confirmada, sus seguimientos se recalculan (fechas, avisos, alerta y estado) sin escribir en la venta.
- **Arrastre de servicios**: cada seguimiento se enlaza con la compra anterior del mismo cliente y producto; lo que le quedaba el día de la nueva compra (`servicios disponibles − días transcurridos`, mínimo 0) se suma. Ej.: 60 servicios comprados hace 10 días + nueva compra de 60 → 50 + 60 = 110 días. El seguimiento anterior pasa a *recompra realizada*.
- **Registro automático al confirmar una venta** (desde 18.0.1.3.0): `sale.order.action_confirm()` registra cada línea cuyo producto tenga Número de servicios > 0 (único por `sale_order_line_id`, idempotente). Si el cliente tenía una compra vigente del mismo producto que aún no estaba en el panel, también se importa para conservar el arrastre. Si quien confirma no tiene permiso de crear seguimientos, la venta se confirma igual y se puede importar luego con el botón.
- **Sincronizar desde ventas** (botón): importa solo las compras con servicios vigentes hoy (`fin estimado ≥ hoy`) e ignora las ya agotadas (salvo las que alimentan con arrastre una compra vigente). Devuelve una notificación con los conteos.
- **Alertas escalonadas** (listas para automatizar WhatsApp/SMS): fechas `fecha_aviso_15d` (fin − 15), `fecha_aviso_7d` (fin − 7) y `fecha_aviso_0d` (fin), y `alerta_reventa` en los seguimientos abiertos: *En consumo (> 15 días)*, *Aviso 15 días (8–15)*, *Aviso 7 días (1–7)*, *Aviso 0 días (se acaba hoy)*, *Producto agotado (< 0)*. Flags `aviso_15d_enviado` / `aviso_7d_enviado` / `aviso_0d_enviado` con `action_marcar_aviso_enviado('15d' | '7d' | '0d')` (y botones en el formulario). Filtros: *Aviso 15 días*, *Aviso 7 días*, *Aviso 0 días (Hoy)*, *Agotados* y *Aviso pendiente de enviar*.
- **Estado**: *por vencer* cuando `días restantes ≤ 15` (los agotados siguen *por vencer* hasta contactarlos); también contactado / recompra realizada / descartado.
- **Cron diario**: recalcula `dias_restantes`, `alerta_reventa` y `estado`, y envía los avisos SMS pendientes; no importa ventas, para no repoblar el panel con compras anteriores.
- **Avisos SMS con LabsMobile** (desde 18.0.1.4.0, `models/labsmobile_service.py`): `POST https://api.labsmobile.com/json/send`, JSON + HTTP Basic (`usuario:token`), con `message`, `tpoa` (remitente) y `recipient: [{"msisdn": "573XXXXXXXXX"}]`.
  - **Configuración**: la variable de entorno tiene prioridad sobre el parámetro del sistema (Ajustes → Técnico → Parámetros del sistema): `LABSMOBILE_USERNAME` / `suplein_reventa.labsmobile_username`, `LABSMOBILE_API_TOKEN` / `suplein_reventa.labsmobile_api_token`, `LABSMOBILE_SENDER` / `suplein_reventa.labsmobile_sender` (por defecto `SUPLEIN`, máx. 11 caracteres) y `LABSMOBILE_DRY_RUN` / `suplein_reventa.labsmobile_dry_run` y `LABSMOBILE_DAILY_LIMIT` / `suplein_reventa.labsmobile_daily_limit` (300 por defecto, máx. 5000).
  - **Envío protegido (SEC-01)**: el servicio no expone métodos por RPC (`_send_sms` es privado y los auxiliares llevan `@api.private`); solo lo invocan vendedores (o superiores) y el cron. Los envíos reales cuentan contra un **tope diario** (hora de Colombia) con contador atómico `suplein.labsmobile.cupo` (lectura para administradores); al alcanzarlo se omite con `tope_diario`. La simulación (`test=1`) no consume cupo.
  - **Simulación por defecto**: mientras `dry_run` no sea explícitamente `0` se envía con `test: 1` (LabsMobile valida pero no entrega) y no se marca nada como enviado. Sin credenciales se omite con una advertencia, sin tumbar el cron. Los logs solo registran códigos y métricas agregadas; nunca token, usuario, teléfono ni texto.
  - **Teléfono**: `mobile` o, si no, `phone` del cliente, normalizado a `573XXXXXXXXX` (móvil colombiano de 10 dígitos que empieza en 3; acepta `+57`, `0057`, espacios y guiones). Los fijos o vacíos se omiten (`telefono_invalido`), igual que los números en la lista negra de SMS de Odoo.
  - **Mensajes** (GSM-7 sin tildes ni emojis, ≤ 155 caracteres = 1 SMS; si no cabe se acorta el nombre del producto, nunca el resto). Variables: primer nombre del cliente, nombre del producto/variante, número de servicios (de la variante si lo tiene) y días restantes. Ej. 15 días: *"Hola Ana! Tu Creatina X (60 servicios) se acaba en 12 dias. Pide tu recompra a SUPLEIN y no pares tu progreso."*; 7 días: *"Te quedan 5 dias de …"*; 0 días: *"Hoy se acaba tu …"*.
  - **Reglas de envío**: solo seguimientos no cerrados (ni *recompra realizada* ni *descartado*). Se envía el hito más avanzado alcanzado y no enviado: 15 días (`≤ 15`), 7 días (`≤ 7`) o 0 días (`≤ 0`, hasta 3 días de atraso). Si ya salió uno posterior, los anteriores no se envían. `aviso_XX_enviado` y la nota en el chatter solo se registran cuando LabsMobile acepta un envío real (`code "0"`). Cada envío real se confirma en la base de datos al momento, para no repetirlo si algo falla después.
  - **Botones del formulario** (en la cabecera de todo seguimiento abierto): *Enviar SMS ahora* (resaltado cuando hay un aviso pendiente; lo envía con las mismas reglas que el cron y pide confirmación; si hoy no hay nada que enviar, explica el motivo, p. ej. la fecha del aviso de 15 días o que el hito ya está marcado) y *Probar SMS (test)* (siempre con `test: 1` usando el hito que corresponde por días; no marca nada y deja nota en el chatter). Los flags `aviso_XX_enviado` son de solo lectura en el formulario: los marca un envío real aceptado o los botones *Aviso XX enviado*.
- Solo lee ventas: no modifica órdenes, líneas, clientes ni stock. El 2026-12-02 se vació el panel (107 → 0 seguimientos) para arrancar solo con las ventas nuevas.

```powershell
docker compose exec -T odoo bash -c 'odoo -d suplein_erp -u suplein_reventa --test-enable --test-tags /suplein_reventa --stop-after-init --http-port=8079 --gevent-port=8078 --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD'
docker compose restart odoo
```

### `suplein_puntos` — SUPLEIN Puntos por Compra

Libro de movimientos de puntos por cliente (menú **Ventas → Puntos**: *Movimientos de puntos* y *Saldos de clientes*; pestaña **Puntos SUPLEIN** en la ficha del cliente).

- **Acumulación** (desde 18.0.2.0.0; reglas por compañía en Ajustes → Compañías → pestaña *Puntos SUPLEIN*): **500 puntos por cada $ 10.000 COP completos**, `puntos = floor(floor(monto / 10.000) × 500 × multiplicador)`, con multiplicador 1.0 (estándar) o **1.5** (**Suplein Premium**, casilla `suplein_es_premium` del cliente, heredada por sus contactos). Ej.: $150.000 → 7.500 puntos estándar / 11.250 Premium; $19.999 → 500. Siempre se redondea hacia abajo.
- **Canje** (botón **Canjear puntos** en cotizaciones en borrador o enviadas): **100 puntos = $ 60 COP** (`descuento = floor(puntos × 60 / 100)`). Nunca se descuentan puntos sin valor: 101 puntos se registran como 100. Máximo canjeable = `min(saldo, puntos que caben en el tope por margen)`; si se piden más, se recortan al máximo, y si el máximo es 0 se bloquea.
- **Tope por margen, línea a línea**: `margen = (subtotal sin IVA − standard_price × cantidad) / subtotal sin IVA`. Margen **> 30 %** → tope del **15 %** del valor de la línea (con IVA); margen **≤ 30 %**, sin costo o sin datos → **10 %**. El tope del pedido es la suma de los topes de sus líneas (pedidos mixtos), sin contar la línea de descuento. El asistente muestra el cálculo por línea, el tope total, el saldo y el máximo. Ej.: una línea de $100.000 con margen 50 % y otra de $100.000 con margen 20 % → tope $25.000 → máximo 41.665 puntos ($24.999).
- **Cómo queda registrado el canje**: una *Redención* ligada a la orden (puntos negativos, `monto_cop` = descuento) y una línea **Descuento por puntos SUPLEIN** (`SUPLEIN-PUNTOS-DESCUENTO`, servicio sin impuestos y solo en Odoo; no genera seguimiento de reventa). Se permite un canje por orden. Al confirmar, la línea de descuento debe coincidir con el canje (si alguien la edita, la confirmación se bloquea). Los puntos de compra se ganan sobre lo pagado (`amount_total` ya con el descuento). Una copia de la orden no arrastra el descuento.
- **Reverso**: al cancelar la orden, o con **Anular canje de puntos** en la cotización, se crea un *Reverso de canje* que devuelve exactamente los puntos canjeados, una sola vez. Tras anularlo, esa orden no puede volver a canjear.
- **Anulación de compra** (desde 18.0.2.1.0): al cancelar una orden que ya había ganado puntos se crea una *Anulación de compra* que descuenta exactamente esos puntos, una sola vez (índice único). Si el cliente ya los había gastado, el saldo queda negativo (deuda de puntos): la cancelación nunca se bloquea y el saldo negativo impide nuevos canjes. Una orden cancelada y luego reconfirmada no vuelve a ganar puntos sola (un gerente puede registrar un ajuste).
- **Servicios** (desde 18.0.2.1.0): las líneas de productos `type='service'` (membresía `SUPLEIN-PREMIUM-ANUAL`, el descuento por puntos, envíos) **no generan puntos ni cuentan para el tope de canje**. La base de acumulación es el valor pagado de las líneas físicas menos el descuento por puntos; una orden solo de servicios no registra compra. El tope se calcula sobre el valor neto de cada línea (ya con cupones o descuentos de línea).
- **Concurrencia** (desde 18.0.2.1.0): todo movimiento que descuenta puntos (redención, anulación, ajuste negativo) y el canje desde la cotización bloquean antes la fila del cliente con `SELECT id FROM res_partner WHERE id = %s FOR UPDATE`. Dos canjes simultáneos del mismo saldo se serializan: el segundo espera y, con el aislamiento `REPEATABLE READ` de Odoo, se reintenta con el saldo ya actualizado.
- **Movimientos** (`suplein.puntos.movimiento`): *Compra* (calculada), *Redención* (se registra en negativo y no puede dejar el saldo bajo cero), *Reverso de canje* (solo puede devolver lo canjeado en su orden), *Anulación de compra* (solo puede descontar lo ganado por su orden) y *Ajuste manual* (± con motivo obligatorio; solo gerentes de Ventas). **Origen controlado (SEC-02)**: los vendedores no tienen permiso de creación; compras, canjes, reversos y anulaciones nacen solo de confirmar, canjear (asistente) o cancelar órdenes. Todo movimiento nuevo de *Compra* debe ser de una orden confirmada, del cliente comercial de esa orden, por exactamente su base elegible y con el multiplicador y los puntos de la regla vigente; toda *Redención* debe valer exactamente la tasa vigente (100 pts = $60). Índices únicos en la base: una compra, un canje, un reverso y una anulación por orden. Los movimientos creados con la regla anterior (1 punto por $1.000) conservan sus puntos. Multiplicador y puntos se fijan al crear el movimiento: cambiar después el nivel del cliente o la regla no reescribe el historial. Los movimientos no se editan (solo el motivo); se corrigen con un ajuste. Borrar: solo administradores.
- **Saldo** `res.partner.suplein_puntos_saldo`: suma almacenada de los movimientos; se actualiza sola.
- **Desde ventas**: al confirmar una orden se crea su movimiento de compra (`amount_total`, desactivable en la compañía). El botón *Sincronizar desde ventas* (gerentes) registra las órdenes confirmadas que aún no lo tengan, incluidas las históricas: es idempotente (una compra por orden, con índice único en la base) y solo lee `sale.order`. Instalar el módulo **no** otorga puntos por las ventas históricas; eso pasa solo al pulsar el botón.
- Fuente de verdad: este módulo es el **único** dueño del saldo y de las reglas de puntos, también para la tienda web; Medusa solo consulta y solicita canjes (decisiones de la Fase 0 en `CLAUDE.md`, sección 3.1).

```powershell
docker compose exec -T odoo bash -c 'odoo -d suplein_erp -u suplein_puntos --test-enable --test-tags /suplein_puntos --stop-after-init --http-port=8079 --gevent-port=8078 --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD'
docker compose restart odoo
```

### `suplein_vencimientos` — SUPLEIN Vencimientos de Lotes

Alertas preventivas de vencimiento para los lotes de suplementos (menú **Inventario → Productos → Vencimientos de lotes**, solo usuarios de Inventario). Depende de `stock` y `product_expiry` (que aporta `stock.lot.expiration_date`).

- **Campos en `stock.lot`** (calculados, almacenados y de solo lectura): `dias_restantes` (días calendario, hora de Colombia, entre hoy y el vencimiento; negativo si ya venció) y `estado_vencimiento`: *Vigente*, *Alerta 60 días*, *Alerta 30 días*, *Alerta 15 días*, *Vencido* y *Sin fecha de vencimiento*.
- **Umbrales por compañía** (Ajustes → Compañías → pestaña *Vencimientos SUPLEIN*): `suplein_venc_umbral_60` / `_30` / `_15`, por defecto **60 / 30 / 15** días; deben ser positivos y decrecientes. Clasificación con los valores por defecto: `días ≤ 0` → vencido (vence hoy o ya venció); `1–15` → alerta 15 días; `16–30` → alerta 30; `31–60` → alerta 60; `> 60` → vigente. Cambiar un umbral reclasifica al instante los lotes de esa compañía.
- **Lotes sin fecha** (p. ej. los `MIG-BQ-<SKU>` de la migración sin `expiration_date`): quedan en *Sin fecha de vencimiento*; nunca cuentan como vigentes ni vencidos y nunca se les inventa una fecha.
- **Vista**: lista con lote, producto, **cantidad en stock** (`product_qty`, solo lectura, con total), vencimiento, días restantes y estado con colores. Filtros *Próximos a vencer* (60/30/15) y *Vencidos* (activos por defecto), uno por alerta, *Vigentes*, *Sin fecha* y *Con stock*; agrupaciones por estado, producto y mes de vencimiento. El formulario estándar del lote muestra el estado y los días restantes.
- **Cron diario** (*SUPLEIN: recalcular días restantes y alertas de vencimiento de lotes*): recalcula solo `dias_restantes` y `estado_vencimiento` de los lotes con fecha. No toca cantidades (`stock.quant`), movimientos, ventas ni fechas de vencimiento.
- **Permisos**: no crea modelos; `security/ir.model.access.csv` va solo con la cabecera para no ampliar accesos sobre `stock.lot` (rigen los de Inventario). Los umbrales solo los cambia quien puede editar la compañía; el portal no ve lotes.

```powershell
docker compose exec -T odoo bash -c 'odoo -d suplein_erp -u suplein_vencimientos --test-enable --test-tags /suplein_vencimientos --stop-after-init --http-port=8079 --gevent-port=8078 --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD'
docker compose restart odoo
```

### `suplein_embajadores` — SUPLEIN Embajadores (Bloque 1)

Fuente única de verdad del programa de embajadores: solicitudes, aprobación, enlaces `/e/<usuario>`, códigos de descuento, visitas, comisiones y pagos. El módulo no sabe nada de Medusa; `suplein_medusa_bridge` depende de él y aporta la sincronización. Menú: *Ventas → Embajadores*.

- **Embajador** (`suplein.embajador`): un perfil por cliente. Estados *Pendiente → Activo ⇄ Pausado* y *Pendiente → Rechazado* (se puede volver a pendiente). Solo gerentes de Ventas aprueban, pausan, rechazan y ven los datos de pago; los vendedores tienen lectura.
- **Usuario y código**: `slug` en minúsculas (`^[a-z0-9][a-z0-9-]{2,29}$`) y `coupon_code` en mayúsculas alfanuméricas, únicos sin distinguir mayúsculas (índices en PostgreSQL) y con palabras reservadas. El código se deriva del usuario y cambia con él, salvo que se escriba otro. Los anteriores quedan **30 días como alias**: siguen atribuyendo ventas y nadie más puede tomarlos.
- **Visitas** (`suplein.embajador.visita`): una fila por visitante y día (hora de Colombia); las repeticiones suman `hits`. Sin IP ni datos personales. *Conversión* = visitas que terminaron en pedido / visitas.
- **Comisión** (`suplein.embajador.comision`): máximo una por pedido.
  - Base = líneas de productos físicos **sin IVA**, menos canje de puntos y descuentos. Envío, Suplein Premium y demás servicios no cuentan. Comisión redondeada a pesos enteros.
  - La tasa se congela al crearla; la base se actualiza solo mientras está pendiente (al confirmar y al entregar).
  - Sin comisión si el embajador no está activo o si el comprador es él mismo (mismo contacto, correo o teléfono); queda una nota en el pedido.
  - *Pendiente → Aprobada* solo cuando el pedido está confirmado **y entregado**. Cancelar la rechaza («Pedido cancelado») y volver a confirmar la reabre. Si ya estaba pagada, el historial no se toca y queda una alerta en el pedido.
  - Nadie edita el libro a mano: un gerente solo puede rechazar una comisión, con motivo (p. ej. una devolución).
- **Pedidos manuales**: el vendedor elige el embajador en *Otra información*; la comisión nace al confirmar. Nunca generan salidas hacia Medusa.
- **Liquidaciones** (`suplein.embajador.liquidacion`): reúnen comisiones aprobadas de un embajador y las pasan a pagadas, todas o ninguna. Transferencia (exige comprobante) o canje en suplementos. Odoo solo **registra** el pago: no mueve dinero ni inventario.
- Ningún fallo de comisiones bloquea una venta, entrega o cancelación; un cron diario aprueba o rechaza lo que haya faltado.
- **Constancia mensual** (`suplein.embajador.mes`, uno por embajador y mes `AAAA-MM` en hora de Colombia): puntaje de 0 a 100 % que desbloquea el canje de producto.
  - Puntaje = puntos ganados ÷ suma de pesos. Historias, collabs y visitas suman en proporción a su meta, sin pasar de su peso; cada compra web **aprobada o pagada** suma puntos fijos; On-Demand solo entra (en puntos y en el total) si se solicitó ese mes. Metas, pesos y mínimo se editan en *Compañía → Embajadores* (administradores); cambiarlos recalcula también los meses anteriores.
  - Una compra cuenta una vez, en el mes en que se aprobó. Pendientes, rechazadas y pedidos manuales no suman.
  - Botones de la ficha (gerentes de Ventas, embajador activo): *+1 Historia*, *+1 Collab IG*, *Solicitar On-Demand*, *+1 On-Demand* y *Marcar canje del mes entregado*. Crean el mes si no existe y dejan rastro en `suplein.embajador.actividad`, que nadie edita ni borra. Los conteos se corrigen en *Embajadores → Constancia mensual*, con historial de cambios.
  - El canje exige el puntaje mínimo y pide qué suplemento se entregó; hay uno por mes. Solo **registra** la entrega: no mueve inventario ni comisiones.
- **Forma de pago** por defecto de los embajadores nuevos: canje en suplementos. Su liquidación no exige comprobante; si se paga por transferencia, cámbiala en la ficha.

### `suplein_medusa_bridge` — SUPLEIN Puente Medusa v2 (Fases 1 a 7 y 2A)

Integración con `suplein-platform` (Medusa v2), según las decisiones de la Fase 0 (`CLAUDE.md`, sección 3.1). La **Fase 1** deja listos la autenticación, la bandeja de entrada y la cola de salida; la **Fase 2** agrega SKU único, publicación web y la sincronización incremental de stock y precio base; la **Fase 3** agrega el alta y enlace de clientes desde Medusa, el ciclo de vida de Suplein Premium y la publicación del estado Premium y del saldo de puntos; la **Fase 4** recibe los pedidos web y los crea y confirma en Odoo, sin que los pedidos manuales salgan jamás hacia Medusa; la **Fase 5** agrega transportadora, guía, confirmación de entrega y el estado de seguimiento web; la **Fase 6** agrega la cotización, la reserva por carrito y el canje estricto de puntos en el checkout. Nunca modifica `sale.order` / `sale.order.line` históricos, `stock.quant` ni el libro `suplein.puntos.movimiento`.

- **Usuario y grupo técnicos**: grupo `Medusa Bridge Integration` y usuario interno `medusa_bridge_integration` **sin contraseña ni correo** (no puede iniciar sesión ni recibir invitaciones; no asignarle contraseña). El endpoint y el cron trabajan con `with_user(<usuario técnico>)`, nunca con `sudo()`. El grupo solo puede leer, crear y actualizar los dos modelos del puente (nunca borrar). Los administradores (`base.group_system`) tienen **solo lectura** para auditoría; portal, público y ventas no tienen acceso.
- **Firma HMAC-SHA256** (`bridge_security.py`, igual en ambas direcciones):
  - `X-Suplein-Timestamp`: segundos Unix UTC. Se rechaza si `|ahora − timestamp| > 300 s` (anti-replay, ±5 minutos).
  - `X-Suplein-Signature: sha256=<hex>` con `HMAC_SHA256(secreto, "<timestamp>." + cuerpo_crudo)`. El timestamp va dentro de lo firmado; el cuerpo se firma en bytes tal como viaja (`request.httprequest.get_data()`), sin volver a serializar. Comparación en tiempo constante (`hmac.compare_digest`).
  - En Medusa (Node): `"sha256=" + crypto.createHmac("sha256", secreto).update(ts + ".").update(rawBody).digest("hex")`.
  - Secretos solo desde variables de entorno; si faltan, están vacíos o tienen menos de 32 caracteres, el puente **falla cerrado**: los webhooks responden `503` y la cola no envía. Firma, timestamp o cuerpo inválidos → `401`. Las respuestas son genéricas y los logs nunca incluyen secretos, firmas ni cuerpos.
- **Endpoint de prueba** `POST /suplein/medusa/v1/ping` (`auth='public'` solo para enlazar la BD; `csrf=False` por ser webhook firmado; sin cookie de sesión; cuerpo máx. 64 KB). Cuerpo `{"event_id": "<id único>", "event_type": "ping"}`. Respuestas: `200 {"ok": true, "status": "procesado"}`; el mismo `event_id` repetido → `200 {"status": "duplicado"}` sin reprocesar; `400` JSON o identificadores inválidos; `401`; `413`; `503`.
- **Bandeja de entrada** `suplein.medusa.evento`: `event_id` con índice **UNIQUE** en PostgreSQL (idempotencia ante reintentos de Medusa, también en carreras concurrentes), `event_type`, `state` (*recibido / procesado / error*), `attempts` (entregas recibidas), `received_at`, `processed_at`, `payload_sha256` (no se guarda el cuerpo) y `error_summary` (máx. 240 caracteres, sin correos, teléfonos/documentos, URLs ni secretos). Un evento en *error* responde `500` y se reprocesa cuando Medusa lo reintenta; uno *procesado* nunca se procesa dos veces. Los tipos se despachan con una lista blanca (`_HANDLERS`).
- **Cola de salida** `suplein.medusa.outbox`: `event_type`, `dedupe_key` (UNIQUE: encolar dos veces el mismo evento devuelve el existente), `payload_json`, `state` (*pendiente / enviado / error / descartado*), `attempts`, `next_retry_at`, `sent_at`, `last_http_status` y `last_error` (saneado; nunca el cuerpo de la respuesta ni la URL). Se encola con `env["suplein.medusa.outbox"]._encolar(event_type, dedupe_key, payload_dict)`. Cada envío es `POST` JSON `{"id": dedupe_key, "type": event_type, "data": payload}` firmado con `SUPLEIN_MEDUSA_OUTBOX_SECRET`, con `X-Suplein-Event-Id: <dedupe_key>` para que Medusa deduplique, timeout de 10 s y sin seguir redirecciones. Solo `https://` (o `http://` hacia `localhost` / `host.docker.internal`).
- **Cron** *SUPLEIN: enviar cola de salida a Medusa* (cada 5 minutos, lotes de 50): procesa pendientes y errores vencidos como el usuario técnico y confirma cada envío al momento. Respuesta `2xx` → *enviado*; cualquier otro código o error de red → *error* con **backoff exponencial** (60 s, 120 s, 240 s… tope 6 h) sin perder el registro; al intento 12 → *descartado* (queda para auditoría). Sin URL o secreto válidos no falla ni marca nada: omite el envío (modo seguro).
- **Menú** Ajustes → **Integración Medusa** (*Eventos recibidos*, *Cola de salida*): listas y formularios de solo lectura, visibles solo para administradores.
- **Variables de entorno** (en `.env`, plantilla en `.env.example`; `docker-compose.yml` las pasa al contenedor con valor vacío por defecto): `SUPLEIN_MEDUSA_WEBHOOK_SECRET`, `SUPLEIN_MEDUSA_OUTBOX_URL` y `SUPLEIN_MEDUSA_OUTBOX_SECRET`. Generar cada secreto con `openssl rand -hex 32`. Tras cambiarlas hay que **recrear** el contenedor (`docker compose up -d odoo`); `restart` no relee el entorno.
- **Producción**: Caddy debe dejar pasar `/suplein/medusa/v1/*` (los RPC `/xmlrpc/*` y `/jsonrpc/*` siguen cerrados).

#### Fase 2: catálogo publicable, SKU único y stock/precio incremental hacia Medusa

Versión `18.0.1.1.0`; ahora depende de `product` y `stock`. Solo **lee** stock y precios: nunca escribe en `stock.quant`, movimientos, `sale.order` / `sale.order.line`, `res.partner` ni `suplein.puntos.movimiento`.

- **SKU puente** (`product.product.default_code` = `sku` de Medusa): restricción de formato `^[A-Z0-9][A-Z0-9-]*$` (MAYÚSCULAS, dígitos y guiones; sin espacios, tildes ni `_`; máx. 64) e **índice único parcial** en PostgreSQL `suplein_product_product_default_code_uniq` sobre `default_code` `WHERE default_code IS NOT NULL AND default_code != ''`. Cubre también variantes archivadas (un SKU nunca se reutiliza); los productos sin referencia no chocan. Al instalarlo los 88 SKUs actuales ya cumplían (0 duplicados, 0 fuera de formato).
- **Publicar en tienda web** (`product.template.suplein_publicar_web`, casilla junto a *Puede venderse* en el formulario del producto, columna opcional *Web* en la lista y filtro *Publicado en web*): se marca sola en productos almacenables (`type='consu'` + `is_storable`) y queda en `False` para servicios (`SUPLEIN-PREMIUM-ANUAL`, envíos), consumibles no almacenables, `HIST-*`, `SUPLEIN-PUNTOS-DESCUENTO` y `ENVIO-*`. Se puede desmarcar a mano (se respeta hasta que cambie el tipo, el almacenable o el SKU); marcarla en un producto no elegible da error. Estado inicial (migración `18.0.1.1.0` / `post_init_hook`, solo escribe este campo): **69 de 74 plantillas** (83 variantes) publicables.
- **Disponible web** (`_calcular_disponible_web`; desde la Fase 7 suma todas las bodegas internas activas, ver abajo): originalmente `free_qty` leído solo en `BQ/Existencias` (ubicación de existencias de la bodega con código `BQ`, incluidas sus sububicaciones); `RM/Existencias` nunca suma. Se quitan del contexto los filtros heredados (`warehouse_id`, `lot_id`, `owner_id`...) para leer siempre todo BQ. Resta el **stock de seguridad** de la compañía y, si está activo, las unidades libres de **lotes vencidos** (`stock.lot.estado_vencimiento = 'vencido'` de `suplein_vencimientos`; los lotes *sin fecha* como `MIG-BQ-*` se publican normal). Resultado `max(0, int(qty))`: nunca negativo.
- **Ajustes por compañía** (Ajustes → Compañías → pestaña *Tienda web (Medusa)*, solo administradores): `suplein_medusa_stock_seguridad` (unidades, por defecto `0`, no negativo) y `suplein_medusa_excluir_vencidos` (por defecto activo).
- **Precio base publicado**: `list_price + price_extra` redondeado a COP entero; es precio final al público (nunca se suma IVA).
- **Foto del catálogo** `suplein.medusa.catalog.snapshot` (SKU único, producto, publicado, stock y precio publicados, `revision`, último evento): la detección compara el estado actual contra la foto y encola en `suplein.medusa.outbox` **solo los SKUs que cambiaron**, con `event_type = "catalog.sku.updated"` y payload `{"sku", "publish", "available", "price", "currency": "COP", "location": "BQ/Existencias", "revision"}`. `dedupe_key` determinístico `catalog:<SKU>:r<revisión>:s<stock>:p<precio>:pub|unpub`; la revisión sube en cada cambio, así volver a un valor anterior también se envía, y las revisiones previas aún sin enviar quedan *descartadas* («Reemplazado por la revisión N»). Un producto despublicado, archivado o con SKU renombrado se retira con `publish: false, available: 0`. Medusa debe ignorar revisiones menores a la última aplicada.
- **Disparadores** (todos como el usuario técnico del puente, sin `sudo()`):
  1. Cron *SUPLEIN: detectar cambios de stock/precio y encolarlos hacia Medusa* cada **10 minutos** (cuadre completo; también recoge reservas, ajustes de inventario y cambios de precio).
  2. Al validar un traslado (`stock.picking.button_validate`) con movimientos que entran o salen de `BQ/Existencias` de productos publicables: encola en la misma transacción. Si el puente falla, la validación **no se bloquea** (se registra y el cron lo cuadra).
  3. Ajustes → Integración Medusa → **Sincronizar catálogo/stock a outbox** (acción manual, solo `base.group_system`).
- **Menú** Ajustes → Integración Medusa → *Catálogo publicado* (foto, solo lectura para administradores).
- **Permisos**: el grupo técnico lee/crea/actualiza la foto (sin borrar) y recibe **solo lectura** sobre `stock.move` y `stock.lot` (lee `stock.quant`, ubicaciones y productos con los permisos de empleado); no puede crear ni modificar quants, movimientos, productos ni precios. Administradores: solo lectura de la foto; inventario, ventas, portal y público: sin acceso.

#### Fase 3: clientes desde Medusa y ciclo de vida de Suplein Premium

Versión `18.0.1.3.0`; ahora depende también de `sale` y `suplein_puntos`. No escribe en `sale.order` / `sale.order.line`, `stock.quant` ni en el libro `suplein.puntos.movimiento` (solo lo lee para publicar el saldo).

- **Campos en `res.partner`** (solo lectura en la ficha; pestaña *Puntos SUPLEIN*, filtros *Enlazados con Medusa* y *Premium vigente*):
  - `medusa_customer_id`: id del cliente en Medusa (`^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`), con **índice único parcial** `suplein_res_partner_medusa_customer_id_uniq` (`WHERE medusa_customer_id IS NOT NULL AND medusa_customer_id != ''`). No se copia al duplicar un contacto. Solo lo asignan el usuario técnico del puente, administradores o el superusuario (un vendedor con permiso de contactos recibe `AccessError`).
  - `suplein_premium_desde` / `suplein_premium_hasta`: vigencia inclusiva de la membresía, gestionada en la entidad comercial y replicada a sus contactos (como `suplein_es_premium`).
- **`suplein_es_premium` alineado con la vigencia**: si el contacto tiene fechas, el nivel es `desde <= hoy <= hasta` con **hoy en hora de Colombia** (`America/Bogota`) y se recalcula al escribir las fechas y en el cron diario; el interruptor queda de solo lectura en la ficha. Sin fechas conserva su valor manual, así que `suplein_puntos` y sus tests siguen igual. El multiplicador de puntos sigue leyendo `suplein_es_premium` al registrar cada compra.
- **Endpoint `POST /suplein/medusa/v1/customers/upsert`**: misma firma HMAC-SHA256 con ventana ±5 min, cuerpo máx. 64 KB e idempotencia por `event_id` en `suplein.medusa.evento` (el cuerpo no se guarda, solo su SHA-256). Cuerpo:
  `{"event_id": "...", "event_type": "customer.upsert", "customer": {"id": "cus_...", "email", "first_name", "last_name", "phone", "birthday", "address": {"address_1", "address_2", "city", "province", "postal_code", "country_code"}}}` (`birthday` es opcional, `AAAA-MM-DD`).
  Emparejamiento estricto, **sin fusionar contactos**:
  1. Por `medusa_customer_id` → actualiza nombre, correo, teléfono y dirección enviados (lo no enviado no se borra). Si el contacto enlazado está archivado → revisión.
  2. Por correo normalizado (`email_normalized`: minúsculas, sin espacios) → enlaza y **solo completa campos vacíos**. Excepción (SEC-03): si el contacto tiene **saldo de puntos, Premium, un usuario (portal o interno), perfil de embajador o historial de pedidos**, solo se enlaza cuando Medusa envía `"email_verified": true`; si no, se crea un contacto web aparte, con nota en su chatter y el resultado del evento (`Contacto nuevo creado (revisión: … contacto id N, protegido por …)`) para enlazarlo a mano tras verificar la identidad. Así nadie toma el saldo de un cliente de mostrador registrándose con su correo.
  3. **Aquí el teléfono nunca enlaza** (sin OTP no prueba identidad; con OTP, ver Fase 2A): solo se guarda en el contacto nuevo.
  4. Sin coincidencias → crea el contacto (nombre, correo, teléfono, dirección; país por código ISO y departamento por nombre o código, sin tildes).
  `email_verified` es opcional (el contrato actual de Medusa no lo envía: equivale a `false`); si llega, debe ser booleano. En un contacto ya enlazado que tenga usuario, el correo solo se actualiza con `email_verified: true` (es su vía de recuperación de contraseña).
  Las coincidencias se agrupan por entidad comercial. **Varias entidades distintas** o un contacto ya enlazado a **otro** cliente de Medusa → el evento queda en estado **Requiere revisión** y responde `409 {"status": "revision"}`: no crea, no enlaza, no fusiona ni sobrescribe. El resumen solo dice el motivo y los ids internos de los contactos, nunca correo, teléfono ni nombre. Tras la revisión manual, el reintento de Medusa con el mismo `event_id` se vuelve a procesar. Respuestas: `200` procesado/duplicado, `400` payload inválido (nada se registra), `401`, `409`, `413`, `500` (reintentar), `503`.
- **Activación al confirmar una venta** con `SUPLEIN-PREMIUM-ANUAL` (antes de registrar los puntos, así esa misma orden ya gana con 1,5x): sin membresía vigente → `desde = hoy`, `hasta = hoy + 1 año`; vigente → `hasta` actual `+ 1 año` (se conserva `desde`). Cada unidad suma un año y se aplica a la entidad comercial del cliente. La escribe el usuario técnico, así que un vendedor sin permiso de edición de contactos puede confirmar. Bitácora `suplein.premium.activacion` (Ajustes → Integración Medusa → *Activaciones Premium*): una activación vigente por orden (índice único parcial `WHERE revertida IS NOT TRUE`), con fecha de compra, nivel y vigencia anteriores y la vigencia nueva; volver a confirmar la misma orden no extiende dos veces. Solo admite marcarse como revertida (una vez); nunca se edita ni se borra.
- **Cancelar una orden con Premium** (después de que `suplein_puntos` anule sus puntos) marca su activación como *revertida* y **recalcula** la vigencia del cliente: parte del estado previo a su primera compra Premium y reproduce, por fecha de compra, las compras no canceladas. Así, cancelar la última extensión vuelve a la vigencia anterior; cancelar una compra antigua deja solo lo que pagan las posteriores (una extensión que se queda sola pasa a contar desde su propia fecha); cancelar la única compra devuelve las fechas previas (vencidas o vacías) y, sin fechas, el nivel manual que tenía (p. ej. un Premium de cortesía). Cancelar dos veces no hace nada; si la orden se vuelve a confirmar, se registra una activación nueva. El cambio se publica a Medusa como `customer.state.updated`.
- **Cron diario** *SUPLEIN: vencimientos Premium y estado de clientes hacia Medusa* (00:15 hora de Colombia): retira Premium a quien venció ayer, lo activa a quien empieza hoy y cuadra el estado de todos los contactos enlazados.
- **Salida `customer.state.updated`** (solo contactos con `medusa_customer_id`): foto `suplein.medusa.customer.snapshot` por contacto; se encola únicamente si cambia Premium, su vigencia o el saldo de puntos de la entidad comercial. Payload mínimo `{"medusa_customer_id", "is_premium", "premium_until" (ISO o null), "points_balance", "revision"}`, sin nombre, correo, teléfono ni dirección. `dedupe_key = customer:<id>:r<revisión>:p<0|1>:u<AAAAMMDD|none>:b<saldo>`; las revisiones previas aún pendientes quedan *descartadas*. Disparadores: al enlazar el contacto (estado inicial), al cambiar Premium o sus fechas, tras cada movimiento de puntos (compra, canje, reverso, anulación, ajuste) y en el cron diario. El saldo puede ser negativo tras anular una compra ya canjeada. Nunca bloquea la venta ni el movimiento: ante un fallo se registra y el cron lo cuadra. Acción manual **Sincronizar clientes a outbox** y lista *Clientes publicados* (solo administradores).
- **Permisos**: el grupo técnico puede leer todos los contactos (para emparejar) pero, por `ir.rule` (SEC-12), solo crea o edita contactos de entidades comerciales enlazadas con Medusa (nunca borra); enlazar un contacto existente ya validado y escribir la vigencia Premium de una compra de mostrador son las dos únicas escrituras fuera de ese alcance (sudo acotado a esos campos). Además puede crear la bitácora Premium y marcarla como revertida (sin editar nada más) y leer/crear/actualizar la foto de clientes; no tiene acceso a `sale.order` ni al libro de puntos. Gerentes de Ventas leen la bitácora; administradores leen la bitácora y la foto; vendedores, portal y público no acceden.

#### Fase 4: pedidos web de Medusa en Odoo y aislamiento de pedidos manuales

Versión `18.0.1.4.0`; ahora depende también de `sale_stock`, `sale_management` y `suplein_reventa`. No modifica pedidos, líneas, quants, contactos ni movimientos de puntos existentes.

- **Campos en `sale.order`** (pestaña *Tienda web (Medusa)*, visible solo en pedidos web; filtros *Pedidos web* / *Pedidos manuales*; todos `copy=False` y de solo lectura): `medusa_order_id` con **índice único parcial** `suplein_sale_order_medusa_order_id_uniq` (`WHERE medusa_order_id IS NOT NULL AND medusa_order_id != ''`), `medusa_display_id`, `medusa_coupon_code` y `medusa_payment_ref` (referencia de Bold u otra pasarela). Los 103 pedidos existentes quedan con los cuatro campos en `NULL`.
- **Datos** (`data/suplein_web_data.xml`, `noupdate`): equipo de ventas **Web** (`crm_team_web`) y producto de servicio **`SUPLEIN-ENVIO`** (`product_suplein_envio`: sin impuestos, no publicable, no genera puntos).
- **Endpoint `POST /suplein/medusa/v1/orders/create`**: firma HMAC-SHA256 con ventana ±5 min, cuerpo máx. 64 KB e idempotencia doble: por `event_id` (bandeja de entrada) y por `medusa_order_id` (índice único; otro evento con el mismo pedido responde `200` «ya registrado» sin crear otra orden ni duplicar puntos). Cuerpo:
  `{"event_id", "event_type": "order.created", "order": {"id": "order_...", "display_id", "currency_code": "cop", "customer": {... como en customers/upsert ...}, "items": [{"sku", "quantity", "unit_price"}], "shipping_total", "total", "coupon_code", "payment_ref"}}`.
  `unit_price` es el **precio final cobrado por unidad** (con el cupón ya aplicado). `400` si el payload es inválido: moneda distinta de COP, SKU con formato inválido, cantidades fuera de 1–1000, montos negativos, o `total` ≠ Σ líneas + envío (tolerancia de 1 COP).
  Flujo, todo o nada dentro de un savepoint (nunca queda un pedido parcial ni un contacto suelto):
  1. Contacto con el mismo servicio de la Fase 3. Si es ambiguo → evento en **revisión** (`409`) y no se crea la orden.
  2. Cada línea por SKU (`default_code`, `sale_ok`). Un SKU inexistente o no vendible → evento en **error** (`500`; el reintento de Medusa se reprocesa cuando el SKU exista).
  3. `price_unit` = precio final cobrado, `discount = 0`.
  4. Bodega **BQ** y equipo **Web**; `client_order_ref = "Web #<display_id>"`, `origin = "Medusa"`.
  5. Si `shipping_total > 0` → línea `SUPLEIN-ENVIO` sin impuestos.
  6. Se comprueba que `amount_total` de Odoo sea igual a lo cobrado (±1 COP) y se confirma (`action_confirm`). Eso dispara la entrega desde BQ con reserva, la activación Premium si incluye `SUPLEIN-PREMIUM-ANUAL` (antes de los puntos, así esa orden ya gana 1,5x), la compra de puntos de `suplein_puntos` (sin servicios ni envío) y el seguimiento de `suplein_reventa`.
  7. Se encola el nuevo disponible web de los SKUs publicables (desde la Fase 7, total de todas las bodegas; las reservas lo reducen) y el estado `confirmed` del pedido.
- **IVA sin duplicar**: los productos del catálogo tienen «19% IVA» **excluido del precio**; aplicado tal cual sumaría el 19 % encima de lo cobrado. En cada línea web, un impuesto con precio incluido se conserva y uno excluido se reemplaza por su **gemelo con precio incluido** (mismo tipo e importe) si existe en la compañía. Si no existe, como hoy, la línea queda **sin recargo**. Para desglosar el IVA dentro del precio basta crear en Contabilidad un «19% IVA» con *Precio incluido* (puede duplicarse del actual); el puente lo usará automáticamente.
- **Regla de oro (pedidos manuales jamás salen hacia Medusa)**:
  - Un único helper, `sale.order._suplein_es_pedido_medusa()` (`bool(medusa_order_id)`), filtra en la única vía de salida de pedidos (desde la Fase 5, `_suplein_medusa_sincronizar_estado`; ver abajo el formato de `order.status.updated`), siempre como usuario técnico y sin bloquear la operación.
  - La cola de salida rechaza cualquier evento `order.*` sin `medusa_order_id`.
  - Reglas de registro: el usuario técnico solo puede leer, crear y escribir pedidos y líneas con `medusa_order_id` (las órdenes manuales le son invisibles), y solo crear o modificar entregas y movimientos de pedidos web.
  - Probado: crear, confirmar, entregar y cancelar una orden manual no genera ningún evento de pedido.
- **Permisos nuevos del grupo técnico** (mínimos para confirmar como él, sin `sudo()`): `sale.order` y `sale.order.line` (leer, crear, escribir; nunca borrar; solo pedidos web), `stock.picking` y `stock.move` (escritura solo de pedidos web), solo lectura de reglas de abastecimiento, puntos de reorden, tipos de paquete, empaques, impuestos, grupos de impuestos y opciones de venta, `suplein.puntos.movimiento` (solo leer; los movimientos nacen por los flujos internos, SEC-02) y `suplein.reventa.seguimiento` (leer, crear, escribir). Sigue sin poder crear ni modificar `stock.quant`, borrar pedidos ni pertenecer a grupos de Ventas, Inventario o Administración.

#### Fase 5: despacho, guía, confirmación de entrega y estado de seguimiento web

Versión `18.0.1.5.0`. No agrega columnas a `sale_order` (el estado web se calcula sin almacenarse) y nunca toca `stock.quant`, movimientos ni ventas.

- **Despacho en `stock.picking`** (formulario de la entrega, junto a *Documento origen*, solo en salidas; columnas opcionales en la lista; búsqueda por guía y filtro *Despachados sin entregar*):
  - `suplein_transportadora` (Servientrega, Coordinadora, Interrapidísimo, Domicilio Barranquilla…) y `suplein_numero_guia`: máximo 64 caracteres; los espacios sobrantes y los saltos de línea se normalizan, y un valor vacío queda en blanco. Con historial en el chatter.
  - `suplein_entregado` y `suplein_entregado_at` (`copy=False`, solo lectura).
  - Botón **Marcar entregado** (con confirmación): visible solo en salidas validadas (`done`) que aún no están entregadas. Registra `suplein_entregado = True` y la fecha/hora. No toca cantidades ni `stock.quant` (probado). Si la salida no está validada o es una recepción, da error; pulsarlo otra vez no hace nada. Lo usan quienes pueden editar entregas (Inventario o Ventas); el portal no.
- **Estado de seguimiento `sale.order.suplein_web_status`** (calculado, no almacenado; pestaña *Tienda web (Medusa)* junto con la transportadora y la guía del último despacho que las tenga). Solo cuentan las salidas no canceladas:
  - `recibido`: borrador o presupuesto enviado.
  - `confirmado`: confirmada, sin reserva.
  - `preparando`: alguna salida reservada (`assigned`) o un despacho parcial.
  - `despachado`: todas las salidas validadas.
  - `entregado`: todas validadas y marcadas como entregadas.
  - `cancelado`.
- **`order.status.updated`** (sustituye los eventos de la Fase 4; solo pedidos con `medusa_order_id`): `sale.order._suplein_medusa_sincronizar_estado()` es la **única vía** de salida de pedidos. Primero filtra con `_suplein_es_pedido_medusa()` y después, como usuario técnico, compara con el último evento encolado del pedido: solo encola si cambió `status`, `carrier`, `tracking_number` o `delivered_at`. Payload, sin datos del cliente:
  `{"medusa_order_id", "odoo_order", "status": "received|confirmed|preparing|shipped|delivered|cancelled", "carrier": "…"|null, "tracking_number": "…"|null, "delivered_at": "AAAA-MM-DDTHH:MM:SSZ"|null, "updated_at": "…Z", "revision": n}`.
  `dedupe_key = order:<medusa_order_id>:r<revisión>:<status>`; las revisiones anteriores aún no enviadas quedan *descartadas*, porque Medusa solo necesita la última foto. Disparadores: confirmar o cancelar la orden, reservar o liberar (`stock.move._action_assign`, `do_unreserve`), validar la salida, cargar o corregir transportadora o guía y **Marcar entregado**. Además, el cron *SUPLEIN: estado de seguimiento de pedidos web hacia Medusa* (cada 30 min) revisa los pedidos web abiertos por si alguna reserva ocurrió sin disparador. Nunca bloquea la operación de bodega o ventas.
- **Aislamiento probado**: cargar guía, validar y marcar como entregado un pedido manual no encola ningún evento `order.*`. El usuario técnico tampoco puede escribir en entregas de pedidos manuales (regla de registro de la Fase 4).

#### Fase 6: puntos en el checkout web (cotización, reserva por carrito y canje estricto)

Versión `18.0.1.6.0`. Nunca reescribe movimientos de `suplein.puntos.movimiento`: un canje web crea **movimientos nuevos** (redención y compra) solo cuando el pedido se crea completo.

- **Reglas sin duplicar**: la cotización arma un pedido **virtual** (`sale.order.new()`, nada se guarda) con las mismas líneas que tendría la orden web (precio final, sin IVA encima) y usa las funciones de `suplein_puntos`: `_suplein_puntos_topes`, `_suplein_puntos_resumen_canje` y `_suplein_puntos_normalizar`. Reglas: 100 pts = $60 COP; tope 15 % del neto en líneas con margen > 30 %; tope 10 % si el margen es ≤ 30 % o el producto no tiene costo; los servicios (membresía, envío, descuento por puntos) no cuentan; los SKUs desconocidos tampoco suman tope. Un test comprueba que el máximo de la cotización es el mismo que da `suplein_puntos` sobre una orden real.
- **Saldo disponible** = saldo del cliente − reservas **activas y no vencidas** de otros carritos. Esto también aplica a los canjes hechos en Odoo (override de `_suplein_puntos_resumen_canje`): el mostrador no puede usar puntos que un carrito web tiene reservados.
- **Modelo `suplein.medusa.points.reservation`** (Ajustes → Integración Medusa → *Reservas de puntos*; lectura para administradores y gerentes de Ventas): `cart_id` (único entre las activas, índice parcial `WHERE state = 'activa'`), `partner_id` (entidad comercial), `points_reserved`, `discount_cop`, `state` (*activa / consumida / liberada / vencida*), `expires_at` (20 minutos) y `order_id`. El cron *SUPLEIN: vencer reservas de puntos de carritos web* (cada 10 min) marca las vencidas; aun antes del cron, una reserva vencida deja de contar.
- **Concurrencia**: reservar y canjear bloquean al cliente (`SELECT id FROM res_partner WHERE id = %s FOR UPDATE`) e incrementan su fila en `suplein.medusa.points.lock` (consulta parametrizada `INSERT … ON CONFLICT DO UPDATE`). Con el aislamiento REPEATABLE READ de Odoo, bloquear una fila que nadie modifica no impide que dos transacciones lean el mismo saldo; actualizar la fila de bloqueo hace que la segunda falle por serialización y Odoo la reintente con la reserva de la primera ya confirmada.
- **Endpoints** (misma firma HMAC-SHA256 con ventana ±5 min, cuerpo máx. 64 KB, sin evento en la bandeja de entrada; `400` payload inválido, `401`, `503`). Las respuestas **nunca** incluyen costos, márgenes, porcentajes ni topes por producto:
  - `POST /suplein/medusa/v1/points/quote` (solo lectura):
    ```json
    {"medusa_customer_id": "cus_01H...", "cart_id": "cart_01H...",
     "items": [{"sku": "PRO-WHE-5LB", "qty": 1, "unit_price": 189000}]}
    ```
    `cart_id` es opcional; `qty` también se acepta como `quantity`; `unit_price` es el neto por unidad ya con cupón. Respuesta `200`:
    ```json
    {"ok": true, "points_balance": 100000, "max_redeemable_points": 55832,
     "max_discount_cop": 33499, "cop_per_100_points": 60, "reserved_for_cart": 0}
    ```
    `reserved_for_cart` solo aparece si se envía `cart_id`. Un cliente desconocido recibe ceros.
  - `POST /suplein/medusa/v1/points/reserve` (crea o actualiza la reserva del carrito; idempotente por `cart_id`):
    ```json
    {"medusa_customer_id": "cus_01H...", "cart_id": "cart_01H...", "points": 30000,
     "items": [{"sku": "PRO-WHE-5LB", "qty": 1, "unit_price": 189000}]}
    ```
    `200 {"ok": true, "cart_id": "...", "points_reserved": 30000, "discount_cop": 18000, "expires_at": "2026-12-03T18:00:00Z", "points_balance": 70000}`. Errores:
    - `404 {"error": "customer_not_found"}`.
    - `409` con `error` igual a:
      - `points_not_available` (excede el saldo disponible o el tope del carrito; incluye `points_balance`, `max_redeemable_points` y `max_discount_cop` para reintentar);
      - `points_not_normalized` (los puntos no dan un valor exacto en COP, p. ej. 101; incluye los mismos tres valores);
      - `cart_already_ordered` (sin valores adicionales);
      - `cart_belongs_to_other_customer` (sin valores adicionales).
  - `POST /suplein/medusa/v1/points/release` (idempotente):
    `{"cart_id": "cart_01H...", "medusa_customer_id": "cus_01H..."}` (el cliente es opcional; si se envía y no coincide → `409 cart_belongs_to_other_customer`). Respuesta: `200 {"ok": true, "cart_id": "...", "released": true|false}`.
- **`/orders/create` con canje** (campos opcionales del objeto `order`):
  ```json
  {"event_id": "evt_01H...", "event_type": "order.created",
   "order": {"id": "order_01H...", "display_id": 1001, "currency_code": "cop",
             "customer": {"id": "cus_01H...", "email": "...", "first_name": "...", "last_name": "...", "phone": "..."},
             "items": [{"sku": "PRO-WHE-5LB", "quantity": 1, "unit_price": 90000},
                       {"sku": "CRE-MON-300G", "quantity": 1, "unit_price": 100000}],
             "shipping_total": 12000,
             "points_redeemed": 30000, "points_discount_cop": 18000, "cart_id": "cart_01H...",
             "total": 184000,
             "coupon_code": "BIENVENIDO10", "payment_ref": "BOLD-..."}}
  ```
  `total` = Σ líneas + envío − `points_discount_cop` (±1 COP); `points_redeemed` y `points_discount_cop` van juntos (ambos 0 o ambos > 0). Si no se cumple → `400`.
  **Modo estricto, sin recortes silenciosos**: bloquea al cliente y exige que:
  1. `points_discount_cop` sea exactamente `floor(points × 60 / 100)` y que los puntos estén normalizados;
  2. si hay reserva activa del `cart_id`, sea del mismo cliente y por los mismos puntos (una reserva ya consumida no se reutiliza);
  3. los puntos no excedan el saldo disponible (contando la reserva del propio carrito) ni el tope por margen **del pedido**.
  Si algo no cuadra, el evento queda en **revisión** (`409`): no se crea la orden, ni movimientos, ni se consume la reserva, y el resumen solo dice el motivo y las cifras, sin datos personales.
  Si cuadra:
  1. se aplica el canje con `suplein_puntos` (línea `SUPLEIN-PUNTOS-DESCUENTO` sin impuestos y movimiento de redención) y se exige que no haya recorte;
  2. la reserva queda `consumida` y enlazada a la orden;
  3. se comprueba que `amount_total` coincide con lo cobrado y se confirma la orden.
  Los puntos ganados se calculan sobre el **neto pagado** sin servicios ni envío. Ejemplo: 90.000 + 100.000 − 18.000 = 172.000 → 8.500 pts. El nuevo saldo sale en `customer.state.updated`.
- **Permisos**: el grupo técnico puede leer, crear y escribir reservas (nunca borrarlas) y solo leer `suplein.medusa.points.lock`, que se escribe únicamente por la consulta parametrizada de bloqueo. Vendedores, portal y público no acceden a ninguno de los dos.

#### Fase 7: stock total de todas las bodegas, pedidos web pendientes de pago y reventa automática

Versión `18.0.1.7.0`, tras la primera prueba real contra Medusa v2. Agrega una sola columna (`sale_order.medusa_payment_status`, sin valor por defecto: los pedidos existentes quedan en `NULL`) y no reescribe ventas, quants, puntos ni seguimientos existentes.

- **Disponible web = todas las bodegas** (reemplaza la regla «solo `BQ/Existencias`»): Σ(`quantity` − `reserved_quantity`) de los quants en **todas las ubicaciones internas** (`usage = 'internal'`, incluidas sububicaciones y ubicaciones internas archivadas) de las **bodegas activas** de la compañía (hoy `BQ` y `RM`), menos lotes vencidos libres y stock de seguridad; mínimo 0. Se leen los quants directamente, así ningún contexto heredado reduce el alcance. Validar un traslado que entra o sale de cualquier ubicación interna encola el cambio (un traslado BQ → RM no cambia el total y no encola nada).
- **Alcance**: productos activos, **vendibles** (`sale_ok`), con SKU y `suplein_publicar_web` (marcado por defecto en todo almacenable; hoy los 83). Un producto que deja de ser vendible se retira (`publish: false`).
- **Payload** `catalog.sku.updated`: `{"sku", "publish", "available", "price", "price_cop", "currency": "COP", "location": "all_internal", "revision", "promo_price_cop", "promo_ends_at"}`. `price_cop` = `list_price` (+ `price_extra`) en COP entero (siempre el regular); `price` se conserva por compatibilidad. `promo_price_cop` = `suplein_promo_price` (+ `price_extra`) en COP entero si la promoción está vigente (precio > 0 y sin fecha límite o `suplein_promo_end_date` futura), si no `null`; `promo_ends_at` = fecha límite ISO-8601 UTC (`2026-12-31T04:59:00Z`) o `null`. Al vencer, el cron de 10 min encola la revisión con `promo_price_cop: null`; editar los campos en Odoo encola de inmediato. Sin fecha límite la promoción es indefinida; fecha sin precio no se admite.
- **Botón *Sincronizar catálogo/stock a outbox***: ahora **republica todos** los SKUs vendibles con su `price_cop` y `available` total, cambien o no (una revisión nueva por SKU). El cron de 10 minutos sigue siendo incremental. Tras desplegar, usar el botón una vez para que Medusa reciba el nuevo total de todos los SKUs.
- **`payment_status` en `POST /orders/create`** (opcional; `"pending"` o `"captured"`, por defecto `"captured"`; cualquier otro valor → `400`):
  - `captured`: igual que antes (crea y confirma).
  - `pending`: valida cliente, líneas, IVA, total y canje exactamente igual, pero deja la orden en **cotización (`draft`)** con *Estado del pago web* = **Pendiente por confirmar pago**: aviso amarillo en el formulario, columna *Pago web* en las listas de cotizaciones y pedidos y filtro *Web pendientes por confirmar pago*. Sin entrega, sin reserva de stock, sin puntos de compra, sin Premium, sin reventa y sin `order.status.updated` hasta el pago.
  - **Canje de puntos en un pedido pendiente**: se aplica ya a la cotización (redención en el libro y reserva del carrito `consumida`), así esos puntos no se pueden gastar dos veces mientras se espera el pago, a diferencia de dejar viva la reserva, que vence a los minutos. Si el pago no llega, **cancelar** la cotización devuelve exactamente lo canjeado (reverso de `suplein_puntos`, una sola vez).
  - **Confirmar el pago**: Medusa reenvía el mismo pedido con **otro `event_id`** y `"payment_status": "captured"` → se confirma **la misma** orden (nunca otra) si su total sigue cuadrando ±1 COP; si no cuadra, o si la cotización ya fue cancelada en Odoo, el evento queda en **revisión** (`409`). También se puede confirmar a mano en Ventas tras verificar el pago: en ambos casos el estado pasa a *Pago confirmado*.
- **Reventa automática (`suplein_reventa`)**: el módulo crea `suplein.reventa.seguimiento` (cliente comercial, producto, orden y línea, fecha de compra = fecha del pedido, unidades) por cada línea confirmada con *Número de servicios* > 0 al llamar a `sale.order.action_confirm`, con unicidad por línea (`sale_order_line_unique`). Los pedidos web se registran así al confirmarse (al crearlos si llegan `captured`, al confirmar el pago si llegan `pending`) como el usuario técnico. Además, cada reenvío del mismo pedido vuelve a pasar por el registro, que es idempotente: completa líneas que faltaban (p. ej. un producto que no tenía servicios) y nunca duplica. El resultado del evento indica cuántos seguimientos tiene la orden (`reventa: N`).

**Embajadores (Bloque 1)** — reglas en `suplein_embajadores`; aquí solo la sincronización.

- **Salida `ambassador.updated`** al aprobar, pausar, rechazar o cambiar usuario, código, nombre público, descuento o comisión. `dedupe_key = ambassador:<id>:r<revisión>`; las revisiones sin enviar quedan *descartadas*. Payload: `{"ambassador_id", "medusa_customer_id" (o null), "email", "slug", "previous_slugs", "coupon_code", "previous_coupon_codes", "display_name", "state", "commission_rate", "discount_percent", "revision"}`. Un cron diario reenvía si la foto cambió sin disparador (p. ej. venció un alias) y el botón *Reenviar a la tienda* la fuerza. Medusa debe soportar este evento antes de aprobar embajadores en producción: si responde error, la cola lo descarta tras 12 intentos.
- **Endpoints** (misma firma HMAC):
  - `POST /suplein/medusa/v1/ambassadors/apply` — evento idempotente `ambassador.applied`: `{"event_id", "event_type", "customer": {… como en customers/upsert …}, "application": {"desired_slug", "display_name", "instagram_handle", "tiktok_handle", "city", "whatsapp_phone", "notes"}}`. Crea la solicitud *Pendiente*. Si el usuario pedido no está libre, la solicitud entra igual y lo define quien aprueba. No cambia a un embajador ya aprobado.
  - `POST /suplein/medusa/v1/ambassadors/visit` — `{"slug", "visitor_hash", "landing_path"}` → `200 {"ok", "slug", "coupon_code", "unique"}` (con el usuario vigente aunque se entre por un alias) o `404 ambassador_not_found`. `visitor_hash`: hash diario de 32 a 128 caracteres hex o base64url; de la ruta se descarta la consulta.
  - `POST /suplein/medusa/v1/ambassadors/username` — `{"medusa_customer_id", "slug"}` → `200 {"ok", "slug", "coupon_code", "display_name", "previous_slugs", "next_change_at"}`; `400 slug_invalid | slug_reserved`, `404 ambassador_not_found`, `409 slug_taken | not_active`, `429 cooldown` con `next_change_at`. Espera entre cambios: 7 días (*Compañía → Embajadores*). Medusa debe enviar el id del cliente **autenticado**.
  - `POST /suplein/medusa/v1/ambassadors/summary` (solo lectura, para `/cuenta`) — `{"medusa_customer_id"}` o `{"email", "email_verified": true}`; si llegan ambos manda el id, y el correo solo encuentra fichas ya enlazadas con Medusa. No es embajador → `200 {"ok": true, "is_ambassador": false}`. Lo es (en cualquier `state`) → `{"ok", "is_ambassador": true, "state", "slug", "coupon_code", "display_name", "commission_rate", "discount_percent", "can_change_username", "next_username_change_at", "stats": {"visits", "orders", "conversion_rate", "pending_cop", "approved_cop", "paid_cop"}, "recent_commissions": [{"date", "order_ref", "source", "base_cop", "rate", "commission_cop", "state"}]}` con las últimas 20 comisiones, sin datos del comprador. **Solo cuenta pedidos web**: las comisiones de ventas manuales se consultan en Odoo.
    Solo si `state` es `active` añade `"monthly_score": {"period", "period_label", "score_percent", "threshold_percent", "eligible_for_redemption", "redemption_state" (`none`/`redeemed`), "ondemand_requested", "criteria": {"stories", "collabs", "visits": {"current", "target", "points", "max_points"}, "orders": {"current", "pending", "points_per_order", "points", "base_weight"}, "ondemand": {"required", "current", "target", "points", "max_points"}}}` con el mes en curso (hora de Colombia). `points` va con 2 decimales y `score_percent` con 1. Consultarlo nunca crea registros.
- **Atribución en `orders/create`**: campos opcionales `order.ambassador_slug` y `order.ambassador_visitor_hash` (los de la cookie). Si `coupon_code` es de un embajador activo, manda sobre el enlace. Un valor inválido o desconocido se ignora: **nunca** rechaza un pedido pagado. La comisión existe desde que llega el pedido, también si está pendiente de pago.
- **Permisos del usuario técnico**: lee todos los embajadores, solo escribe los enlazados con Medusa, solo lee su constancia mensual y solo ve comisiones de pedidos web (`ir.rule`); sin acceso a liquidaciones ni a datos de pago.

#### Fase 2A: cuenta del cliente (teléfono con OTP, historial, misiones, referidos y cumpleaños)

Versión `18.0.1.13.1`. No modifica pedidos, `stock.quant` ni movimientos de puntos existentes: cada premio es un movimiento nuevo de tipo `ajuste`.

- **Endpoints** (`POST` bajo `/suplein/medusa/v1/`, misma firma HMAC, ventana ±5 min y límite de cuerpo). Medusa siempre debe enviar el id del cliente **autenticado**. Cuerpo inválido → `400`.
  - `customers/phone-lookup` — `{"phone", "medusa_customer_id"}` → `200 {"ok", "status", "requires_otp"}` con `status` `not_found`, `already_linked_self` (añade `phone_verified`), `match_unlinked` (`requires_otp: true`), `conflict_linked_other` o `ambiguous`. `400 invalid_phone` si no es un celular colombiano. Nunca devuelve datos del contacto encontrado.
  - `customers/phone-link` — `{"medusa_customer_id", "phone", "otp_verified", "email"?, "name"?}`. Enlaza la cuenta web al contacto histórico con ese celular y devuelve `linked`, `merged_from_provisional`, `phone_verified`, `points_balance`, `is_premium`, `premium_until` y `profile`. Errores: `403 otp_required`, `409 phone_already_linked | phone_ambiguous | manual_review_required`.
  - `customers/orders-history` — `{"medusa_customer_id", "limit"?}` (20 por defecto, máx. 50): pedidos web y ventas manuales confirmados o cancelados, sin costos, márgenes ni notas. Solo lectura: los pedidos manuales siguen sin salir por la cola.
  - `missions/status` — `{"medusa_customer_id"}`: saldo, código de referido y estado de cada misión (`available`, `claimed`, `locked` con `lock_reason`, `disabled_for_ambassador`).
  - `missions/claim` — `{"medusa_customer_id", "mission_id", "secret_code"?}`. Errores: `409 already_claimed`; `400 invalid_mission | mission_disabled | profile_incomplete | phone_not_verified | delivered_order_required | invalid_channel_code`.
  - `customers/referral/apply` — `{"medusa_customer_id", "referral_code"}`. Errores: `404 referral_code_not_found`; `400 ambassador_code_not_referral | self_referral_not_allowed`; `409 already_referred | has_confirmed_orders`.
- **Enlace por teléfono**: si la cuenta web es *provisional* (sin pedidos, puntos, Premium, embajador ni usuario), se archiva con una nota y el contacto histórico recibe el id de Medusa más el correo, la dirección, el cumpleaños y los referidos que le falten. Si ya tiene algo de eso, no se fusiona: queda un evento *Requiere revisión* (`customer.phone_link`) solo con ids internos.
- **Teléfono verificado** se pierde al cambiar el celular del contacto. La verificación, el código y el referente solo los escriben el puente o un administrador.
- **Misiones** (`suplein.puntos.mision.log`, menú Puntos): `UNIQUE(partner_id, mission_key)` impide cobrar dos veces; las filas no se editan. Puntos, enlaces y código del canal se cambian en Ajustes → Ventas (`suplein.mission.*`); una misión en 0 puntos queda desactivada.

  | Misión | Puntos iniciales | Condición |
  |---|---|---|
  | `profile_complete` | 2.000 | Teléfono verificado, dirección y cumpleaños |
  | `wa_channel` | 1.000 | Teléfono verificado y código secreto del canal |
  | `ig_follow` | 1.000 | Teléfono verificado |
  | `google_review` | 1.500 | Al menos un pedido entregado |
  | `referral` | 5.000 | Automática: se entrega la primera compra del amigo |
  | `birthday` | 3.000 | Automática: cron diario, 8:00 a. m. de Colombia |

- **Referidos**: no hay premio si el referente es embajador activo, si el pedido es de un embajador o si ambos comparten contacto, correo o celular. Cancelar después el pedido del amigo no retira los puntos.
- **Cumpleaños**: una vez al año, a clientes con alguna compra confirmada o con cuenta web y teléfono verificado (si falta, `missions/status` responde `phone_not_verified`). Quien nació el 29 de febrero lo recibe el 28 en años no bisiestos.
- **Ventas migradas** de Odoo Online (bloqueadas, sin despacho y con su referencia original) cuentan como entregadas en el historial y en `google_review`.

```powershell
docker compose exec -T odoo bash -c 'odoo -d suplein_erp -u suplein_medusa_bridge --test-enable --test-tags /suplein_medusa_bridge --stop-after-init --http-port=8079 --gevent-port=8078 --db_host=$HOST --db_port=$PORT --db_user=$USER --db_password=$PASSWORD'
docker compose restart odoo
```

Odoo: <http://localhost:8069>. La Master Password local se consulta directamente en `config/odoo.conf` (clave `admin_passwd`); no se imprime ni se versiona.
