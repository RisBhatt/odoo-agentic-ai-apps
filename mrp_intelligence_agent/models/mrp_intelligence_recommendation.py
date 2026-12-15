# -*- coding: utf-8 -*-
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError


class MrpIntelligenceRecommendation(models.Model):
    _name = 'mrp.intelligence.recommendation'
    _description = 'MRP Intelligence Replenishment & Planning Recommendation'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'score desc, id asc'
    _check_company_auto = True

    analysis_id = fields.Many2one('mrp.intelligence.analysis', string='Analysis', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one('res.company', string='Company', required=True, index=True)
    shortage_id = fields.Many2one('mrp.intelligence.shortage', string='Shortage', ondelete='set null', check_company=True)
    product_id = fields.Many2one('product.product', string='Product', required=True, check_company=True)
    warehouse_id = fields.Many2one('stock.warehouse', string='Warehouse', check_company=True)
    category = fields.Selection([
        ('replenishment', 'Replenishment'),
        ('schedule', 'Schedule / Sequence'),
        ('capacity', 'Work Center Capacity'),
    ], string='Category', required=True, default='replenishment')
    option_type = fields.Selection([
        ('buy', 'Buy (Draft RFQ)'),
        ('manufacture', 'Manufacture (Draft MO)'),
        ('transfer', 'Internal Transfer'),
        ('subcontract', 'Subcontract'),
        ('reschedule_review', 'Sequence / Schedule Review'),
        ('manual_review', 'Manual Planner Review'),
    ], string='Recommended Option', required=True, default='manual_review')
    proposed_qty = fields.Float(string='Proposed Qty', digits='Product Unit')
    expected_lead_days = fields.Integer(string='Lead Time (Days)', default=0)
    partner_id = fields.Many2one('res.partner', string='Suggested Vendor', check_company=True)
    bom_id = fields.Many2one('mrp.bom', string='Suggested BoM', check_company=True)
    proposed_values = fields.Text(string='Proposed Payload (JSON)')
    explanation = fields.Text(string='Explainable Rationale', required=True)
    evidence_refs = fields.Char(string='Source Evidence References')
    score = fields.Integer(string='Score', default=50)
    state = fields.Selection([
        ('pending', 'Pending Review'),
        ('approved', 'Approved'),
        ('draft_created', 'Draft Created'),
        ('rejected', 'Dismissed'),
    ], string='Status', required=True, default='pending', tracking=True, index=True)
    reviewer_id = fields.Many2one('res.users', string='Reviewed By', readonly=True)
    reviewed_at = fields.Datetime(string='Reviewed At', readonly=True)

    draft_purchase_id = fields.Many2one('purchase.order', string='Draft RFQ', readonly=True, copy=False, check_company=True)
    draft_production_id = fields.Many2one('mrp.production', string='Draft MO', readonly=True, copy=False, check_company=True)

    feedback_rating = fields.Selection([
        ('useful', 'Useful'),
        ('not_useful', 'Not Useful'),
    ], string='Planner Feedback', tracking=True)
    actual_outcome = fields.Text(string='Actual Outcome / Notes')

    @api.depends('product_id', 'option_type')
    def _compute_display_name(self):
        options = dict(self._fields['option_type']._description_selection(self.env))
        for rec in self:
            rec.display_name = f"{options.get(rec.option_type, '')}: {rec.product_id.display_name or ''}"

    def action_approve(self):
        for rec in self:
            rec.write({
                'state': 'approved',
                'reviewer_id': self.env.user.id,
                'reviewed_at': fields.Datetime.now(),
            })

    def action_reject(self):
        for rec in self:
            rec.write({
                'state': 'rejected',
                'reviewer_id': self.env.user.id,
                'reviewed_at': fields.Datetime.now(),
            })

    def action_mark_useful(self):
        self.write({'feedback_rating': 'useful'})

    def action_mark_not_useful(self):
        self.write({'feedback_rating': 'not_useful'})

    def action_create_draft_rfq(self):
        """Explicit user action ONLY: prepare a draft purchase.order (never confirms)."""
        self.ensure_one()
        if not self.env.user.has_group('purchase.group_purchase_user'):
            raise AccessError(_('You need Purchase User rights to prepare a draft RFQ.'))
        self.env['purchase.order'].check_access('create')
        if self.company_id.id not in self.env.companies.ids:
            raise AccessError(_('Cross-company draft creation is forbidden.'))

        if self.draft_purchase_id:
            return {
                'type': 'ir.actions.act_window',
                'res_model': 'purchase.order',
                'res_id': self.draft_purchase_id.id,
                'view_mode': 'form',
                'target': 'current',
            }

        if self.option_type != 'buy':
            raise UserError(_('Draft RFQ preparation is only valid for "Buy" recommendations.'))
        if not self.partner_id:
            raise UserError(_('No vendor is configured on this recommendation. Select a vendor first.'))
        if self.proposed_qty <= 0:
            raise UserError(_('Proposed quantity must be positive.'))

        picking_type = self.warehouse_id.in_type_id if self.warehouse_id else self.env['purchase.order']._get_picking_type(self.company_id.id)
        if not picking_type:
            picking_type = self.env['stock.picking.type'].search([
                ('code', '=', 'incoming'),
                ('company_id', '=', self.company_id.id),
            ], limit=1)

        po = self.env['purchase.order'].with_company(self.company_id).create({
            'partner_id': self.partner_id.id,
            'company_id': self.company_id.id,
            'picking_type_id': picking_type.id if picking_type else False,
            'origin': self.analysis_id.name,
            'order_line': [(0, 0, {
                'product_id': self.product_id.id,
                'product_qty': self.proposed_qty,
                'product_uom_id': self.product_id.uom_id.id,
                'date_planned': self.shortage_id.need_date or fields.Datetime.now(),
            })],
        })
        self.write({
            'draft_purchase_id': po.id,
            'state': 'draft_created',
            'reviewer_id': self.env.user.id,
            'reviewed_at': fields.Datetime.now(),
        })
        self.env['mrp.intelligence.run.log']._record_event(
            operation='draft_rfq',
            status='success',
            company=self.company_id,
            user=self.env.user,
            input_refs=f'recommendation:{self.id}',
            output_summary=f'Draft RFQ {po.name} created in draft state for {self.product_id.display_name}.',
            approval_status='approved',
            idempotency_key=f'draft_rfq:{self.id}',
        )
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'purchase.order',
            'res_id': po.id,
            'view_mode': 'form',
            'target': 'current',
        }

    def action_create_draft_mo(self):
        """Explicit user action ONLY: prepare a draft mrp.production (never confirms)."""
        self.ensure_one()
        if not self.env.user.has_group('mrp.group_mrp_user'):
            raise AccessError(_('You need Manufacturing User rights to prepare a draft MO.'))
        self.env['mrp.production'].check_access('create')
        if self.company_id.id not in self.env.companies.ids:
            raise AccessError(_('Cross-company draft creation is forbidden.'))

        if self.draft_production_id:
            return {
                'type': 'ir.actions.act_window',
                'res_model': 'mrp.production',
                'res_id': self.draft_production_id.id,
                'view_mode': 'form',
                'target': 'current',
            }

        # Subcontracted parts are procured with a PO to the subcontractor (Odoo then
        # creates the subcontracting order itself); never as an in-house MO.
        if self.option_type != 'manufacture':
            raise UserError(_('Draft MO preparation is only valid for Manufacture recommendations.'))
        if self.proposed_qty <= 0:
            raise UserError(_('Proposed quantity must be positive.'))

        picking_type = self.warehouse_id.manu_type_id if self.warehouse_id else self.env['stock.picking.type'].search([
            ('code', '=', 'mrp_operation'),
            ('company_id', '=', self.company_id.id),
        ], limit=1)

        mo = self.env['mrp.production'].with_company(self.company_id).create({
            'product_id': self.product_id.id,
            'product_qty': self.proposed_qty,
            'product_uom_id': self.product_id.uom_id.id,
            'bom_id': self.bom_id.id if self.bom_id else False,
            'picking_type_id': picking_type.id if picking_type else False,
            'company_id': self.company_id.id,
            'origin': self.analysis_id.name,
            'date_start': fields.Datetime.now(),
        })
        self.write({
            'draft_production_id': mo.id,
            'state': 'draft_created',
            'reviewer_id': self.env.user.id,
            'reviewed_at': fields.Datetime.now(),
        })
        self.env['mrp.intelligence.run.log']._record_event(
            operation='draft_mo',
            status='success',
            company=self.company_id,
            user=self.env.user,
            input_refs=f'recommendation:{self.id}',
            output_summary=f'Draft MO {mo.name} created in draft state for {self.product_id.display_name}.',
            approval_status='approved',
            idempotency_key=f'draft_mo:{self.id}',
        )
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'mrp.production',
            'res_id': mo.id,
            'view_mode': 'form',
            'target': 'current',
        }
