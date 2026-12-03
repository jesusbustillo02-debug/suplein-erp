# -*- coding: utf-8 -*-
{
    "name": "SUPLEIN Puntos por Compra",
    "summary": "500 puntos por cada $10.000 COP (1,5x Suplein Premium), canje 100 puntos = $60 COP con tope por margen",
    "version": "18.0.2.1.0",
    "category": "Sales/Sales",
    "author": "SUPLEIN",
    "license": "LGPL-3",
    "depends": ["base", "sale", "contacts", "product"],
    "data": [
        "security/ir.model.access.csv",
        "security/suplein_puntos_security.xml",
        "data/product_data.xml",
        "views/suplein_puntos_views.xml",
        "views/res_partner_views.xml",
        "views/res_company_views.xml",
        "views/sale_order_views.xml",
    ],
    "installable": True,
    "application": False,
}
