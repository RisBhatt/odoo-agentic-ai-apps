# -*- coding: utf-8 -*-
import json
from collections import defaultdict
from datetime import timedelta

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools.float_utils import float_compare, float_is_zero


class MrpIntelligenceAnalysis(models.Model):
    _name = 'mrp.intelligence.analysis'
    _description = 'MRP Intelligence Analysis Run'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'run_timestamp desc, id desc'
    _check_company_auto = True

    name = fields.Char(
        string='Reference', required=True, copy=False, readonly=True,
        default=lambda self: _('New'),
    )
    company_id = fields.Many2one(
        'res.company', string='Company', required=True,
        default=lambda self: self.env.company, index=True,
    )
    warehouse_id = fields.Many2one(
        'stock.warehouse', string='Warehouse',
        domain="[('company_id', '=', company_id)]",
        check_company=True, index=True,
    )
    date_from = fields.Datetime(
        string='Horizon Start', required=True,
        default=fields.Datetime.now,
    )
    date_to = fields.Datetime(
        string='Horizon End', required=True,
        default=lambda self: fields.Datetime.now() + timedelta(days=14),
    )
    scope = fields.Selection([
        ('mo_readiness', 'MO Readiness Analysis'),
        ('shortage_scan', 'Shortage & Replenishment Scan'),
        ('capacity_risk', 'Work Center Capacity & Schedule Risk'),
        ('daily_briefing', 'Daily Production Intelligence Briefing'),
    ], string='Scope', required=True, default='mo_readiness', tracking=True)
    production_ids = fields.Many2many(
        'mrp.production', 'mrp_intel_analysis_production_rel',
        'analysis_id', 'production_id',
        string='Manufacturing Orders',
        domain="[('company_id', '=', company_id)]",
        check_company=True,
    )
    state = fields.Selection([
        ('draft', 'Draft'),
        ('running', 'Running'),
        ('done', 'Completed'),
        ('error', 'Error'),
        ('cancelled', 'Cancelled'),
    ], string='Status', required=True, default='draft', tracking=True, index=True)
    requester_id = fields.Many2one(
        'res.users', string='Requested By', required=True,
        default=lambda self: self.env.user, readonly=True,
    )
    run_timestamp = fields.Datetime(string='Last Run', readonly=True)
    idempotency_key = fields.Char(string='Idempotency Key', copy=False, index=True)
    summary = fields.Text(string='Deterministic Summary', readonly=True)
    ai_explanation = fields.Text(string='AI Narrative & Prioritization', readonly=True)
    ai_status = fields.Selection([
        ('not_used', 'Deterministic Only'),
        ('explained', 'AI Explained'),
        ('fallback', 'Deterministic Fallback'),
        ('error', 'AI Error (Fallback Used)'),
    ], string='AI Status', default='not_used', readonly=True)
    assumptions_note = fields.Text(string='Assumptions & Methodology', readonly=True)
    error_message = fields.Text(string='Last Error', readonly=True)

    line_ids = fields.One2many('mrp.intelligence.analysis.line', 'analysis_id', string='Findings')
    shortage_ids = fields.One2many('mrp.intelligence.shortage', 'analysis_id', string='Component Shortages')
    recommendation_ids = fields.One2many('mrp.intelligence.recommendation', 'analysis_id', string='Recommendations')
    scenario_ids = fields.One2many('mrp.intelligence.scenario', 'analysis_id', string='What-If Scenarios')
    alert_ids = fields.One2many('mrp.intelligence.alert', 'analysis_id', string='Operational Alerts')

    mo_count = fields.Integer(string='Analyzed MOs', compute='_compute_kpis', store=True)
    ready_mo_count = fields.Integer(string='Ready MOs', compute='_compute_kpis', store=True)
    at_risk_mo_count = fields.Integer(string='At-Risk MOs', compute='_compute_kpis', store=True)
    shortage_count = fields.Integer(string='Shortages', compute='_compute_kpis', store=True)
    critical_shortage_count = fields.Integer(string='Confirmed Shortages', compute='_compute_kpis', store=True)
    recommendation_count = fields.Integer(string='Recommendation Count', compute='_compute_kpis', store=True)
    alert_count = fields.Integer(string='Alerts', compute='_compute_kpis', store=True)

    @api.constrains('date_from', 'date_to')
    def _check_date_range(self):
        for rec in self:
            if rec.date_from and rec.date_to and rec.date_to < rec.date_from:
                raise ValidationError(_('Horizon End must be after Horizon Start.'))

    @api.depends(
        'line_ids.finding_type', 'line_ids.readiness_state',
        'shortage_ids.shortage_type', 'recommendation_ids.state', 'alert_ids.state',
    )
    def _compute_kpis(self):
        for rec in self:
            mo_lines = rec.line_ids.filtered(lambda l: l.finding_type == 'mo_readiness')
            rec.mo_count = len(mo_lines)
            rec.ready_mo_count = len(mo_lines.filtered(lambda l: l.readiness_state == 'ready'))
            rec.at_risk_mo_count = len(mo_lines.filtered(lambda l: l.readiness_state in ('at_risk', 'blocked')))
            rec.shortage_count = len(rec.shortage_ids)
            rec.critical_shortage_count = len(rec.shortage_ids.filtered(lambda s: s.shortage_type == 'confirmed'))
            rec.recommendation_count = len(rec.recommendation_ids)
            rec.alert_count = len(rec.alert_ids)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', _('New')) == _('New'):
                vals['name'] = self.env['ir.sequence'].next_by_code('mrp.intelligence.analysis') or _('New')
        return super().create(vals_list)

    def action_cancel(self):
        self.write({'state': 'cancelled'})

    def action_reset_draft(self):
        self.write({'state': 'draft', 'error_message': False})

    def _get_target_productions(self):
        """Return bounded set of MOs in the analysis company/warehouse/horizon."""
        self.ensure_one()
        self.env['mrp.production'].check_access('read')
        if self.production_ids:
            mos = self.production_ids.filtered(lambda m: m.company_id == self.company_id)
            if self.warehouse_id:
                mos = mos.filtered(lambda m: m.warehouse_id == self.warehouse_id)
            return mos

        domain = [
            ('company_id', '=', self.company_id.id),
            ('state', 'in', ('draft', 'confirmed', 'progress', 'to_close')),
            ('date_start', '<=', self.date_to),
        ]
        if self.warehouse_id:
            domain.append(('warehouse_id', '=', self.warehouse_id.id))
        return self.env['mrp.production'].search(domain, order='priority desc, date_start asc', limit=200)

    def _extract_mo_components(self, mo):
        """Return leaf component requirements in product default UoM without phantom double-counting."""
        components = defaultdict(lambda: {'required_qty': 0.0, 'reserved_qty': 0.0, 'source_moves': []})
        raw_moves = mo.move_raw_ids.filtered(lambda m: m.state != 'cancel')
        if raw_moves:
            for move in raw_moves:
                if move.product_id.type != 'consu':
                    continue
                req = move.product_uom._compute_quantity(move.product_uom_qty, move.product_id.uom_id, rounding_method='UP')
                res = move.product_uom._compute_quantity(move.quantity, move.product_id.uom_id, rounding_method='HALF-UP')
                bucket = components[move.product_id]
                bucket['required_qty'] += req
                bucket['reserved_qty'] += res
                bucket['source_moves'].append(move.id)
            return components

        if mo.bom_id:
            factor = mo.product_uom_qty / (mo.bom_id.product_qty or 1.0)
            _boms_done, lines_done = mo.bom_id.explode(
                mo.product_id,
                factor,
                picking_type=mo.picking_type_id,
                never_attribute_values=mo.never_product_template_attribute_value_ids,
            )
            for bom_line, line_data in lines_done:
                if bom_line.product_id.type != 'consu':
                    continue
                req = bom_line.product_uom_id._compute_quantity(line_data['qty'], bom_line.product_id.uom_id, rounding_method='UP')
                components[bom_line.product_id]['required_qty'] += req
        return components

    def _get_incoming_supply_info(self, product, warehouse, location):
        """Find earliest incoming stock move and total incoming quantity for a product/warehouse."""
        domain = [
            ('product_id', '=', product.id),
            ('company_id', '=', self.company_id.id),
            ('state', 'in', ('waiting', 'confirmed', 'assigned', 'partially_available')),
            ('location_dest_id', 'child_of', (warehouse.lot_stock_id or location).id),
        ]
        moves = self.env['stock.move'].search(domain, order='date asc', limit=20)
        earliest_date = moves[0].date if moves else False
        return earliest_date, len(moves)

    def _get_configured_routes_and_mto(self, product, warehouse):
        """Inspect actual configured Odoo routes and stock rules without inventing options."""
        routes = product.route_ids | product.categ_id.total_route_ids | (warehouse.route_ids if warehouse else self.env['stock.route'])
        rules = self.env['stock.rule'].search([
            ('route_id', 'in', routes.ids),
            ('company_id', 'in', [self.company_id.id, False]),
            '|', ('warehouse_id', '=', False), ('warehouse_id', '=', warehouse.id if warehouse else False),
        ])
        procure_methods = set(rules.mapped('procure_method'))
        if 'make_to_order' in procure_methods:
            mto_context = 'Make To Order (MTO) rule configured'
        elif 'mts_else_mto' in procure_methods:
            mto_context = 'MTS else MTO hybrid rule configured'
        elif 'make_to_stock' in procure_methods:
            mto_context = 'Make To Stock (MTS) rule configured'
        else:
            mto_context = 'No active procurement rule matched for this warehouse'
        return routes, rules, mto_context

    def _evaluate_shortages_and_recommendations(self, mos):
        """Compute deterministic component shortages and route-grounded replenishment options."""
        self.ensure_one()
        Shortage = self.env['mrp.intelligence.shortage']
        Recommendation = self.env['mrp.intelligence.recommendation']

        # Group demand by (product, location_src, warehouse)
        demand_buckets = {}
        mo_component_map = defaultdict(list)

        for mo in mos:
            comp_map = self._extract_mo_components(mo)
            wh = mo.warehouse_id or self.warehouse_id or self.env['stock.warehouse'].search([('company_id', '=', self.company_id.id)], limit=1)
            loc = mo.location_src_id or (wh.lot_stock_id if wh else self.env['stock.location'])
            for product, vals in comp_map.items():
                key = (product.id, loc.id, wh.id)
                if key not in demand_buckets:
                    demand_buckets[key] = {
                        'product': product,
                        'location': loc,
                        'warehouse': wh,
                        'required_qty': 0.0,
                        'reserved_qty': 0.0,
                        'need_date': mo.date_start or fields.Datetime.now(),
                        'mos': self.env['mrp.production'],
                        'source_move_ids': set(),
                    }
                b = demand_buckets[key]
                b['required_qty'] += vals['required_qty']
                b['reserved_qty'] += vals['reserved_qty']
                b['mos'] |= mo
                b['source_move_ids'].update(vals['source_moves'])
                if mo.date_start and mo.date_start < b['need_date']:
                    b['need_date'] = mo.date_start

        created_shortages = Shortage
        for (_pid, _lid, _wid), bucket in demand_buckets.items():
            product = bucket['product']
            loc = bucket['location']
            wh = bucket['warehouse']
            ctx = {}
            if wh:
                ctx['warehouse_id'] = wh.id
            if loc:
                ctx['location'] = loc.id
            p_ctx = product.with_context(**ctx)

            available_qty = p_ctx.qty_available
            free_qty = p_ctx.free_qty
            forecast_qty = p_ctx.virtual_available
            incoming_qty = p_ctx.incoming_qty
            outgoing_qty = p_ctx.outgoing_qty

            orderpoints = self.env['stock.warehouse.orderpoint'].search([
                ('product_id', '=', product.id),
                ('company_id', '=', self.company_id.id),
                '|', ('warehouse_id', '=', wh.id if wh else False), ('location_id', '=', loc.id if loc else False),
            ])
            safety_stock = sum(orderpoints.mapped('product_min_qty'))
            earliest_in_date, _in_count = self._get_incoming_supply_info(product, wh, loc)

            # Unreserved demand for draft/confirmed MOs
            unreserved_req = max(bucket['required_qty'] - bucket['reserved_qty'], 0.0)
            # For draft MOs without stock moves, virtual_available has not deducted their demand yet
            draft_only_qty = sum(
                self._extract_mo_components(m)[product]['required_qty']
                for m in bucket['mos'].filtered(lambda x: not x.move_raw_ids)
                if product in self._extract_mo_components(m)
            )
            effective_forecast = forecast_qty - draft_only_qty
            shortage_qty = 0.0
            shortage_type = False

            if float_compare(unreserved_req, max(free_qty, 0.0), precision_rounding=product.uom_id.rounding) > 0 and float_compare(available_qty, bucket['required_qty'], precision_rounding=product.uom_id.rounding) < 0:
                shortage_type = 'confirmed'
                shortage_qty = max(unreserved_req - max(free_qty, 0.0), max(-effective_forecast, 0.0))
            elif float_compare(effective_forecast, 0.0, precision_rounding=product.uom_id.rounding) < 0:
                shortage_type = 'forecast'
                shortage_qty = -effective_forecast
            elif earliest_in_date and bucket['need_date'] and earliest_in_date > bucket['need_date'] and float_compare(unreserved_req, max(free_qty, 0.0), precision_rounding=product.uom_id.rounding) > 0:
                shortage_type = 'date_specific'
                shortage_qty = unreserved_req - max(free_qty, 0.0)
            elif safety_stock > 0.0 and float_compare(effective_forecast, safety_stock, precision_rounding=product.uom_id.rounding) < 0:
                shortage_type = 'safety_stock'
                shortage_qty = safety_stock - effective_forecast

            routes, rules, mto_context = self._get_configured_routes_and_mto(product, wh)

            if shortage_type and not float_is_zero(shortage_qty, precision_rounding=product.uom_id.rounding):
                shortage_rec = Shortage.create({
                    'analysis_id': self.id,
                    'company_id': self.company_id.id,
                    'product_id': product.id,
                    'warehouse_id': wh.id if wh else False,
                    'location_id': loc.id if loc else False,
                    'required_qty': bucket['required_qty'],
                    'reserved_qty': bucket['reserved_qty'],
                    'available_qty': available_qty,
                    'free_qty': free_qty,
                    'forecast_qty': forecast_qty,
                    'incoming_qty': incoming_qty,
                    'outgoing_qty': outgoing_qty,
                    'safety_stock_qty': safety_stock,
                    'shortage_qty': shortage_qty,
                    'shortage_type': shortage_type,
                    'need_date': bucket['need_date'],
                    'expected_incoming_date': earliest_in_date,
                    'mto_mts_context': mto_context,
                    'affected_mo_ids': [(6, 0, bucket['mos'].ids)],
                    'evidence_notes': (
                        f"Source moves: {len(bucket['source_move_ids'])}; "
                        f"Routes: {', '.join(routes.mapped('name')) or 'None'}; "
                        f"Safety stock: {safety_stock:.2f}"
                    ),
                })
                created_shortages |= shortage_rec
                for mo in bucket['mos']:
                    mo_component_map[mo.id].append(shortage_rec)

                # Generate route-grounded replenishment recommendations
                self._create_route_recommendations(shortage_rec, product, wh, rules, mto_context, Recommendation)

        return created_shortages, mo_component_map

    def _create_route_recommendations(self, shortage, product, warehouse, rules, mto_context, Recommendation):
        """Create recommendations strictly matching configured Odoo routes/rules."""
        actions = set(rules.mapped('action'))
        created_any = False

        if 'buy' in actions:
            sellers = product.seller_ids.filtered(lambda s: not s.company_id or s.company_id == self.company_id)
            best_seller = sellers[:1]
            lead_days = best_seller.delay if best_seller else 0
            rec_vals = {
                'analysis_id': self.id,
                'company_id': self.company_id.id,
                'shortage_id': shortage.id,
                'product_id': product.id,
                'warehouse_id': warehouse.id if warehouse else False,
                'category': 'replenishment',
                'option_type': 'buy',
                'proposed_qty': shortage.shortage_qty,
                'expected_lead_days': lead_days,
                'partner_id': best_seller.partner_id.id if best_seller else False,
                'score': 90 if best_seller else 65,
                'explanation': (
                    f"Configured Buy rule found ({mto_context}). "
                    + (
                        f"Primary vendor {best_seller.partner_id.display_name} with {lead_days} day(s) lead time."
                        if best_seller
                        else "No vendor pricelist configured on product; planner review required before creating RFQ."
                    )
                ),
                'evidence_refs': f"product.product:{product.id},shortage:{shortage.id}",
                'proposed_values': json.dumps({
                    'product_id': product.id,
                    'qty': shortage.shortage_qty,
                    'partner_id': best_seller.partner_id.id if best_seller else False,
                    'warehouse_id': warehouse.id if warehouse else False,
                }),
            }
            Recommendation.create(rec_vals)
            created_any = True

        if 'manufacture' in actions:
            bom = self.env['mrp.bom']._bom_find(product, company_id=self.company_id.id)[product]
            if bom:
                opt_type = 'subcontract' if bom.type == 'subcontract' else 'manufacture'
                Recommendation.create({
                    'analysis_id': self.id,
                    'company_id': self.company_id.id,
                    'shortage_id': shortage.id,
                    'product_id': product.id,
                    'warehouse_id': warehouse.id if warehouse else False,
                    'category': 'replenishment',
                    'option_type': opt_type,
                    'proposed_qty': shortage.shortage_qty,
                    'expected_lead_days': int(product.produce_delay or 0),
                    'bom_id': bom.id,
                    'score': 85,
                    'explanation': (
                        f"Configured Manufacture rule and active BoM ({bom.display_name}, type={bom.type}) found ({mto_context})."
                    ),
                    'evidence_refs': f"mrp.bom:{bom.id},shortage:{shortage.id}",
                    'proposed_values': json.dumps({
                        'product_id': product.id,
                        'qty': shortage.shortage_qty,
                        'bom_id': bom.id,
                        'warehouse_id': warehouse.id if warehouse else False,
                    }),
                })
                created_any = True

        if 'pull' in actions or 'push' in actions:
            transfer_rules = rules.filtered(lambda r: r.action in ('pull', 'push') and r.location_src_id)
            if transfer_rules:
                rule = transfer_rules[:1]
                Recommendation.create({
                    'analysis_id': self.id,
                    'company_id': self.company_id.id,
                    'shortage_id': shortage.id,
                    'product_id': product.id,
                    'warehouse_id': warehouse.id if warehouse else False,
                    'category': 'replenishment',
                    'option_type': 'transfer',
                    'proposed_qty': shortage.shortage_qty,
                    'expected_lead_days': int(rule.delay or 0),
                    'score': 75,
                    'explanation': (
                        f"Configured internal transfer rule '{rule.name}' from {rule.location_src_id.display_name} "
                        f"to {rule.location_dest_id.display_name} ({mto_context})."
                    ),
                    'evidence_refs': f"stock.rule:{rule.id},shortage:{shortage.id}",
                    'proposed_values': json.dumps({'rule_id': rule.id, 'qty': shortage.shortage_qty}),
                })
                created_any = True

        if not created_any:
            Recommendation.create({
                'analysis_id': self.id,
                'company_id': self.company_id.id,
                'shortage_id': shortage.id,
                'product_id': product.id,
                'warehouse_id': warehouse.id if warehouse else False,
                'category': 'replenishment',
                'option_type': 'manual_review',
                'proposed_qty': shortage.shortage_qty,
                'score': 50,
                'explanation': (
                    f"No automated Buy/Manufacture/Transfer rule with master data matched for {product.display_name} "
                    f"({mto_context}). Manual planner review required."
                ),
                'evidence_refs': f"product.product:{product.id},shortage:{shortage.id}",
            })

    def _evaluate_workcenter_capacity(self, mos):
        """Evaluate work-center load vs configured resource calendar capacity in the horizon."""
        self.ensure_one()
        Line = self.env['mrp.intelligence.analysis.line']
        Alert = self.env['mrp.intelligence.alert']
        assumptions = []

        workcenters = self.env['mrp.workcenter']
        for mo in mos:
            workcenters |= mo.workorder_ids.mapped('workcenter_id')
            if not mo.workorder_ids and mo.bom_id:
                workcenters |= mo.bom_id.operation_ids.mapped('workcenter_id')

        if not workcenters:
            return []

        horizon_days = max((self.date_to - self.date_from).total_seconds() / 86400.0, 1.0)
        overload_threshold = float(
            self.env['ir.config_parameter'].sudo().get_param('mrp_intelligence_agent.capacity_overload_pct', '95.0')
        )
        overloaded_summary = []

        for wc in workcenters:
            cal = wc.resource_calendar_id or self.company_id.resource_calendar_id
            if cal:
                raw_hours = cal.get_work_hours_count(self.date_from, self.date_to, compute_leaves=True)
                cal_note = f"Calendar '{cal.display_name}' (leaves applied)"
            else:
                raw_hours = (horizon_days / 7.0) * 40.0
                cal_note = "Heuristic estimate: 40h/week (no resource calendar configured)"
                assumptions.append(f"{wc.display_name}: {cal_note}")

            efficiency = (wc.time_efficiency or 100.0) / 100.0
            general_cap = max([c.capacity for c in wc.capacity_ids if not c.product_id] or [1.0])
            effective_hours = raw_hours * efficiency * general_cap

            open_wos = self.env['mrp.workorder'].search([
                ('workcenter_id', '=', wc.id),
                ('company_id', '=', self.company_id.id),
                ('state', 'in', ('pending', 'waiting', 'ready', 'progress')),
                '|', ('date_start', '=', False), '&', ('date_start', '>=', self.date_from), ('date_start', '<=', self.date_to),
            ])
            planned_minutes = sum(open_wos.mapped('duration_expected'))

            # Include draft MOs in scope whose workorders have not been created yet
            for mo in mos.filtered(lambda m: not m.workorder_ids and m.bom_id):
                for op in mo.bom_id.operation_ids.filtered(lambda o: o.workcenter_id == wc):
                    qty_ratio = mo.product_uom_qty / (mo.bom_id.product_qty or 1.0)
                    planned_minutes += (op.time_cycle * qty_ratio) + wc.time_start + wc.time_stop

            planned_hours = planned_minutes / 60.0
            utilization = (planned_hours / effective_hours * 100.0) if effective_hours > 0 else 999.0

            risk_level = 'low'
            readiness = 'ready'
            reasons = [
                f"Planned {planned_hours:.1f}h vs {effective_hours:.1f}h effective capacity ({utilization:.1f}%).",
                f"{cal_note}; efficiency={wc.time_efficiency:.0f}%, parallel_cap={general_cap:.1f}.",
            ]
            if wc.working_state == 'blocked':
                risk_level = 'critical'
                readiness = 'blocked'
                reasons.append("Hard constraint: Work center is currently blocked.")
            elif utilization > overload_threshold:
                risk_level = 'high'
                readiness = 'at_risk'
                reasons.append(f"Overload warning: Utilization exceeds {overload_threshold:.0f}% threshold.")
                overloaded_summary.append({
                    'workcenter': wc.display_name,
                    'utilization_pct': round(utilization, 1),
                    'planned_hours': round(planned_hours, 2),
                    'effective_hours': round(effective_hours, 2),
                })
                Alert.create({
                    'analysis_id': self.id,
                    'company_id': self.company_id.id,
                    'category': 'capacity_overload',
                    'severity': 'high',
                    'res_model': 'mrp.workcenter',
                    'res_id': wc.id,
                    'title': _('Work Center Overload: %s (%.1f%%)', wc.display_name, utilization),
                    'description': '\n'.join(reasons),
                    'due_date': fields.Date.context_today(self),
                })

            Line.create({
                'analysis_id': self.id,
                'company_id': self.company_id.id,
                'finding_type': 'workcenter_capacity',
                'workcenter_id': wc.id,
                'planned_hours': planned_hours,
                'available_hours': effective_hours,
                'utilization_pct': utilization,
                'readiness_state': readiness,
                'risk_level': risk_level,
                'constraint_type': 'hard_constraint' if wc.working_state == 'blocked' else ('heuristic_warning' if not cal else 'hard_constraint'),
                'risk_reason': ' '.join(reasons),
            })

        if assumptions:
            self.assumptions_note = '\n'.join(assumptions)
        return overloaded_summary

    def action_run_analysis(self):
        """Execute deterministic analysis first, then optional AI explanation without blocking workflow."""
        if not self.env.user.has_group('mrp_intelligence_agent.group_mrp_intel_user'):
            raise AccessError(_('You do not have permission to run MRP intelligence analyses.'))

        RunLog = self.env['mrp.intelligence.run.log']
        Provider = self.env['mrp.intelligence.provider']

        for analysis in self:
            if analysis.company_id.id not in self.env.companies.ids:
                raise AccessError(_('Cross-company analysis execution is not permitted.'))

            analysis.write({
                'state': 'running',
                'run_timestamp': fields.Datetime.now(),
                'error_message': False,
            })
            # Clear prior generated outputs on re-run
            analysis.line_ids.unlink()
            analysis.shortage_ids.unlink()
            analysis.recommendation_ids.unlink()
            analysis.alert_ids.unlink()

            mos = analysis._get_target_productions()
            _shortages, mo_shortage_map = analysis._evaluate_shortages_and_recommendations(mos)

            now = fields.Datetime.now()
            Line = self.env['mrp.intelligence.analysis.line']
            Alert = self.env['mrp.intelligence.alert']

            for mo in mos:
                shortages_for_mo = mo_shortage_map.get(mo.id, [])
                is_overdue = bool(mo.date_deadline and mo.date_deadline < now and mo.state not in ('done', 'cancel'))
                has_confirmed_shortage = any(s.shortage_type == 'confirmed' for s in shortages_for_mo)

                if has_confirmed_shortage:
                    readiness_state = 'blocked'
                    risk_level = 'critical'
                elif shortages_for_mo or is_overdue:
                    readiness_state = 'at_risk'
                    risk_level = 'high' if is_overdue else 'medium'
                else:
                    readiness_state = 'ready'
                    risk_level = 'low'

                reasons = []
                if shortages_for_mo:
                    reasons.append(_('%d component shortage(s)/risk(s) detected.', len(shortages_for_mo)))
                if is_overdue:
                    reasons.append(_('MO deadline (%s) has passed.', fields.Datetime.to_string(mo.date_deadline)))
                    Alert.create({
                        'analysis_id': analysis.id,
                        'company_id': analysis.company_id.id,
                        'category': 'overdue_mo',
                        'severity': 'high',
                        'res_model': 'mrp.production',
                        'res_id': mo.id,
                        'title': _('Overdue MO: %s', mo.display_name),
                        'description': _('Manufacturing order %s is past deadline %s.', mo.display_name, mo.date_deadline),
                        'due_date': fields.Date.context_today(analysis),
                        'assigned_to': mo.user_id.id or self.env.user.id,
                    })
                if not mo.bom_id and not mo.move_raw_ids:
                    reasons.append(_('Missing BoM and raw component moves.'))
                    Alert.create({
                        'analysis_id': analysis.id,
                        'company_id': analysis.company_id.id,
                        'category': 'missing_data',
                        'severity': 'medium',
                        'res_model': 'mrp.production',
                        'res_id': mo.id,
                        'title': _('Missing BoM on MO: %s', mo.display_name),
                        'description': _('No Bill of Material or raw moves configured on %s.', mo.display_name),
                        'due_date': fields.Date.context_today(analysis),
                    })
                if not reasons:
                    reasons.append(_('All required components and schedule checks look ready.'))

                Line.create({
                    'analysis_id': analysis.id,
                    'company_id': analysis.company_id.id,
                    'finding_type': 'mo_readiness',
                    'production_id': mo.id,
                    'product_id': mo.product_id.id,
                    'planned_qty': mo.product_qty,
                    'required_date': mo.date_start,
                    'readiness_state': readiness_state,
                    'risk_level': risk_level,
                    'constraint_type': 'hard_constraint' if has_confirmed_shortage else 'heuristic_warning',
                    'risk_reason': ' '.join(reasons),
                })

            for shortage in analysis.shortage_ids.filtered(lambda s: s.shortage_type in ('confirmed', 'date_specific')):
                Alert.create({
                    'analysis_id': analysis.id,
                    'company_id': analysis.company_id.id,
                    'category': 'late_supply' if shortage.shortage_type == 'date_specific' else 'shortage',
                    'severity': 'critical' if shortage.shortage_type == 'confirmed' else 'high',
                    'res_model': 'product.product',
                    'res_id': shortage.product_id.id,
                    'title': _('Component %s: %s (%.2f %s)', shortage.shortage_type.replace('_', ' ').title(), shortage.product_id.display_name, shortage.shortage_qty, shortage.product_uom_id.display_name),
                    'description': shortage.evidence_notes or '',
                    'due_date': fields.Date.to_date(shortage.need_date) if shortage.need_date else fields.Date.context_today(analysis),
                })

            overloaded = []
            if analysis.scope in ('capacity_risk', 'daily_briefing', 'mo_readiness'):
                overloaded = analysis._evaluate_workcenter_capacity(mos)

            det_summary = (
                f"Analyzed {len(mos)} MO(s) in {analysis.company_id.display_name}: "
                f"{analysis.ready_mo_count} ready, {analysis.at_risk_mo_count} at-risk/blocked, "
                f"{analysis.shortage_count} component shortage(s) ({analysis.critical_shortage_count} confirmed), "
                f"{len(overloaded)} overloaded work center(s), {analysis.alert_count} operational alert(s)."
            )

            # Optional AI explanation layer (never blocks deterministic completion)
            provider = Provider._get_active_provider(analysis.company_id)
            ai_text = det_summary
            ai_status = 'not_used'
            if provider and Provider._is_ai_globally_enabled() and provider.provider_type != 'local_rule':
                payload = {
                    'analysis_ref': analysis.name,
                    'scope': analysis.scope,
                    'mo_count': len(mos),
                    'ready_mos': analysis.ready_mo_count,
                    'at_risk_mos': analysis.at_risk_mo_count,
                    'shortages': [{
                        'product': s.product_id.display_name,
                        'shortage_qty': s.shortage_qty,
                        'type': s.shortage_type,
                        'mto_mts': s.mto_mts_context,
                    } for s in analysis.shortage_ids[:15]],
                    'overloaded_workcenters': overloaded[:10],
                }
                ai_res = provider._invoke_structured_completion(
                    system_prompt=(
                        'You are an Odoo MRP planning assistant. Explain ONLY the provided deterministic facts. '
                        'Do not invent quantities, routes, or suppliers. Return JSON {"summary": "...", "priorities": ["..."]}.'
                    ),
                    structured_payload=payload,
                    operation='daily_briefing' if analysis.scope == 'daily_briefing' else 'readiness_analysis',
                    company=analysis.company_id,
                    user=self.env.user,
                    input_refs=f'mrp.intelligence.analysis:{analysis.id}',
                    idempotency_key=analysis.idempotency_key or False,
                )
                if ai_res.get('status') == 'success' and ai_res.get('data'):
                    data = ai_res['data']
                    ai_text = Provider._sanitize_untrusted_text(data.get('summary') or det_summary)
                    priorities = data.get('priorities') or []
                    if isinstance(priorities, list) and priorities:
                        clean_items = [f"- {Provider._sanitize_untrusted_text(p)}" for p in priorities[:5]]
                        ai_text = f"{ai_text}\n\nPriorities:\n" + "\n".join(clean_items)
                    ai_status = 'explained'
                else:
                    ai_status = 'fallback'
            else:
                RunLog._record_event(
                    operation='daily_briefing' if analysis.scope == 'daily_briefing' else 'readiness_analysis',
                    status='success',
                    company=analysis.company_id,
                    user=self.env.user,
                    input_refs=f'mrp.intelligence.analysis:{analysis.id}',
                    output_summary=det_summary,
                    idempotency_key=analysis.idempotency_key or False,
                )

            analysis.write({
                'state': 'done',
                'summary': det_summary,
                'ai_explanation': ai_text,
                'ai_status': ai_status,
            })
        return True

    @api.model
    def _cron_run_daily_briefing(self):
        """Scheduled daily briefing per company with bounded horizon."""
        horizon_days = int(self.env['ir.config_parameter'].sudo().get_param('mrp_intelligence_agent.default_horizon_days', '14'))
        now = fields.Datetime.now()
        today_str = fields.Date.to_string(fields.Date.today())
        for company in self.env['res.company'].search([]):
            idem = f'daily_briefing:{company.id}:{today_str}'
            existing = self.search([('company_id', '=', company.id), ('idempotency_key', '=', idem)], limit=1)
            if existing:
                continue
            analysis = self.with_company(company).create({
                'company_id': company.id,
                'scope': 'daily_briefing',
                'date_from': now,
                'date_to': now + timedelta(days=max(horizon_days, 1)),
                'idempotency_key': idem,
            })
            analysis.action_run_analysis()
        return True


class MrpIntelligenceAnalysisLine(models.Model):
    _name = 'mrp.intelligence.analysis.line'
    _description = 'MRP Intelligence Analysis Finding'
    _order = 'risk_level desc, id asc'
    _check_company_auto = True

    analysis_id = fields.Many2one('mrp.intelligence.analysis', string='Analysis', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one('res.company', string='Company', required=True, index=True)
    finding_type = fields.Selection([
        ('mo_readiness', 'Manufacturing Order Readiness'),
        ('workcenter_capacity', 'Work Center Capacity'),
    ], string='Finding Type', required=True, default='mo_readiness')
    production_id = fields.Many2one('mrp.production', string='Manufacturing Order', check_company=True, index=True)
    product_id = fields.Many2one('product.product', string='Product', check_company=True)
    workcenter_id = fields.Many2one('mrp.workcenter', string='Work Center', check_company=True)
    planned_qty = fields.Float(string='Planned Qty', digits='Product Unit')
    planned_hours = fields.Float(string='Planned Hours', digits=(12, 2))
    available_hours = fields.Float(string='Available Hours', digits=(12, 2))
    utilization_pct = fields.Float(string='Utilization (%)', digits=(8, 1))
    required_date = fields.Datetime(string='Required Date')
    readiness_state = fields.Selection([
        ('ready', 'Ready'),
        ('at_risk', 'At Risk'),
        ('blocked', 'Blocked'),
    ], string='Readiness', required=True, default='ready')
    risk_level = fields.Selection([
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
        ('critical', 'Critical'),
    ], string='Risk Level', required=True, default='low')
    constraint_type = fields.Selection([
        ('hard_constraint', 'Hard Constraint'),
        ('heuristic_warning', 'Heuristic Warning'),
    ], string='Classification', default='hard_constraint')
    risk_reason = fields.Text(string='Evidence & Reason')


class MrpIntelligenceShortage(models.Model):
    _name = 'mrp.intelligence.shortage'
    _description = 'MRP Intelligence Component Shortage'
    _order = 'shortage_type asc, need_date asc, id asc'
    _check_company_auto = True

    analysis_id = fields.Many2one('mrp.intelligence.analysis', string='Analysis', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one('res.company', string='Company', required=True, index=True)
    product_id = fields.Many2one('product.product', string='Component', required=True, check_company=True, index=True)
    product_uom_id = fields.Many2one('uom.uom', related='product_id.uom_id', string='Unit')
    warehouse_id = fields.Many2one('stock.warehouse', string='Warehouse', check_company=True)
    location_id = fields.Many2one('stock.location', string='Location', check_company=True)
    required_qty = fields.Float(string='Required Qty', digits='Product Unit')
    reserved_qty = fields.Float(string='Reserved Qty', digits='Product Unit')
    available_qty = fields.Float(string='On Hand Qty', digits='Product Unit')
    free_qty = fields.Float(string='Free (Unreserved) Qty', digits='Product Unit')
    forecast_qty = fields.Float(string='Forecast Qty', digits='Product Unit')
    incoming_qty = fields.Float(string='Incoming Qty', digits='Product Unit')
    outgoing_qty = fields.Float(string='Outgoing Qty', digits='Product Unit')
    safety_stock_qty = fields.Float(string='Safety Stock (Min)', digits='Product Unit')
    shortage_qty = fields.Float(string='Shortage Qty', digits='Product Unit')
    shortage_type = fields.Selection([
        ('confirmed', 'Confirmed Shortage'),
        ('date_specific', 'Date-Specific / Late Supply'),
        ('forecast', 'Forecast Deficit'),
        ('safety_stock', 'Safety Stock Risk'),
    ], string='Shortage Classification', required=True, default='confirmed')
    need_date = fields.Datetime(string='Required Date')
    expected_incoming_date = fields.Datetime(string='Next Incoming Supply')
    mto_mts_context = fields.Char(string='MTO / MTS Context')
    affected_mo_ids = fields.Many2many(
        'mrp.production', 'mrp_intel_shortage_production_rel',
        'shortage_id', 'production_id', string='Affected MOs',
        check_company=True,
    )
    evidence_notes = fields.Text(string='Stock Evidence')
