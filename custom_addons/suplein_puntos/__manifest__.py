# -*- coding: utf-8 -*-
{
    "name": "SUPLEIN Puntos por Compra",
    "summary": "Puntos por compra (COP) con multiplicador Suplein Premium y libro de movimientos trazable",
    "version": "18.0.1.0.0",
    "category": "Sales/Sales",
    "author": "SUPLEIN",
    "license": "LGPL-3",
    "depends": ["base", "sale", "contacts"],
    "data": [
        "security/ir.model.access.csv",
        "security/suplein_puntos_security.xml",
        "views/suplein_puntos_views.xml",
        "views/res_partner_views.xml",
        "views/res_company_views.xml",
    ],
    "installable": True,
    "application": False,
}
