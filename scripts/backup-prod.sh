#!/usr/bin/env bash
# Respaldo de PRODUCCIÓN cifrado y fuera del VPS (auditoría 5.1, SEC-06 y SEC-11).
#
#   pg_dump (formato custom) + filestore  ->  tar  ->  age (llave PÚBLICA)  ->  rclone a R2 privado
#
# - No usa el Database Manager (deshabilitado en producción).
# - En el VPS solo vive la llave pública (`deploy/backup-recipients.txt`); la privada se guarda
#   fuera del servidor (gestor de contraseñas / bóveda). Sin ella nadie lee los respaldos robados.
# - Credenciales de R2 solo en la configuración de rclone del VPS (nunca en el repo ni en logs).
# - Uso (cron diario como root en el VPS):  ./scripts/backup-prod.sh
#   Variables opcionales: RCLONE_REMOTE (r2:suplein-erp-backups), RETENCION_LOCAL_DIAS (7).
set -euo pipefail
umask 077

RAIZ="$(cd "$(dirname "$0")/.." && pwd)"
COMPOSE=(docker compose -f "$RAIZ/docker-compose.prod.yml")
DB="suplein_erp"
DESTINO="$RAIZ/backups/prod"
RECIPIENTES="$RAIZ/deploy/backup-recipients.txt"
RCLONE_REMOTE="${RCLONE_REMOTE:-r2:suplein-erp-backups}"
RETENCION_LOCAL_DIAS="${RETENCION_LOCAL_DIAS:-7}"

command -v age >/dev/null || { echo "Falta 'age' (apt install age)." >&2; exit 1; }
command -v rclone >/dev/null || { echo "Falta 'rclone'." >&2; exit 1; }
[ -s "$RECIPIENTES" ] || { echo "Falta $RECIPIENTES con la llave pública age." >&2; exit 1; }

SELLO="$(date -u +%Y%m%dT%H%M%SZ)"
TRABAJO="$(mktemp -d)"
trap 'rm -rf "$TRABAJO"' EXIT
mkdir -p "$DESTINO"

# 1) Base de datos: pg_dump dentro del contenedor (credenciales del propio contenedor).
"${COMPOSE[@]}" exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d '"$DB"' -Fc --no-owner' > "$TRABAJO/$DB.dump"
[ -s "$TRABAJO/$DB.dump" ] || { echo "pg_dump vacío." >&2; exit 1; }

# 2) Filestore (adjuntos e imágenes).
"${COMPOSE[@]}" exec -T odoo tar -C /var/lib/odoo/filestore -cf - "$DB" > "$TRABAJO/filestore.tar"

# 3) Empaquetar, cifrar con la llave pública y verificar integridad.
ARCHIVO="$DESTINO/${DB}_${SELLO}.tar.age"
tar -C "$TRABAJO" -cf - "$DB.dump" filestore.tar | age -R "$RECIPIENTES" -o "$ARCHIVO"
sha256sum "$ARCHIVO" > "$ARCHIVO.sha256"

# 4) Copia fuera del VPS (bucket privado con object lock / retención configurados en R2).
rclone copy "$ARCHIVO" "$RCLONE_REMOTE/" --immutable
rclone copy "$ARCHIVO.sha256" "$RCLONE_REMOTE/" --immutable

# 5) Retención local corta (la larga vive en R2).
find "$DESTINO" -name "${DB}_*.tar.age*" -mtime +"$RETENCION_LOCAL_DIAS" -delete

echo "Respaldo OK: $(basename "$ARCHIVO") ($(du -h "$ARCHIVO" | cut -f1)), copiado a $RCLONE_REMOTE"
