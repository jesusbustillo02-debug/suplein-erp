# -*- coding: utf-8 -*-
{
    "name": "SUPLEIN Puente Medusa v2",
    "summary": "Puente Odoo 18 ↔ Medusa v2: autenticación HMAC-SHA256 con anti-replay, bandeja de "
               "entrada idempotente, cola de salida con reintentos, SKU único y sincronización "
               "incremental de stock (todas las bodegas internas) y precio base, alta de clientes y ciclo de "
               "vida de Suplein Premium, ingesta de pedidos web, seguimiento de despachos y canje "
               "de puntos en el checkout, embajadores (enlaces, visitas y atribución), enlace por teléfono con OTP, "
               "historial de pedidos, misiones de puntos, referidos y cumpleaños",
    "version": "18.0.1.13.1",
    "category": "Technical",
    "author": "SUPLEIN",
    "license": "LGPL-3",
    "depends": ["base", "product", "stock", "sale", "sale_stock", "sale_management", "suplein_puntos",
                "suplein_reventa", "suplein_variantes", "suplein_embajadores"],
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
        "views/sale_order_views.xml",
        "views/stock_picking_views.xml",
        "views/suplein_medusa_points_views.xml",
        "views/suplein_embajador_views.xml",
        "views/suplein_puntos_mision_views.xml",
        "views/res_config_settings_views.xml",
        "data/suplein_web_data.xml",
        "data/suplein_misiones_data.xml",
        "data/ir_cron_data.xml",
    ],
    "post_init_hook": "post_init_hook",
    "installable": True,
    "application": False,
}
