# -*- coding: utf-8 -*-
from datetime import timedelta

from odoo import api, fields, models, _
from odoo.exceptions import UserError


class MrpProduction(models.Model):
    _inherit = 'mrp.production'

    intel_analysis_count = fields.Integer(
        string='AI Analyses', compute='_compute_intel_analysis_count',
    )

    def _compute_intel_analysis_count(self):
        Analysis = self.env['mrp.intelligence.analysis']
        for mo in self:
            if self.env.user.has_group('mrp_intelligence_agent.group_mrp_intel_user'):
                mo.intel_analysis_count = Analysis.search_count([('production_ids', 'in', mo.id)])
            else:
                mo.intel_analysis_count = 0

    def action_analyze_readiness(self):
        """Launch a non-blocking readiness analysis for the selected MO(s)."""
        self.ensure_one()
        if self.state in ('done', 'cancel'):
            raise UserError(_('Readiness analysis is only available for open manufacturing orders.'))
        now = fields.Datetime.now()
        horizon_days = int(
            self.env['ir.config_parameter'].sudo().get_param('mrp_intelligence_agent.default_horizon_days', '14')
        )
        analysis = self.env['mrp.intelligence.analysis'].create({
            'company_id': self.company_id.id,
            'warehouse_id': self.warehouse_id.id if self.warehouse_id else False,
            'scope': 'mo_readiness',
            'date_from': min(self.date_start or now, now),
            'date_to': max(self.date_finished or now, now) + timedelta(days=max(horizon_days, 1)),
            'production_ids': [(6, 0, self.ids)],
        })
        analysis.action_run_analysis()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'mrp.intelligence.analysis',
            'res_id': analysis.id,
            'view_mode': 'form',
            'target': 'current',
        }

    def action_view_intel_analyses(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('MRP Intelligence Analyses'),
            'res_model': 'mrp.intelligence.analysis',
            'view_mode': 'list,form',
            'domain': [('production_ids', 'in', self.id)],
        }
