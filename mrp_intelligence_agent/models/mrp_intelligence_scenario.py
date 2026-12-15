# -*- coding: utf-8 -*-
import json

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError


class MrpIntelligenceScenario(models.Model):
    _name = 'mrp.intelligence.scenario'
    _description = 'MRP Intelligence Non-Destructive What-If Scenario'
    _inherit = ['mail.thread']
    _order = 'id desc'
    _check_company_auto = True

    name = fields.Char(
        string='Scenario Reference', required=True, copy=False, readonly=True,
        default=lambda self: _('New'),
    )
    analysis_id = fields.Many2one(
        'mrp.intelligence.analysis', string='Source Analysis',
        ondelete='cascade', check_company=True, index=True,
    )
    company_id = fields.Many2one(
        'res.company', string='Company', required=True,
        default=lambda self: self.env.company, index=True,
    )
    production_id = fields.Many2one(
        'mrp.production', string='Target MO', required=True,
        domain="[('company_id', '=', company_id)]",
        check_company=True,
    )
    created_by = fields.Many2one(
        'res.users', string='Created By', required=True,
        default=lambda self: self.env.user, readonly=True,
    )
    state = fields.Selection([
        ('draft', 'Draft'),
        ('simulated', 'Simulated'),
        ('applied_manual', 'Marked Applied Manually'),
        ('archived', 'Archived'),
    ], string='Status', required=True, default='draft', tracking=True)

    # What-if parameters (never mutate live MO)
    simulated_date_start = fields.Datetime(string='Simulated Start Date')
    simulated_qty = fields.Float(string='Simulated Quantity', digits='Product Unit')
    simulated_priority = fields.Selection([
        ('0', 'Normal'),
        ('1', 'Urgent'),
    ], string='Simulated Priority')
    alternate_workcenter_id = fields.Many2one(
        'mrp.workcenter', string='Alternate Work Center', check_company=True,
    )
    replenishment_offset_days = fields.Integer(
        string='Replenishment Lead Shift (Days)', default=0,
        help='Negative means earlier supply arrival; positive means delayed supply.',
    )

    assumptions_json = fields.Text(string='Assumptions (JSON)', readonly=True)
    result_snapshot = fields.Text(string='Simulation Result Snapshot', readonly=True)
    result_summary = fields.Text(string='Simulation Summary', readonly=True)

    @api.constrains('simulated_qty')
    def _check_simulated_qty(self):
        for rec in self:
            if rec.simulated_qty and rec.simulated_qty < 0:
                raise ValidationError(_('Simulated quantity cannot be negative.'))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', _('New')) == _('New'):
                vals['name'] = self.env['ir.sequence'].next_by_code('mrp.intelligence.scenario') or _('New')
        return super().create(vals_list)

    def action_run_simulation(self):
        """Run a strictly read-only simulation without modifying live MOs, work orders, or moves."""
        for scenario in self:
            if scenario.company_id.id not in self.env.companies.ids:
                raise AccessError(_('Cross-company simulation is forbidden.'))
            mo = scenario.production_id
            mo.check_access('read')

            target_qty = scenario.simulated_qty or mo.product_qty
            qty_ratio = target_qty / (mo.product_qty or 1.0)
            target_start = scenario.simulated_date_start or mo.date_start
            target_priority = scenario.simulated_priority or mo.priority

            assumptions = {
                'production_id': mo.id,
                'production_name': mo.name,
                'original_qty': mo.product_qty,
                'simulated_qty': target_qty,
                'original_date_start': fields.Datetime.to_string(mo.date_start) if mo.date_start else False,
                'simulated_date_start': fields.Datetime.to_string(target_start) if target_start else False,
                'simulated_priority': target_priority,
                'alternate_workcenter_id': scenario.alternate_workcenter_id.id or False,
                'replenishment_offset_days': scenario.replenishment_offset_days,
                'non_destructive': True,
            }

            # Evaluate simulated component feasibility
            helper_analysis = scenario.analysis_id or self.env['mrp.intelligence.analysis']
            comp_map = helper_analysis._extract_mo_components(mo) if helper_analysis else self.env['mrp.intelligence.analysis']._extract_mo_components(mo)
            wh = mo.warehouse_id
            loc = mo.location_src_id
            component_impacts = []
            shortage_count = 0

            for product, cvals in comp_map.items():
                sim_req = cvals['required_qty'] * qty_ratio
                p_ctx = product.with_context(warehouse_id=wh.id if wh else False, location=loc.id if loc else False)
                projected_balance = p_ctx.virtual_available - (sim_req - cvals['required_qty'])
                deficit = max(sim_req - max(p_ctx.free_qty, 0.0) - cvals['reserved_qty'], 0.0)
                if deficit > 0:
                    shortage_count += 1
                component_impacts.append({
                    'product': product.display_name,
                    'original_required': round(cvals['required_qty'], 4),
                    'simulated_required': round(sim_req, 4),
                    'free_qty': round(p_ctx.free_qty, 4),
                    'projected_balance': round(projected_balance, 4),
                    'estimated_shortage': round(deficit, 4),
                })

            # Evaluate simulated duration on original or alternate work center
            sim_duration = mo.duration_expected * qty_ratio
            wc_note = 'Existing routing work centers retained.'
            if scenario.alternate_workcenter_id and mo.workorder_ids:
                alt_wc = scenario.alternate_workcenter_id
                # Work-order durations already include the original work
                # center's efficiency: let Odoo re-plan each open operation on
                # the alternate one (undoes the original efficiency/capacity,
                # applies the alternate's), instead of dividing a second time.
                # Odoo 19 ignores ``ratio`` when an alternative work center is
                # given, so scale the per-cycle time here and keep setup/cleanup once.
                sim_duration = 0.0
                for wo in mo.workorder_ids.filtered(lambda w: w.state not in ('done', 'cancel')):
                    _cap, setup, cleanup = alt_wc._get_capacity(wo.product_id, wo.product_uom_id, wo.production_bom_id.product_qty or 1)
                    alt_duration = wo._get_duration_expected(alternative_workcenter=alt_wc)
                    sim_duration += setup + cleanup + max(alt_duration - setup - cleanup, 0.0) * qty_ratio
                wc_note = f'Alternate work center {alt_wc.display_name} (efficiency {alt_wc.time_efficiency:.0f}%) simulated.'

            snapshot = {
                'live_records_modified': False,
                'simulated_duration_minutes': round(sim_duration, 2),
                'shortage_component_count': shortage_count,
                'workcenter_note': wc_note,
                'components': component_impacts,
            }
            summary_lines = [
                f"Read-Only Simulation for {mo.display_name} (live MO unchanged):",
                f"- Quantity: {mo.product_qty:.2f} -> {target_qty:.2f}",
                f"- Start Date: {fields.Datetime.to_string(target_start) if target_start else 'N/A'}",
                f"- Estimated Operation Duration: {sim_duration:.1f} min ({wc_note})",
                f"- Components with Estimated Deficit: {shortage_count}",
            ]
            scenario.write({
                'state': 'simulated',
                'assumptions_json': json.dumps(assumptions, indent=2),
                'result_snapshot': json.dumps(snapshot, indent=2),
                'result_summary': '\n'.join(summary_lines),
            })
            self.env['mrp.intelligence.run.log']._record_event(
                operation='scenario_sim',
                status='success',
                company=scenario.company_id,
                user=self.env.user,
                input_refs=f'scenario:{scenario.id},mo:{mo.id}',
                output_summary=f'Simulated scenario {scenario.name} (live records unmodified).',
            )
        return True

    def action_mark_applied(self):
        self.write({'state': 'applied_manual'})
