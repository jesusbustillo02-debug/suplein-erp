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

_Pendiente: se completará en el Paso 0.3._
