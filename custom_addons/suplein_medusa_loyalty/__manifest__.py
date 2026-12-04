# -*- coding: utf-8 -*-
{
    "name": "SUPLEIN Puente Medusa + Lealtad de Odoo",
    "summary": "Los pedidos web de Medusa no pasan por los programas de cupones/lealtad de Odoo",
    "version": "18.0.1.0.0",
    "category": "Hidden",
    "author": "SUPLEIN",
    "license": "LGPL-3",
    "depends": ["suplein_medusa_bridge", "sale_loyalty"],
    "data": [
        "security/ir.model.access.csv",
        "security/suplein_medusa_loyalty_security.xml",
    ],
    "installable": True,
    "application": False,
    "auto_install": True,
}
