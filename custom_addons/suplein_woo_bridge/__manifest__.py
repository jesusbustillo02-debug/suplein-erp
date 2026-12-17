# -*- coding: utf-8 -*-
{
    "name": "SUPLEIN Puente WooCommerce (temporal)",
    "summary": "Sincronización unidireccional Odoo → WooCommerce (suplein.com) por la API REST v3: "
               "precios, promociones, inventario y SKU, con cola de salida, reintentos y modo "
               "simulación (dry_run). Módulo temporal: se desinstala al activar la tienda nueva.",
    "version": "18.0.1.0.0",
    "category": "Technical",
    "author": "SUPLEIN",
    "license": "LGPL-3",
    "depends": ["base", "product", "stock", "sales_team", "sale_management",
                "suplein_variantes", "suplein_medusa_bridge"],
    "external_dependencies": {"python": ["requests"]},
    "data": [
        "security/ir.model.access.csv",
        "data/ir_config_parameter_data.xml",
        "data/ir_cron_data.xml",
        "views/suplein_woo_outbox_views.xml",
        "views/product_views.xml",
    ],
    "installable": True,
    "application": False,
}
