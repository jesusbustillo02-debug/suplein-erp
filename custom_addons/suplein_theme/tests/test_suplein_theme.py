from pathlib import Path

from odoo.addons.base.models.assetsbundle import AssetsBundle
from odoo.tests.common import HttpCase, TransactionCase, tagged

from ..hooks import (
    DASHBOARD_ACTION_XMLID,
    DASHBOARD_MENU_XMLID,
    PARAM_HOME_ACTION_ID,
    post_init_hook,
    uninstall_hook,
)


@tagged("post_install", "-at_install")
class TestSupleinTheme(TransactionCase):
    """Pruebas funcionales, de assets y reversibilidad de suplein_theme."""

    def test_01_module_installed_and_static_assets_present(self):
        module = self.env["ir.module.module"].search(
            [("name", "=", "suplein_theme")], limit=1
        )
        self.assertEqual(module.state, "installed")

        module_root = Path(__file__).resolve().parent.parent
        expected_files = [
            "static/description/icon.png",
            "static/src/img/logo-suplein.png",
            "static/src/img/favicon.ico",
            "static/src/img/favicon.png",
            "static/src/scss/primary_variables.scss",
            "static/src/scss/backend.scss",
            "static/src/scss/login.scss",
            "static/src/js/webclient_title.js",
            "static/src/xml/navbar_brand.xml",
        ]
        for rel_path in expected_files:
            file_path = module_root / rel_path
            self.assertTrue(file_path.is_file(), f"Falta el asset requerido: {rel_path}")
            self.assertGreater(
                file_path.stat().st_size, 0, f"El asset está vacío: {rel_path}"
            )

    def test_02_asset_bundles_compile_without_errors(self):
        qweb = self.env["ir.qweb"]
        for bundle_name in ("web.assets_backend", "web.assets_frontend"):
            files, _ = qweb._get_asset_content(bundle_name)
            bundle = AssetsBundle(bundle_name, files, env=self.env)
            css_attachment = bundle.css()
            js_attachment = bundle.js()
            self.assertTrue(
                css_attachment, f"Falló la compilación CSS de {bundle_name}"
            )
            self.assertTrue(
                js_attachment, f"Falló la compilación JS de {bundle_name}"
            )

        backend_files, _ = qweb._get_asset_content("web.assets_backend")
        backend_urls = [f.get("url", "") for f in backend_files]
        self.assertIn(
            "/suplein_theme/static/src/scss/backend.scss",
            backend_urls,
        )
        self.assertIn(
            "/suplein_theme/static/src/js/webclient_title.js",
            backend_urls,
        )

    def test_03_home_action_configured_only_for_human_internal_users(self):
        dashboard_action = self.env.ref(DASHBOARD_ACTION_XMLID, raise_if_not_found=False)
        self.assertTrue(
            dashboard_action,
            f"No se encontró la acción esperada {DASHBOARD_ACTION_XMLID}",
        )

        admin_user = self.env["res.users"].search(
            [("login", "=", "contacto@suplein.com")], limit=1
        )
        if admin_user:
            self.assertEqual(
                admin_user.action_id.id,
                dashboard_action.id,
                "El usuario administrador humano debe iniciar en Tableros.",
            )

        for tech_login in ("medusa_bridge_integration", "whatsapp_orders_integration"):
            tech_user = self.env["res.users"].search(
                [("login", "=", tech_login)], limit=1
            )
            if tech_user:
                self.assertNotEqual(
                    tech_user.action_id.id,
                    dashboard_action.id,
                    f"El usuario técnico {tech_login} no debe ser modificado por suplein_theme.",
                )

        dashboard_menu = self.env.ref(DASHBOARD_MENU_XMLID, raise_if_not_found=False)
        if dashboard_menu:
            self.assertEqual(dashboard_menu.sequence, 1)

    def test_04_uninstall_hook_reverts_cleanly_without_touching_history(self):
        orders_before = self.env["sale.order"].search_count([])
        partners_before = self.env["res.partner"].search_count([])

        dashboard_action = self.env.ref(DASHBOARD_ACTION_XMLID, raise_if_not_found=False)
        self.assertTrue(dashboard_action)

        # Ejecutar uninstall_hook dentro de la transacción de prueba (se revierte al finalizar)
        uninstall_hook(self.env)

        remaining = self.env["res.users"].search(
            [("action_id", "=", dashboard_action.id)]
        )
        self.assertFalse(
            remaining,
            "uninstall_hook debe limpiar action_id en los usuarios configurados.",
        )
        self.assertFalse(
            self.env["ir.config_parameter"].get_param(PARAM_HOME_ACTION_ID)
        )

        # Reaplicar post_init_hook verifica idempotencia
        post_init_hook(self.env)
        self.assertEqual(
            self.env["ir.config_parameter"].get_param(PARAM_HOME_ACTION_ID),
            str(dashboard_action.id),
        )
        self.assertEqual(self.env["sale.order"].search_count([]), orders_before)
        self.assertEqual(self.env["res.partner"].search_count([]), partners_before)


@tagged("post_install", "-at_install")
class TestSupleinThemeHttp(HttpCase):
    """Pruebas HTTP de la pantalla /web/login con identidad SUPLEIN."""

    def test_login_page_branding_and_no_odoo_footer(self):
        response = self.url_open("/web/login")
        self.assertEqual(response.status_code, 200)

        body = response.text
        self.assertIn("o_suplein_login", body)
        self.assertIn("/suplein_theme/static/src/img/logo-suplein.png", body)
        self.assertIn("/suplein_theme/static/src/img/favicon.ico", body)
        self.assertNotIn("Powered by", body)
        self.assertNotIn("Desarrollado por", body)
        self.assertNotIn("https://www.odoo.com", body)
