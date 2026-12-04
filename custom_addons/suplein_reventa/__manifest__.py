# -*- coding: utf-8 -*-
{
    "name": "SUPLEIN Seguimiento de Reventa",
    "summary": "Número de servicios (1 servicio = 1 día), registro automático al confirmar ventas y alertas de recompra a 15/7/0 días",
    "version": "18.0.1.5.0",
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
