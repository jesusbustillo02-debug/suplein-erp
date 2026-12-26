{
    "name": "SUPLEIN Tema Visual",
    "version": "18.0.1.0.0",
    "summary": "Identidad visual SUPLEIN (Híbrido Profesional) e inicio automático en Tableros",
    "description": (
        "Módulo 100 % visual y reversible que aplica la paleta negro/dorado de SUPLEIN "
        "al login y barra superior de Odoo 18 Community, conserva fondos claros en vistas "
        "operativas y configura el módulo Tableros como pantalla de inicio para usuarios "
        "internos humanos."
    ),
    "category": "Themes/Backend",
    "author": "SUPLEIN",
    "license": "LGPL-3",
    "depends": ["web"],
    "data": [
        "views/webclient_templates.xml",
    ],
    "assets": {
        "web._assets_primary_variables": [
            ("prepend", "suplein_theme/static/src/scss/primary_variables.scss"),
        ],
        "web.assets_backend": [
            "suplein_theme/static/src/scss/backend.scss",
            "suplein_theme/static/src/xml/navbar_brand.xml",
            "suplein_theme/static/src/js/webclient_title.js",
        ],
        "web.assets_frontend": [
            "suplein_theme/static/src/scss/login.scss",
        ],
    },
    "post_init_hook": "post_init_hook",
    "uninstall_hook": "uninstall_hook",
    "installable": True,
    "application": False,
    "auto_install": False,
}
