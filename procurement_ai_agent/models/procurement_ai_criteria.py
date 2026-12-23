# -*- coding: utf-8 -*-
from odoo import api, fields, models, _
from odoo.exceptions import ValidationError


class ProcurementAiCriteria(models.Model):
    _name = 'procurement.ai.criteria'
    _description = 'Procurement AI Comparison Criteria & Thresholds'
    _order = 'company_id, name, version desc'
    _check_company_auto = True

    name = fields.Char(string='Criteria Set Name', required=True)
    version = fields.Integer(string='Version', default=1, required=True)
    company_id = fields.Many2one(
        'res.company', string='Company', index=True,
        help='Leave empty to make available across all companies.',
    )
    active = fields.Boolean(default=True)
    notes = fields.Text(string='Scoring Policy Notes')

    # Weighted criteria (normalized automatically if not summing to 100)
    weight_price = fields.Float(string='Landed Price Weight (%)', default=45.0, required=True)
    weight_lead_time = fields.Float(string='Lead Time Weight (%)', default=25.0, required=True)
    weight_payment_terms = fields.Float(string='Payment Terms Weight (%)', default=10.0, required=True)
    weight_vendor_history = fields.Float(string='Vendor History Weight (%)', default=10.0, required=True)
    weight_compliance = fields.Float(string='Compliance / Completeness Weight (%)', default=10.0, required=True)
    total_weight = fields.Float(string='Total Weight (%)', compute='_compute_total_weight')

    # Hard constraints (disqualify a quote if violated)
    exclude_expired_quotes = fields.Boolean(string='Disqualify Expired Quotes', default=True)
    exclude_blocked_vendors = fields.Boolean(string='Disqualify Inactive/Blocked Vendors', default=True)
    require_matched_lines = fields.Boolean(string='Require All Lines Matched to Products', default=False)
    max_lead_time_days = fields.Integer(
        string='Maximum Lead Time (Days)', default=0,
        help='0 means no hard maximum lead-time cap.',
    )

    # Exception thresholds
    price_variance_threshold_pct = fields.Float(
        string='Price Variance Exception Threshold (%)', default=15.0,
        help='Flag an exception when quoted price varies from last purchase/target price beyond this %.',
    )
    lead_time_outlier_days = fields.Integer(
        string='Lead Time Outlier Threshold (Days)', default=45,
        help='Flag an exception when quoted lead time exceeds this number of days.',
    )
    outlier_deviation_pct = fields.Float(
        string='Cross-Quote Outlier Deviation (%)', default=25.0,
        help='Flag a suspicious outlier when a quote total deviates from the median beyond this %.',
    )

    _positive_version = models.Constraint(
        'CHECK(version >= 1)',
        'Criteria version must be at least 1.',
    )
    _non_negative_weights = models.Constraint(
        'CHECK(weight_price >= 0 AND weight_lead_time >= 0 AND weight_payment_terms >= 0 '
        'AND weight_vendor_history >= 0 AND weight_compliance >= 0)',
        'Criteria weights cannot be negative.',
    )

    @api.depends(
        'weight_price', 'weight_lead_time', 'weight_payment_terms',
        'weight_vendor_history', 'weight_compliance',
    )
    def _compute_total_weight(self):
        for rec in self:
            rec.total_weight = round(
                (rec.weight_price or 0.0)
                + (rec.weight_lead_time or 0.0)
                + (rec.weight_payment_terms or 0.0)
                + (rec.weight_vendor_history or 0.0)
                + (rec.weight_compliance or 0.0),
                2,
            )

    @api.constrains(
        'weight_price', 'weight_lead_time', 'weight_payment_terms',
        'weight_vendor_history', 'weight_compliance',
    )
    def _check_nonzero_weights(self):
        for rec in self:
            if rec.total_weight <= 0:
                raise ValidationError(_('At least one scoring criterion weight must be greater than zero.'))

    def _as_weights_dict(self):
        self.ensure_one()
        return {
            'price': self.weight_price,
            'lead_time': self.weight_lead_time,
            'payment_terms': self.weight_payment_terms,
            'vendor_history': self.weight_vendor_history,
            'compliance': self.weight_compliance,
        }

    def _as_constraints_dict(self):
        self.ensure_one()
        return {
            'exclude_expired': self.exclude_expired_quotes,
            'exclude_blocked': self.exclude_blocked_vendors,
            'require_matched_lines': self.require_matched_lines,
            'max_lead_time_days': self.max_lead_time_days,
        }

    def action_new_version(self):
        """Duplicate criteria set with incremented version for clean audit history."""
        self.ensure_one()
        new_rec = self.copy({
            'name': self.name,
            'version': self.version + 1,
        })
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'procurement.ai.criteria',
            'res_id': new_rec.id,
            'view_mode': 'form',
        }
