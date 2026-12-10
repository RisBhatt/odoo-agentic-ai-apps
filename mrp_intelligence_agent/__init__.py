# -*- coding: utf-8 -*-
from . import models
from . import wizard


def _uninstall_hook(env):
    """Remove the module's settings (ir.config_parameter keys are not owned by data records)."""
    env['ir.config_parameter'].sudo().search([('key', '=like', 'mrp_intelligence_agent.%')]).unlink()
