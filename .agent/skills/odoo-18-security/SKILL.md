---
name: odoo-18-security
description: Matriz de ciberseguridad para código Odoo 18 de suplein-erp. Úsala al escribir o revisar modelos, ir.model.access, ir.rule, controladores @http.route, SQL, plantillas QWeb, logs o cualquier manejo de secretos.
---

# Seguridad Odoo 18 — Matriz obligatoria

1. **Mínimo privilegio.** Cada modelo nuevo tiene línea en `security/ir.model.access.csv` solo para los grupos que lo necesitan, y `ir.rule` cuando hay datos por compañía/usuario. Nunca conceder acceso a `base.group_public` ni `base.group_portal` sin justificación explícita documentada.
2. **Prohibido `.sudo()` genérico.** Si es estrictamente indispensable, acotarlo a la operación exacta (p. ej. `record.sudo().write({campo: valor})`) y añadir un comentario que explique por qué. Preferir `with_user` con un usuario de servicio de permisos mínimos.
3. **Cero SQL crudo interpolado.** Usar ORM (`search`, `read_group`). Si `cr.execute` es inevitable: solo consultas parametrizadas con `%s` (`cr.execute("... WHERE id = %s", (rid,))`). Nunca f-strings, `.format()` ni `%` de Python sobre la consulta. Identificadores dinámicos con `psycopg2.sql.Identifier`.
4. **XSS en QWeb.** Usar `t-out` / `t-esc` (escapados). Nunca renderizar HTML externo sin sanitizar (`odoo.tools.html_sanitize`); evitar `Markup` sobre datos no confiables.
5. **Controladores `@http.route`.** `auth` siempre explícito (`'user'` por defecto; `'public'` solo con justificación); CSRF activo en formularios web (`csrf=False` solo en webhooks firmados con HMAC); validar estrictamente tipo, longitud y formato del payload; nunca devolver tracebacks ni detalles internos (respuesta genérica + log interno).
6. **Secretos.** Nunca en código, logs, commits, mensajes de error ni respuestas. Se leen de entorno o `config/odoo.conf` (no versionado). Enmascarar valores sensibles al registrar.
7. **Cuentas.** 2FA para administradores; usuario de integración dedicado y sin acceso a la UI.

Antes de dar por terminado un cambio con superficie de ataque, usar la skill `security-audit`.
