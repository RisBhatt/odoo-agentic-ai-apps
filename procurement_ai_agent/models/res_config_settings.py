# -*- coding: utf-8 -*-
from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    pai_ai_enabled = fields.Boolean(
        string='Enable External AI Processing',
        config_parameter='procurement_ai_agent.ai_enabled',
        default=False,
        help='When disabled, the entire Procurement AI workflow operates deterministically and manually with zero external calls.',
    )
    pai_default_provider_id = fields.Many2one(
        'procurement.ai.provider',
        string='Default AI Provider',
        config_parameter='procurement_ai_agent.default_provider_id',
        help='Provider adapter used for summaries and qualitative explanations.',
    )
    pai_allow_draft_tools = fields.Boolean(
        string='Allow User-Confirmed Draft Tools',
        config_parameter='procurement_ai_agent.allow_draft_tools',
        default=True,
        help='Permits draft RFQ creation only after explicit user confirmation. Autonomous confirmation/posting is always blocked.',
    )
    pai_max_upload_mb = fields.Integer(
        string='Max Quote File Size (MB)',
        config_parameter='procurement_ai_agent.max_upload_mb',
        default=10,
    )
    pai_currency_rate_policy = fields.Selection([
        ('today', 'Comparison Date (Today)'),
        ('analysis_date', 'Analysis Creation Date'),
        ('quote_date', 'Each Quotation Date'),
    ], string='Currency Conversion Date Policy', config_parameter='procurement_ai_agent.currency_rate_policy', default='today')
    pai_price_variance_threshold_pct = fields.Float(
        string='Default Price Variance Threshold (%)',
        config_parameter='procurement_ai_agent.price_variance_threshold_pct',
        default=15.0,
    )
    pai_lead_time_outlier_days = fields.Integer(
        string='Default Lead Time Outlier (Days)',
        config_parameter='procurement_ai_agent.lead_time_outlier_days',
        default=45,
    )
    pai_audit_retention_days = fields.Integer(
        string='Audit Log Retention (Days)',
        config_parameter='procurement_ai_agent.audit_retention_days',
        default=90,
    )
