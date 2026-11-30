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

Odoo: <http://localhost:8069>. La Master Password local se consulta directamente en `config/odoo.conf` (clave `admin_passwd`); no se imprime ni se versiona.
