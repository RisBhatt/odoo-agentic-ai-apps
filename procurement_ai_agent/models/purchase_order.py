# -*- coding: utf-8 -*-
from odoo import api, fields, models, _


class PurchaseOrder(models.Model):
    _inherit = 'purchase.order'

    procurement_analysis_id = fields.Many2one(
        'procurement.ai.analysis', string='AI Procurement Analysis',
        copy=False, ondelete='set null', check_company=True, index=True,
    )
    procurement_quote_id = fields.Many2one(
        'procurement.ai.quote', string='AI Normalized Quote',
        copy=False, ondelete='set null', check_company=True,
    )
    procurement_analysis_count = fields.Integer(
        string='AI Analyses', compute='_compute_procurement_analysis_count',
    )

    def _compute_procurement_analysis_count(self):
        Analysis = self.env['procurement.ai.analysis']
        for rec in self:
            if self.env.user.has_group('procurement_ai_agent.group_procurement_ai_user') or self.env.user.has_group('procurement_ai_agent.group_procurement_ai_auditor'):
                rec.procurement_analysis_count = Analysis.search_count([
                    '|', ('source_po_id', '=', rec.id), ('id', '=', rec.procurement_analysis_id.id),
                ])
            else:
                rec.procurement_analysis_count = 0

    def action_start_procurement_ai_analysis(self):
        """Launch AI Procurement Analysis wizard seeded from this RFQ/PO."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Start AI Procurement Analysis'),
            'res_model': 'procurement.ai.analysis.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_source_type': 'rfq',
                'default_source_po_id': self.id,
            },
        }

    def action_view_procurement_analyses(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('AI Procurement Analyses'),
            'res_model': 'procurement.ai.analysis',
            'view_mode': 'list,kanban,form',
            'domain': ['|', ('source_po_id', '=', self.id), ('id', '=', self.procurement_analysis_id.id)],
        }


class PurchaseOrderLine(models.Model):
    _inherit = 'purchase.order.line'

    procurement_analysis_line_id = fields.Many2one(
        'procurement.ai.analysis.line', string='AI Demand Line',
        copy=False, ondelete='set null',
    )
