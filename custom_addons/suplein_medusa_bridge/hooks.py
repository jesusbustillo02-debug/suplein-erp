# -*- coding: utf-8 -*-


def post_init_hook(env):
    """Instalación limpia: fija el estado inicial de `suplein_publicar_web` (solo ese campo)."""
    env["product.template"]._suplein_inicializar_publicar_web()
