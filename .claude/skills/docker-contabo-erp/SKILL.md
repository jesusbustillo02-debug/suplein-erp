---
name: docker-contabo-erp
description: Estándares de infraestructura de suplein-erp - Docker local (odoo:18.0 + postgres:16) y producción en Contabo VPS detrás de Caddy (erp.suplein.com), con hardening y backups. Úsala al tocar docker-compose, odoo.conf, Caddy, puertos o respaldos.
---

# Docker y producción — suplein-erp

## Local
- Imágenes `odoo:18.0` y `postgres:16`, red privada `suplein-erp-network`.
- Puertos solo en loopback: `127.0.0.1:8069`, `127.0.0.1:8072`, `127.0.0.1:5433` (no colisiona con el `5432` de Medusa).
- Secretos en `.env` y `config/odoo.conf` (ignorados por Git); se versionan solo `.env.example` y `config/odoo.conf.example`.

## Producción (Contabo VPS + Caddy, `erp.suplein.com`)
- **Cero puertos de PostgreSQL publicados al host.**
- `odoo.conf`: `list_db = False`, `proxy_mode = True`, `dbfilter = ^suplein_erp$`, `xmlrpc_interface = 127.0.0.1`.
- Caddy: responder 403/404 en `/web/database/*`, `/xmlrpc/*` y `/jsonrpc/*`; cabeceras `Strict-Transport-Security` y `X-Content-Type-Options: nosniff`; *rate limiting* en `/web/login`.
- Backups diarios **cifrados** y fuera del VPS (Cloudflare R2 privado); probar la restauración periódicamente.
- Firewall: solo 80/443 y SSH restringido.
