# -*- coding: utf-8 -*-
{
    "name": "SUPLEIN Pedidos WhatsApp (BuilderBot)",
    "summary": "Recibe pedidos del bot de WhatsApp por HTTP POST y los guarda como cotizaciones "
               "en borrador (sale.order) con el canal de origen (utm.source).",
    "version": "18.0.1.0.1",
    "category": "Sales",
    "author": "SUPLEIN",
    "license": "LGPL-3",
    "depends": ["base", "product", "sale", "utm", "suplein_variantes"],
    "data": [
        "security/suplein_whatsapp_orders_security.xml",
    ],
    "installable": True,
    "application": False,
}
