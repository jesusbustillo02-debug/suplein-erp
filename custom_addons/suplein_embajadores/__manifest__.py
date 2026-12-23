# -*- coding: utf-8 -*-
{
    "name": "SUPLEIN Embajadores",
    "summary": "Programa de embajadores: solicitudes, enlaces /e/<usuario>, códigos, visitas, comisiones "
               "por venta entregada, liquidaciones y constancia mensual para canje de producto",
    "version": "18.0.1.1.0",
    "category": "Sales/Sales",
    "author": "SUPLEIN",
    "license": "LGPL-3",
    "depends": ["base", "mail", "sale", "sales_team"],
    "data": [
        "security/ir.model.access.csv",
        "security/suplein_embajadores_security.xml",
        "data/suplein_embajadores_data.xml",
        "views/suplein_embajador_visita_views.xml",
        "views/suplein_embajador_comision_views.xml",
        "views/suplein_embajador_liquidacion_views.xml",
        "wizard/suplein_embajador_canje_wizard_views.xml",
        "views/suplein_embajador_mes_views.xml",
        "views/suplein_embajador_views.xml",
        "views/res_company_views.xml",
        "views/sale_order_views.xml",
        "views/suplein_embajadores_menus.xml",
    ],
    "installable": True,
    "application": False,
}
