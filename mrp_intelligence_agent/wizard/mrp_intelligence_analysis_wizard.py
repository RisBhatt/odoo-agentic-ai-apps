# -*- coding: utf-8 -*-
from datetime import timedelta

from odoo import api, fields, models, _


class MrpIntelligenceAnalysisWizard(models.TransientModel):
    _name = 'mrp.intelligence.analysis.wizard'
    _description = 'Launch MRP Intelligence Analysis'

    company_id = fields.Many2one(
        'res.company', string='Company', required=True,
        default=lambda self: self.env.company,
    )
    warehouse_id = fields.Many2one(
        'stock.warehouse', string='Warehouse',
        domain="[('company_id', '=', company_id)]",
    )
    scope = fields.Selection([
        ('mo_readiness', 'MO Readiness Analysis'),
        ('shortage_scan', 'Shortage & Replenishment Scan'),
        ('capacity_risk', 'Work Center Capacity & Schedule Risk'),
        ('daily_briefing', 'Daily Production Intelligence Briefing'),
    ], string='Analysis Scope', required=True, default='mo_readiness')
    date_from = fields.Datetime(string='Horizon Start', required=True, default=fields.Datetime.now)
    date_to = fields.Datetime(
        string='Horizon End', required=True,
        default=lambda self: fields.Datetime.now() + timedelta(days=14),
    )
    production_ids = fields.Many2many(
        'mrp.production', string='Manufacturing Orders',
        domain="[('company_id', '=', company_id)]",
    )

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        if self.env.context.get('active_model') == 'mrp.production' and self.env.context.get('active_ids'):
            res['production_ids'] = [(6, 0, self.env.context['active_ids'])]
        horizon_days = int(
            self.env['ir.config_parameter'].sudo().get_param('mrp_intelligence_agent.default_horizon_days', '14')
        )
        if 'date_to' in fields_list and 'date_from' in res:
            res['date_to'] = res['date_from'] + timedelta(days=max(horizon_days, 1))
        return res

    def action_launch(self):
        self.ensure_one()
        analysis = self.env['mrp.intelligence.analysis'].create({
            'company_id': self.company_id.id,
            'warehouse_id': self.warehouse_id.id if self.warehouse_id else False,
            'scope': self.scope,
            'date_from': self.date_from,
            'date_to': self.date_to,
            'production_ids': [(6, 0, self.production_ids.ids)],
        })
        analysis.action_run_analysis()
        return {
            'type': 'ir.actions.act_window',
            'name': _('MRP Intelligence Analysis'),
            'res_model': 'mrp.intelligence.analysis',
            'res_id': analysis.id,
            'view_mode': 'form',
            'target': 'current',
        }
