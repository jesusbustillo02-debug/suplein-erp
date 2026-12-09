# -*- coding: utf-8 -*-
{
    "name": "SUPLEIN SMS Marketing",
    "summary": "Plantillas, envío individual, campañas por lotes, historial y métricas de SMS (LabsMobile)",
    "version": "18.0.1.0.0",
    "category": "Marketing",
    "author": "SUPLEIN",
    "license": "LGPL-3",
    "depends": ["base", "mail", "contacts", "sales_team", "suplein_puntos", "suplein_reventa"],
    "data": [
        "security/ir.model.access.csv",
        "security/suplein_sms_security.xml",
        "views/suplein_sms_template_views.xml",
        "views/suplein_sms_campaign_views.xml",
        "views/suplein_sms_log_views.xml",
        "views/suplein_sms_dashboard_views.xml",
        "views/suplein_sms_wizard_views.xml",
        "views/res_partner_views.xml",
        "views/suplein_sms_menus.xml",
        "data/ir_cron_data.xml",
    ],
    "installable": True,
    "application": True,
}
