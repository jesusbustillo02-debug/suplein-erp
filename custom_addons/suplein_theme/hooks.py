import logging

_logger = logging.getLogger(__name__)

DASHBOARD_ACTION_XMLID = "spreadsheet_dashboard.ir_actions_dashboard_action"
DASHBOARD_MENU_XMLID = "spreadsheet_dashboard.spreadsheet_dashboard_menu_root"

PARAM_HOME_ACTION_ID = "suplein_theme.home_action_id"
PARAM_CONFIGURED_USERS = "suplein_theme.configured_user_ids"
PARAM_PREV_MENU_SEQ = "suplein_theme.prev_dashboard_menu_sequence"

SYSTEM_USER_XMLIDS = (
    "base.user_root",
    "base.default_user",
    "base.public_user",
)

TECHNICAL_LOGIN_TOKENS = (
    "integration",
    "medusa",
    "whatsapp",
    "bot",
    "api",
    "webhook",
    "cron",
)


def _get_system_user_ids(env):
    ids = set()
    for xmlid in SYSTEM_USER_XMLIDS:
        user = env.ref(xmlid, raise_if_not_found=False)
        if user:
            ids.add(user.id)
    return ids


def _is_human_internal_user(user, system_user_ids):
    if not user.active or user.share:
        return False
    if user.id in system_user_ids:
        return False
    if not user.has_group("base.group_user"):
        return False
    login_lower = (user.login or "").strip().lower()
    if any(token in login_lower for token in TECHNICAL_LOGIN_TOKENS):
        return False
    return True


def post_init_hook(env):
    """Configura Tableros como acción de inicio para usuarios internos humanos."""
    dashboard_action = env.ref(DASHBOARD_ACTION_XMLID, raise_if_not_found=False)
    if not dashboard_action:
        _logger.warning(
            "suplein_theme: no se encontró la acción %s; se omite configuración de inicio.",
            DASHBOARD_ACTION_XMLID,
        )
        return

    icp = env["ir.config_parameter"]

    dashboard_menu = env.ref(DASHBOARD_MENU_XMLID, raise_if_not_found=False)
    if dashboard_menu:
        if not icp.get_param(PARAM_PREV_MENU_SEQ):
            icp.set_param(PARAM_PREV_MENU_SEQ, str(dashboard_menu.sequence))
        dashboard_menu.write({"sequence": 1})

    system_user_ids = _get_system_user_ids(env)
    internal_users = env["res.users"].search([("active", "=", True), ("share", "=", False)])
    configured_ids = []

    for user in internal_users:
        if not _is_human_internal_user(user, system_user_ids):
            continue
        # Respetar una acción personalizada distinta si el usuario ya la tenía.
        if not user.action_id or user.action_id.id == dashboard_action.id:
            if user.action_id.id != dashboard_action.id:
                user.write({"action_id": dashboard_action.id})
            configured_ids.append(user.id)

    icp.set_param(PARAM_HOME_ACTION_ID, str(dashboard_action.id))
    icp.set_param(PARAM_CONFIGURED_USERS, ",".join(str(uid) for uid in configured_ids))
    _logger.info(
        "suplein_theme: inicio en Tableros (action_id=%s) configurado para %d usuario(s).",
        dashboard_action.id,
        len(configured_ids),
    )


def uninstall_hook(env):
    """Revierte limpiamente action_id y secuencia de menú al desinstalar suplein_theme."""
    icp = env["ir.config_parameter"]

    home_action_raw = icp.get_param(PARAM_HOME_ACTION_ID)
    if home_action_raw and home_action_raw.isdigit():
        home_action_id = int(home_action_raw)
        users_to_reset = env["res.users"].with_context(active_test=False).search(
            [("action_id", "=", home_action_id)]
        )
        if users_to_reset:
            users_to_reset.write({"action_id": False})

    prev_seq_raw = icp.get_param(PARAM_PREV_MENU_SEQ)
    dashboard_menu = env.ref(DASHBOARD_MENU_XMLID, raise_if_not_found=False)
    if dashboard_menu and prev_seq_raw and prev_seq_raw.isdigit():
        dashboard_menu.write({"sequence": int(prev_seq_raw)})

    for key in (PARAM_HOME_ACTION_ID, PARAM_CONFIGURED_USERS, PARAM_PREV_MENU_SEQ):
        param = icp.search([("key", "=", key)])
        if param:
            param.unlink()

    _logger.info("suplein_theme: configuración visual y de inicio revertida correctamente.")
