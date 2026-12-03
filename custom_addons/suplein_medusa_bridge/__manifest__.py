# -*- coding: utf-8 -*-
{
    "name": "SUPLEIN Puente Medusa v2",
    "summary": "Base del puente Odoo 18 ↔ Medusa v2: autenticación HMAC-SHA256 con anti-replay, "
               "bandeja de entrada idempotente y cola de salida con reintentos (backoff exponencial)",
    "version": "18.0.1.0.0",
    "category": "Technical",
    "author": "SUPLEIN",
    "license": "LGPL-3",
    "depends": ["base"],
    "external_dependencies": {"python": ["requests"]},
    "data": [
        "security/suplein_medusa_bridge_security.xml",
        "security/ir.model.access.csv",
        "views/suplein_medusa_views.xml",
        "data/ir_cron_data.xml",
    ],
    "installable": True,
    "application": False,
}
