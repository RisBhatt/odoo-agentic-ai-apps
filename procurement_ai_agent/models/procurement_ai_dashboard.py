# -*- coding: utf-8 -*-
from odoo import api, fields, models, _


class ProcurementAiDashboard(models.TransientModel):
    _name = 'procurement.ai.dashboard'
    _description = 'Procurement AI Operational KPI Dashboard'

    company_id = fields.Many2one('res.company', string='Company', default=lambda self: self.env.company, readonly=True)
    currency_id = fields.Many2one('res.currency', related='company_id.currency_id', readonly=True)

    pending_analyses = fields.Integer(string='Pending Analyses', compute='_compute_metrics')
    quotes_awaiting_review = fields.Integer(string='Quotes Awaiting Review', compute='_compute_metrics')
    estimated_savings_total = fields.Monetary(
        string='Total Estimated Savings (Estimate)', currency_field='currency_id', compute='_compute_metrics',
        help='Estimate only: sum of estimated savings across non-cancelled analyses.',
    )
    avg_quote_turnaround_hours = fields.Float(
        string='Avg Quote Turnaround (Hours)', digits=(10, 1), compute='_compute_metrics',
    )
    open_exception_count = fields.Integer(string='Open Exceptions', compute='_compute_metrics')
    high_exception_count = fields.Integer(string='High / Critical Exceptions', compute='_compute_metrics')
    ai_run_count = fields.Integer(string='Total AI / Audit Runs', compute='_compute_metrics')
    ai_total_tokens = fields.Integer(string='Total Tokens Used', compute='_compute_metrics')
    ai_cost_estimate = fields.Float(string='Estimated AI Cost', digits=(12, 4), compute='_compute_metrics')
    ai_failure_count = fields.Integer(string='AI Failures / Fallbacks', compute='_compute_metrics')

    can_view_operations = fields.Boolean(compute='_compute_metrics')
    can_view_ai_logs = fields.Boolean(compute='_compute_metrics')

    @api.depends('company_id')
    def _compute_metrics(self):
        has_ops = (
            self.env.user.has_group('procurement_ai_agent.group_procurement_ai_user')
            or self.env.user.has_group('procurement_ai_agent.group_procurement_ai_auditor')
        )
        has_logs = (
            self.env.user.has_group('procurement_ai_agent.group_procurement_ai_admin')
            or self.env.user.has_group('procurement_ai_agent.group_procurement_ai_manager')
            or self.env.user.has_group('procurement_ai_agent.group_procurement_ai_auditor')
        )
        for rec in self:
            company = rec.company_id or self.env.company
            rec.can_view_operations = has_ops
            rec.can_view_ai_logs = has_logs

            if has_ops:
                Analysis = self.env['procurement.ai.analysis']
                Quote = self.env['procurement.ai.quote']
                Exc = self.env['procurement.ai.exception']

                pending = Analysis.search([
                    ('company_id', '=', company.id),
                    ('state', 'not in', ('done', 'cancelled')),
                ])
                rec.pending_analyses = len(pending)

                rec.quotes_awaiting_review = Quote.search_count([
                    ('company_id', '=', company.id),
                    ('state', 'in', ('draft', 'extracted', 'needs_review')),
                ])

                all_active_analyses = Analysis.search([
                    ('company_id', '=', company.id),
                    ('state', '!=', 'cancelled'),
                ])
                rec.estimated_savings_total = round(sum(all_active_analyses.mapped('estimated_savings')), 2)

                quotes_with_dates = Quote.search([
                    ('company_id', '=', company.id),
                    ('analysis_id.create_date', '!=', False),
                ], limit=200)
                turnarounds = []
                for q in quotes_with_dates:
                    delta = (q.create_date - q.analysis_id.create_date).total_seconds() / 3600.0
                    if delta >= 0:
                        turnarounds.append(delta)
                rec.avg_quote_turnaround_hours = round(sum(turnarounds) / len(turnarounds), 1) if turnarounds else 0.0

                rec.open_exception_count = Exc.search_count([
                    ('company_id', '=', company.id),
                    ('state', 'in', ('open', 'in_review')),
                ])
                rec.high_exception_count = Exc.search_count([
                    ('company_id', '=', company.id),
                    ('state', 'in', ('open', 'in_review')),
                    ('severity', 'in', ('high', 'critical')),
                ])
            else:
                rec.pending_analyses = 0
                rec.quotes_awaiting_review = 0
                rec.estimated_savings_total = 0.0
                rec.avg_quote_turnaround_hours = 0.0
                rec.open_exception_count = 0
                rec.high_exception_count = 0

            if has_logs:
                RunLog = self.env['procurement.ai.run.log']
                logs = RunLog.search([('company_id', '=', company.id)], limit=5000)
                rec.ai_run_count = len(logs)
                rec.ai_total_tokens = sum(logs.mapped('total_tokens'))
                rec.ai_cost_estimate = round(sum(logs.mapped('cost_estimate')), 4)
                rec.ai_failure_count = len(logs.filtered(lambda l: l.status in ('error', 'fallback', 'rejected')))
            else:
                rec.ai_run_count = 0
                rec.ai_total_tokens = 0
                rec.ai_cost_estimate = 0.0
                rec.ai_failure_count = 0

    @api.model
    def action_open_dashboard(self):
        dash = self.create({'company_id': self.env.company.id})
        return {
            'type': 'ir.actions.act_window',
            'name': _('AI Procurement Dashboard'),
            'res_model': 'procurement.ai.dashboard',
            'res_id': dash.id,
            'view_mode': 'form',
            'target': 'current',
        }

    def action_open_pending_analyses(self):
        return {
            'type': 'ir.actions.act_window',
            'name': _('Pending Analyses'),
            'res_model': 'procurement.ai.analysis',
            'view_mode': 'list,kanban,form',
            'domain': [('company_id', '=', self.company_id.id), ('state', 'not in', ('done', 'cancelled'))],
        }

    def action_open_quotes_review(self):
        return {
            'type': 'ir.actions.act_window',
            'name': _('Quotes Awaiting Review'),
            'res_model': 'procurement.ai.quote',
            'view_mode': 'list,kanban,form',
            'domain': [('company_id', '=', self.company_id.id), ('state', 'in', ('draft', 'extracted', 'needs_review'))],
        }

    def action_open_exceptions(self):
        return {
            'type': 'ir.actions.act_window',
            'name': _('Open Exceptions'),
            'res_model': 'procurement.ai.exception',
            'view_mode': 'list,form',
            'domain': [('company_id', '=', self.company_id.id), ('state', 'in', ('open', 'in_review'))],
        }

    def action_open_run_logs(self):
        return {
            'type': 'ir.actions.act_window',
            'name': _('AI Audit & Run Logs'),
            'res_model': 'procurement.ai.run.log',
            'view_mode': 'list,form',
            'domain': [('company_id', '=', self.company_id.id)],
        }
