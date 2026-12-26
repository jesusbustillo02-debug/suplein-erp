---
name: odoo-18-dev
description: Estándares de desarrollo de módulos Odoo 18 Community para suplein-erp (custom_addons/suplein_*). Úsala al crear o modificar modelos, vistas, seguridad, datos o tests, y al instalar/actualizar módulos con Docker.
---

# Desarrollo Odoo 18 — SUPLEIN

## Regla de oro
**Nunca modificar el core de Odoo ni addons OCA.** Solo extender con `_inherit` (y `_inherits` cuando aplique) desde módulos `suplein_*` en `custom_addons/`.

## Estructura estándar de un módulo
```
custom_addons/suplein_<nombre>/
├── __init__.py
├── __manifest__.py        # 'version': '18.0.x.y.z', 'license': 'LGPL-3'
├── models/__init__.py
├── models/*.py
├── views/*.xml
├── security/ir.model.access.csv   # obligatorio para todo modelo nuevo
├── security/*.xml                 # grupos y reglas ir.rule
├── data/*.xml
└── tests/__init__.py, test_*.py
```
Prefijo obligatorio `suplein_` en el nombre técnico del módulo y en modelos propios (`suplein.xxx`).

## Sintaxis obligatoria Odoo 18
- Vistas de lista: `<list>` (**nunca** `<tree>`); `view_mode="list,form"`.
- Condicionales con atributos directos: `invisible="state != 'draft'"`, `readonly="..."`, `required="..."`. **Prohibido** `attrs` y `states`.
- Formularios con historial: `<chatter/>` (no el bloque `oe_chatter` antiguo).
- Productos almacenables: `type='consu'` + `is_storable=True`. **Ya no** existen `type='product'` ni `detailed_type`.
- Servicios (p. ej. `suplein-premium`): `type='service'`.
- Moneda por defecto COP; no asumir Facturación Electrónica DIAN.

## Pruebas
Todo módulo nuevo lleva tests (`TransactionCase`, `@tagged('post_install', '-at_install')`). Nada se da por bueno sin pasar tests en local.

## Comandos Docker diarios
```
# Instalar / actualizar módulo
docker compose exec odoo odoo -d suplein_erp -i <modulo> --stop-after-init
docker compose exec odoo odoo -d suplein_erp -u <modulo> --stop-after-init

# Tests
docker compose exec odoo odoo -d suplein_erp -u <modulo> --test-enable --test-tags /<modulo> --stop-after-init

# Logs
docker compose logs -f --tail=200 odoo
```
Tras cambios Python: `docker compose restart odoo`.
