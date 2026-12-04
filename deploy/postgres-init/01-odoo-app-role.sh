#!/usr/bin/env bash
# Crea el rol de aplicación de Odoo SIN superusuario (auditoría 5.1, SEC-07).
# Lo ejecuta la imagen oficial de PostgreSQL solo en el primer arranque (volumen vacío).
# Para una BD ya existente, ver README → «Producción: rol de BD sin superusuario».
# No imprime contraseñas: viajan como variables de psql (%L las escapa) solo durante el init.
set -euo pipefail

: "${ODOO_DB_USER:?falta ODOO_DB_USER}"
: "${ODOO_DB_PASSWORD:?falta ODOO_DB_PASSWORD}"

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
     -v app_user="$ODOO_DB_USER" -v app_pass="$ODOO_DB_PASSWORD" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEROLE NOREPLICATION NOCREATEDB PASSWORD %L',
              :'app_user', :'app_pass')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_user') \gexec
SELECT format('CREATE DATABASE suplein_erp OWNER %I ENCODING ''UTF8'' TEMPLATE template0', :'app_user')
 WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'suplein_erp') \gexec
SQL
