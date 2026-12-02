# -*- coding: utf-8 -*-
{
    "name": "SUPLEIN Seguimiento de Reventa",
    "summary": "Estimación de consumo de suplementos y seguimiento de recompra por cliente",
    "version": "18.0.1.0.0",
    "category": "Sales/Sales",
    "author": "SUPLEIN",
    "license": "LGPL-3",
    "depends": ["base", "sale", "contacts", "product"],
    "data": [
        "security/ir.model.access.csv",
        "views/product_template_views.xml",
        "views/suplein_reventa_views.xml",
        "data/ir_cron_data.xml",
    ],
    "installable": True,
    "application": False,
}
