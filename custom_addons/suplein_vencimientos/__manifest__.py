# -*- coding: utf-8 -*-
{
    "name": "SUPLEIN Vencimientos de Lotes",
    "summary": "Días restantes y alertas preventivas (60/30/15 días, configurables por compañía) para lotes de suplementos",
    "version": "18.0.1.0.0",
    "category": "Inventory/Inventory",
    "author": "SUPLEIN",
    "license": "LGPL-3",
    "depends": ["stock", "product_expiry"],
    "data": [
        "security/ir.model.access.csv",
        "views/res_company_views.xml",
        "views/stock_lot_views.xml",
        "data/ir_cron_data.xml",
    ],
    "installable": True,
    "application": False,
}
