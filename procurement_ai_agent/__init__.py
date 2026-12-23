# -*- coding: utf-8 -*-
from . import models
from . import wizard


def _uninstall_hook(env):
    """Clean up module-owned ir.config_parameter keys on uninstall."""
    env['ir.config_parameter'].sudo().search([
        ('key', '=like', 'procurement_ai_agent.%'),
    ]).unlink()
