# -*- coding: utf-8 -*-
from odoo import api, fields, models, _
from odoo.exceptions import AccessError


class ProcurementAiComparison(models.Model):
    _name = 'procurement.ai.comparison'
    _description = 'Immutable Procurement Quote Comparison Snapshot'
    _order = 'create_date desc, version desc, id desc'
    _check_company_auto = True

    name = fields.Char(string='Snapshot Reference', compute='_compute_name', store=True)
    analysis_id = fields.Many2one(
        'procurement.ai.analysis', string='Analysis', required=True,
        readonly=True, ondelete='cascade', index=True,
    )
    company_id = fields.Many2one(
        'res.company', string='Company', required=True, readonly=True, index=True,
    )
    currency_id = fields.Many2one('res.currency', string='Analysis Currency', readonly=True)
    criteria_set_id = fields.Many2one('procurement.ai.criteria', string='Criteria Used', readonly=True)
    criteria_version = fields.Integer(string='Criteria Version', readonly=True)
    version = fields.Integer(string='Comparison Version', required=True, readonly=True, default=1)
    currency_rate_policy = fields.Selection([
        ('today', 'Comparison Date (Today)'),
        ('analysis_date', 'Analysis Creation Date'),
        ('quote_date', 'Each Quotation Date'),
    ], string='FX Rate Policy', readonly=True)
    currency_rate_date = fields.Date(string='FX Rate Date', readonly=True)

    quote_ids = fields.Many2many(
        'procurement.ai.quote', 'procurement_ai_comparison_quote_rel',
        'comparison_id', 'quote_id', string='Quotes Compared', readonly=True,
    )
    recommended_quote_id = fields.Many2one('procurement.ai.quote', string='Recommended Quote', readonly=True)
    recommended_vendor_id = fields.Many2one('res.partner', string='Recommended Vendor', readonly=True)
    recommended_score = fields.Float(string='Top Score (0-100)', readonly=True, digits=(5, 2))

    normalized_snapshot = fields.Text(string='Normalized Comparison Snapshot (JSON)', readonly=True)
    score_breakdown = fields.Text(string='Score Breakdown (JSON)', readonly=True)
    recommendation = fields.Text(string='Recommendation & Explanation', readonly=True)
    assumptions = fields.Text(string='Assumptions & Rate Basis', readonly=True)
    exclusions = fields.Text(string='Exclusions & Disqualifications', readonly=True)

    created_by = fields.Many2one('res.users', string='Run By', readonly=True, default=lambda self: self.env.user)

    # Manager override audit fields (modifiable ONLY via controlled override method)
    is_overridden = fields.Boolean(string='Overridden', readonly=True, default=False)
    override_vendor_id = fields.Many2one('res.partner', string='Override Vendor', readonly=True)
    override_quote_id = fields.Many2one('procurement.ai.quote', string='Override Quote', readonly=True)
    override_reason = fields.Text(string='Override Reason', readonly=True)
    override_by = fields.Many2one('res.users', string='Overridden By', readonly=True)
    override_date = fields.Datetime(string='Override Timestamp', readonly=True)

    @api.depends('analysis_id.name', 'version')
    def _compute_name(self):
        for rec in self:
            rec.name = f'{rec.analysis_id.name or "PAI"} / CMP-v{rec.version}'

    def write(self, vals):
        if not self.env.su and not self.env.context.get('procurement_ai_override_write'):
            raise AccessError(_('Comparison snapshots are immutable audit records. Run a new comparison or use Override Recommendation.'))
        if self.env.context.get('procurement_ai_override_write'):
            allowed = {'is_overridden', 'override_vendor_id', 'override_quote_id', 'override_reason', 'override_by', 'override_date'}
            if not set(vals.keys()).issubset(allowed):
                raise AccessError(_('Only override audit fields may be updated on a comparison snapshot.'))
        return super().write(vals)

    def unlink(self):
        if not self.env.su:
            raise AccessError(_('Comparison snapshots are immutable and cannot be deleted.'))
        return super().unlink()
