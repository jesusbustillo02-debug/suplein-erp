# -*- coding: utf-8 -*-
{
    "name": "SUPLEIN Métricas y Tablero Comercial",
    "summary": "KPIs de ventas, clientes e inventario (COP) calculados en solo lectura sobre los datos reales",
    "version": "18.0.1.0.0",
    "category": "Sales/Reporting",
    "author": "SUPLEIN",
    "license": "LGPL-3",
    "depends": ["base", "sale", "stock", "contacts"],
    "data": [
        "security/ir.model.access.csv",
        "views/suplein_metrica_views.xml",
        "data/suplein_metrica_data.xml",
    ],
    "installable": True,
    "application": True,
}
