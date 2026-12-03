# -*- coding: utf-8 -*-
{
    "name": "SUPLEIN Puente Medusa v2",
    "summary": "Puente Odoo 18 ↔ Medusa v2: autenticación HMAC-SHA256 con anti-replay, bandeja de "
               "entrada idempotente, cola de salida con reintentos, SKU único y sincronización "
               "incremental de stock (BQ/Existencias) y precio base, alta de clientes y ciclo de "
               "vida de Suplein Premium",
    "version": "18.0.1.3.0",
    "category": "Technical",
    "author": "SUPLEIN",
    "license": "LGPL-3",
    "depends": ["base", "product", "stock", "sale", "suplein_puntos"],
    "external_dependencies": {"python": ["requests"]},
    "data": [
        "security/suplein_medusa_bridge_security.xml",
        "security/ir.model.access.csv",
        "views/suplein_medusa_views.xml",
        "views/suplein_medusa_catalog_views.xml",
        "views/product_template_views.xml",
        "views/res_company_views.xml",
        "views/res_partner_views.xml",
        "views/suplein_medusa_customer_views.xml",
        "data/ir_cron_data.xml",
    ],
    "post_init_hook": "post_init_hook",
    "installable": True,
    "application": False,
}
