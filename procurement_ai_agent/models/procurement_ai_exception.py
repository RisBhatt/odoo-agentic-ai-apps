# -*- coding: utf-8 -*-
from odoo import api, fields, models, _
from odoo.exceptions import UserError


class ProcurementAiException(models.Model):
    _name = 'procurement.ai.exception'
    _description = 'Procurement AI Exception Queue'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'create_date desc, id desc'
    _check_company_auto = True

    name = fields.Char(
        string='Reference', required=True, readonly=True, copy=False,
        default=lambda self: _('New'), index=True,
    )
    analysis_id = fields.Many2one(
        'procurement.ai.analysis', string='Analysis', required=True, ondelete='cascade', index=True,
    )
    quote_id = fields.Many2one(
        'procurement.ai.quote', string='Quotation', ondelete='set null', check_company=True,
    )
    company_id = fields.Many2one(
        'res.company', string='Company', required=True,
        default=lambda self: self.env.company, index=True,
    )
    severity = fields.Selection([
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
        ('critical', 'Critical'),
    ], string='Severity', required=True, default='medium', tracking=True, index=True)
    category = fields.Selection([
        ('price_variance', 'Price Variance'),
        ('lead_time_outlier', 'Unusually Long Lead Time'),
        ('expired_quote', 'Expired Quotation'),
        ('missing_terms', 'Missing Tax / Delivery / Payment Terms'),
        ('qty_mismatch', 'Quantity Mismatch'),
        ('duplicate_quote', 'Duplicate Quotation'),
        ('incomplete_mapping', 'Incomplete Line Mapping'),
        ('suspicious_outlier', 'Suspicious Price Outlier'),
        ('parsing_issue', 'Document Parsing Issue'),
    ], string='Category', required=True, index=True)
    evidence = fields.Text(string='Evidence & Detail', required=True)
    state = fields.Selection([
        ('open', 'Open'),
        ('in_review', 'In Review'),
        ('resolved', 'Resolved'),
        ('accepted', 'Accepted Exception'),
        ('excluded', 'Quote Excluded'),
    ], string='Status', default='open', required=True, tracking=True, index=True)
    assigned_to = fields.Many2one('res.users', string='Assigned To', tracking=True)
    resolution = fields.Selection([
        ('data_corrected', 'Data Corrected'),
        ('revised_quote_requested', 'Revised Quote Requested'),
        ('quote_excluded', 'Quote Excluded'),
        ('accepted_with_reason', 'Accepted With Reason'),
    ], string='Resolution Type', tracking=True)
    resolution_reason = fields.Text(string='Resolution Reason / Justification', tracking=True)
    resolved_by = fields.Many2one('res.users', string='Resolved By', readonly=True)
    resolved_date = fields.Datetime(string='Resolved Timestamp', readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        seq = self.env['ir.sequence']
        for vals in vals_list:
            if not vals.get('name') or vals['name'] == _('New'):
                vals['name'] = seq.next_by_code('procurement.ai.exception') or _('New')
        return super().create(vals_list)

    def action_start_review(self):
        for rec in self:
            rec.state = 'in_review'
        return True

    def action_resolve(self):
        for rec in self:
            if not rec.resolution_reason:
                raise UserError(_('Please provide a Resolution Reason before closing this exception.'))
            rec.write({
                'state': 'resolved',
                'resolution': rec.resolution or 'data_corrected',
                'resolved_by': self.env.user.id,
                'resolved_date': fields.Datetime.now(),
            })
            self.env['procurement.ai.run.log']._record_event(
                operation='exception_resolved',
                status='success',
                analysis=rec.analysis_id,
                input_refs=rec.name,
                output_summary=f'Resolved ({rec.resolution}): {rec.resolution_reason[:300]}',
                approval_status='approved',
            )
        return True

    def action_accept_exception(self):
        for rec in self:
            if not rec.resolution_reason:
                raise UserError(_('A justification reason is required to accept an exception.'))
            rec.write({
                'state': 'accepted',
                'resolution': 'accepted_with_reason',
                'resolved_by': self.env.user.id,
                'resolved_date': fields.Datetime.now(),
            })
            self.env['procurement.ai.run.log']._record_event(
                operation='exception_resolved',
                status='success',
                analysis=rec.analysis_id,
                input_refs=rec.name,
                output_summary=f'Accepted exception: {rec.resolution_reason[:300]}',
                approval_status='overridden',
            )
        return True

    def action_exclude_linked_quote(self):
        for rec in self:
            if not rec.quote_id:
                raise UserError(_('No linked quotation on this exception.'))
            if not rec.resolution_reason:
                raise UserError(_('Provide a reason before excluding the linked quotation.'))
            rec.quote_id.action_exclude_quote()
            rec.write({
                'state': 'excluded',
                'resolution': 'quote_excluded',
                'resolved_by': self.env.user.id,
                'resolved_date': fields.Datetime.now(),
            })
        return True

    def action_schedule_activity(self):
        self.ensure_one()
        self.activity_schedule(
            'mail.mail_activity_data_todo',
            user_id=(self.assigned_to or self.env.user).id,
            summary=_('Review Procurement Exception: %s', self.name),
            note=self.evidence,
        )
        return True
