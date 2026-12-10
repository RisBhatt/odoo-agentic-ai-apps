# -*- coding: utf-8 -*-
from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    mrp_intel_ai_enabled = fields.Boolean(
        string='Enable AI Explanations',
        config_parameter='mrp_intelligence_agent.ai_enabled',
        default=True,
        help='Disable external AI features globally while keeping all deterministic MRP readiness, shortage, and standard Odoo workflows operational.',
    )
    mrp_intel_default_provider_id = fields.Many2one(
        'mrp.intelligence.provider',
        string='Default AI Provider',
        config_parameter='mrp_intelligence_agent.default_provider_id',
    )
    mrp_intel_default_horizon_days = fields.Integer(
        string='Default Planning Horizon (Days)',
        config_parameter='mrp_intelligence_agent.default_horizon_days',
        default=14,
    )
    mrp_intel_capacity_overload_pct = fields.Float(
        string='Work Center Overload Threshold (%)',
        config_parameter='mrp_intelligence_agent.capacity_overload_pct',
        default=95.0,
    )
