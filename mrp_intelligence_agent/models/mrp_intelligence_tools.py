# -*- coding: utf-8 -*-
from datetime import timedelta

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError, ValidationError


READ_ONLY_TOOLS = frozenset({
    'get_mo_details',
    'get_bom_explosion',
    'get_component_forecast',
    'get_stock_moves_context',
    'get_routes_and_rules',
    'get_vendor_lead_time',
    'get_workcenter_calendar',
    'get_workcenter_load',
    'get_open_mos',
    'get_orderpoint_settings',
})

SIMULATION_TOOLS = frozenset({
    'simulate_material_shortage',
    'simulate_replenishment_option',
    'simulate_schedule_scenario',
})

DRAFT_TOOLS = frozenset({
    'prepare_draft_rfq',
    'prepare_draft_mo',
    'create_planner_activity',
    'save_scenario',
})

FORBIDDEN_TOOLS = frozenset({
    'confirm_mo',
    'mark_workorder_done',
    'validate_stock_picking',
    'reserve_stock',
    'unreserve_stock',
    'change_bom_master',
    'change_routing_master',
    'post_vendor_bill',
    'release_payment',
})


class MrpIntelligenceToolRegistry(models.AbstractModel):
    _name = 'mrp.intelligence.tool.registry'
    _description = 'MRP Intelligence Strict Tool Allowlist & Execution Boundary'

    @api.model
    def execute_tool(self, tool_name, params=None, *, explicit_user_action=False):
        """Execute an allowlisted tool after validating permissions, company context, and boundaries."""
        params = dict(params or {})
        RunLog = self.env['mrp.intelligence.run.log']

        if tool_name in FORBIDDEN_TOOLS:
            RunLog._record_refusal(
                operation='tool_call',
                status='rejected',
                input_refs=f'tool:{tool_name}',
                error_category='forbidden_tool',
                error_message=f'Autonomous tool "{tool_name}" is strictly forbidden.',
            )
            raise AccessError(_('Tool "%s" is forbidden and cannot be executed autonomously.', tool_name))

        if tool_name not in (READ_ONLY_TOOLS | SIMULATION_TOOLS | DRAFT_TOOLS):
            RunLog._record_refusal(
                operation='tool_call',
                status='rejected',
                input_refs=f'tool:{tool_name}',
                error_category='validation_error',
                error_message=f'Tool "{tool_name}" is not in the allowlist.',
            )
            raise ValidationError(_('Tool "%s" is not in the MRP Intelligence allowlist.', tool_name))

        if not self.env.user.has_group('mrp_intelligence_agent.group_mrp_intel_user'):
            RunLog._record_refusal(
                operation='tool_call',
                status='rejected',
                input_refs=f'tool:{tool_name}',
                error_category='permission_denied',
                error_message='User lacks MRP Intelligence User group.',
            )
            raise AccessError(_('You do not have permission to execute MRP Intelligence tools.'))

        if tool_name in DRAFT_TOOLS:
            if not explicit_user_action:
                RunLog._record_refusal(
                    operation='tool_call',
                    status='rejected',
                    input_refs=f'tool:{tool_name}',
                    error_category='permission_denied',
                    error_message='Draft tool rejected without explicit user action.',
                )
                raise AccessError(_('Draft-creation tool "%s" requires an explicit user action.', tool_name))
            provider = self.env['mrp.intelligence.provider']._get_active_provider(self.env.company)
            if tool_name in ('prepare_draft_rfq', 'prepare_draft_mo') and provider and not provider.enable_draft_tools:
                # Allow if user explicitly triggers from UI wizard/button, but respect provider flag when invoked via AI tool loop.
                if params.get('from_ai_loop'):
                    RunLog._record_refusal(
                        operation='tool_call',
                        status='rejected',
                        input_refs=f'tool:{tool_name}',
                        error_category='permission_denied',
                        error_message='Draft tool disabled by the active AI provider policy.',
                    )
                    raise AccessError(_('Draft-creation tools are disabled in the active AI provider policy.'))

        handler = getattr(self, f'_tool_{tool_name}', None)
        if not handler:
            raise ValidationError(_('Missing handler for tool "%s".', tool_name))

        result = handler(params)
        RunLog._record_event(
            operation='tool_call',
            status='success',
            input_refs=f'tool:{tool_name}',
            output_summary=f'Tool {tool_name} executed successfully.',
            approval_status='approved' if tool_name in DRAFT_TOOLS else 'not_applicable',
        )
        return result

    def _check_company_record(self, record):
        if not record.exists():
            raise ValidationError(_('Referenced record does not exist.'))
        record.check_access('read')
        if hasattr(record, 'company_id') and record.company_id and record.company_id.id not in self.env.companies.ids:
            raise AccessError(_('Cross-company access denied for %s.', record.display_name))

    def _tool_get_mo_details(self, params):
        mo = self.env['mrp.production'].browse(int(params.get('production_id', 0)))
        self._check_company_record(mo)
        return {
            'id': mo.id,
            'name': mo.name,
            'product_id': mo.product_id.id,
            'product_name': mo.product_id.display_name,
            'product_qty': mo.product_qty,
            'uom': mo.product_uom_id.display_name,
            'state': mo.state,
            'priority': mo.priority,
            'date_start': fields.Datetime.to_string(mo.date_start) if mo.date_start else False,
            'date_finished': fields.Datetime.to_string(mo.date_finished) if mo.date_finished else False,
            'date_deadline': fields.Datetime.to_string(mo.date_deadline) if mo.date_deadline else False,
            'warehouse_id': mo.warehouse_id.id,
            'location_src_id': mo.location_src_id.id,
            'bom_id': mo.bom_id.id,
            'components_availability_state': mo.components_availability_state,
            'reservation_state': mo.reservation_state,
        }

    def _tool_get_bom_explosion(self, params):
        mo_id = params.get('production_id')
        if mo_id:
            mo = self.env['mrp.production'].browse(int(mo_id))
            self._check_company_record(mo)
            bom = mo.bom_id
            product = mo.product_id
            qty = mo.product_uom_qty
            picking_type = mo.picking_type_id
            never_attrs = mo.never_product_template_attribute_value_ids
        else:
            bom = self.env['mrp.bom'].browse(int(params.get('bom_id', 0)))
            self._check_company_record(bom)
            product = self.env['product.product'].browse(int(params.get('product_id', 0))) or bom.product_id or bom.product_tmpl_id.product_variant_id
            qty = float(params.get('quantity', bom.product_qty or 1.0))
            picking_type = bom.picking_type_id
            never_attrs = False

        if not bom:
            return {'lines': [], 'note': 'No BoM configured.'}
        bom.check_access('read')
        factor = qty / (bom.product_qty or 1.0)
        boms_done, lines_done = bom.explode(product, factor, picking_type=picking_type, never_attribute_values=never_attrs)
        exploded = []
        for bom_line, line_data in lines_done:
            exploded.append({
                'bom_line_id': bom_line.id,
                'product_id': bom_line.product_id.id,
                'product_name': bom_line.product_id.display_name,
                'qty': line_data['qty'],
                'uom': bom_line.product_uom_id.display_name,
                'parent_bom_id': bom_line.bom_id.id,
            })
        return {
            'bom_id': bom.id,
            'bom_type': bom.type,
            'boms_exploded_count': len(boms_done),
            'lines': exploded,
        }

    def _tool_get_component_forecast(self, params):
        product = self.env['product.product'].browse(int(params.get('product_id', 0)))
        self._check_company_record(product)
        warehouse_id = int(params.get('warehouse_id') or 0)
        location_id = int(params.get('location_id') or 0)
        ctx = {}
        if warehouse_id:
            wh = self.env['stock.warehouse'].browse(warehouse_id)
            self._check_company_record(wh)
            ctx['warehouse_id'] = wh.id
        if location_id:
            loc = self.env['stock.location'].browse(location_id)
            self._check_company_record(loc)
            ctx['location'] = loc.id
        p = product.with_context(**ctx)
        return {
            'product_id': product.id,
            'product_name': product.display_name,
            'qty_available': p.qty_available,
            'free_qty': p.free_qty,
            'virtual_available': p.virtual_available,
            'incoming_qty': p.incoming_qty,
            'outgoing_qty': p.outgoing_qty,
        }

    def _tool_get_stock_moves_context(self, params):
        product = self.env['product.product'].browse(int(params.get('product_id', 0)))
        self._check_company_record(product)
        company_id = int(params.get('company_id') or self.env.company.id)
        if company_id not in self.env.companies.ids:
            raise AccessError(_('Cross-company access denied.'))
        self.env['stock.move'].check_access('read')
        moves = self.env['stock.move'].search([
            ('product_id', '=', product.id),
            ('company_id', '=', company_id),
            ('state', 'in', ('waiting', 'confirmed', 'assigned', 'partially_available')),
        ], order='date asc', limit=30)
        return {
            'moves': [{
                'id': m.id,
                'reference': m.reference,
                'state': m.state,
                'qty': m.product_uom_qty,
                'reserved_qty': m.quantity,
                'date': fields.Datetime.to_string(m.date) if m.date else False,
                'location_id': m.location_id.display_name,
                'location_dest_id': m.location_dest_id.display_name,
                'usage_src': m.location_id.usage,
                'usage_dest': m.location_dest_id.usage,
            } for m in moves],
        }

    def _tool_get_routes_and_rules(self, params):
        product = self.env['product.product'].browse(int(params.get('product_id', 0)))
        self._check_company_record(product)
        warehouse_id = int(params.get('warehouse_id') or 0)
        wh = self.env['stock.warehouse'].browse(warehouse_id) if warehouse_id else self.env['stock.warehouse'].search([('company_id', '=', self.env.company.id)], limit=1)
        if wh:
            self._check_company_record(wh)
        # Same resolution as the analysis engine: only rules that actually
        # replenish the warehouse stock location (mirrors stock.rule._get_rule).
        Analysis = self.env['mrp.intelligence.analysis']
        routes, rules = Analysis._get_replenishment_rules(product, wh, wh.lot_stock_id if wh else False)
        mto_context = Analysis._get_procurement_context(product, rules, self.env['stock.move'], 0.0)
        return {
            'product_id': product.id,
            'routes': [{'id': r.id, 'name': r.display_name} for r in routes],
            'rules': [{
                'id': r.id,
                'name': r.name,
                'action': r.action,
                'procure_method': r.procure_method,
                'delay': r.delay,
                'route': r.route_id.display_name,
            } for r in rules],
            'mto_mts_context': mto_context,
        }

    def _tool_get_vendor_lead_time(self, params):
        product = self.env['product.product'].browse(int(params.get('product_id', 0)))
        self._check_company_record(product)
        sellers = product.seller_ids.filtered(lambda s: not s.company_id or s.company_id in self.env.companies)
        return {
            'sellers': [{
                'partner_id': s.partner_id.id,
                'partner_name': s.partner_id.display_name,
                'delay': s.delay,
                'min_qty': s.min_qty,
                'price': s.price,
            } for s in sellers],
        }

    def _tool_get_workcenter_calendar(self, params):
        wc = self.env['mrp.workcenter'].browse(int(params.get('workcenter_id', 0)))
        self._check_company_record(wc)
        cal = wc.resource_calendar_id or wc.company_id.resource_calendar_id
        start_dt = fields.Datetime.to_datetime(params.get('date_from')) if params.get('date_from') else fields.Datetime.now()
        end_dt = fields.Datetime.to_datetime(params.get('date_to')) if params.get('date_to') else start_dt + timedelta(days=14)
        available_hours = cal.get_work_hours_count(start_dt, end_dt, compute_leaves=True) if cal else 0.0
        return {
            'workcenter_id': wc.id,
            'name': wc.display_name,
            'calendar_name': cal.display_name if cal else False,
            'available_hours': available_hours,
            'time_efficiency': wc.time_efficiency,
            'working_state': wc.working_state,
        }

    def _tool_get_workcenter_load(self, params):
        wc = self.env['mrp.workcenter'].browse(int(params.get('workcenter_id', 0)))
        self._check_company_record(wc)
        start_dt = fields.Datetime.to_datetime(params.get('date_from')) if params.get('date_from') else fields.Datetime.now()
        end_dt = fields.Datetime.to_datetime(params.get('date_to')) if params.get('date_to') else start_dt + timedelta(days=14)
        self.env['mrp.workorder'].check_access('read')
        wos = self.env['mrp.workorder'].search([
            ('workcenter_id', '=', wc.id),
            ('state', 'in', ('blocked', 'ready', 'progress')),
            ('production_id.state', 'not in', ('done', 'cancel')),
            ('company_id', 'in', self.env.companies.ids),
            '|', ('date_start', '=', False), ('date_start', '<=', end_dt),
        ])
        planned_minutes = sum(
            max(wo.duration_expected - (wo.duration if wo.state == 'progress' else 0.0), 0.0)
            for wo in wos
        )
        return {
            'workcenter_id': wc.id,
            'workorder_count': len(wos),
            'planned_minutes': planned_minutes,
            'planned_hours': round(planned_minutes / 60.0, 2),
        }

    def _tool_get_open_mos(self, params):
        self.env['mrp.production'].check_access('read')
        company_id = int(params.get('company_id') or self.env.company.id)
        if company_id not in self.env.companies.ids:
            raise AccessError(_('Cross-company access denied.'))
        domain = [
            ('company_id', '=', company_id),
            ('state', 'in', ('draft', 'confirmed', 'progress', 'to_close')),
        ]
        if params.get('warehouse_id'):
            domain.append(('warehouse_id', '=', int(params['warehouse_id'])))
        mos = self.env['mrp.production'].search(domain, order='date_start asc', limit=int(params.get('limit') or 50))
        return {
            'mos': [{
                'id': m.id,
                'name': m.name,
                'product': m.product_id.display_name,
                'qty': m.product_qty,
                'state': m.state,
                'date_start': fields.Datetime.to_string(m.date_start) if m.date_start else False,
            } for m in mos],
        }

    def _tool_get_orderpoint_settings(self, params):
        product = self.env['product.product'].browse(int(params.get('product_id', 0)))
        self._check_company_record(product)
        self.env['stock.warehouse.orderpoint'].check_access('read')
        ops = self.env['stock.warehouse.orderpoint'].search([
            ('product_id', '=', product.id),
            ('company_id', 'in', self.env.companies.ids),
        ])
        return {
            'orderpoints': [{
                'id': op.id,
                'warehouse_id': op.warehouse_id.id,
                'location_id': op.location_id.id,
                'product_min_qty': op.product_min_qty,
                'product_max_qty': op.product_max_qty,
                'qty_multiple': op.qty_multiple,
                'route_id': op.route_id.display_name if op.route_id else False,
            } for op in ops],
        }

    def _tool_simulate_material_shortage(self, params):
        forecast = self._tool_get_component_forecast(params)
        required_qty = float(params.get('required_qty') or 0.0)
        projected = forecast['virtual_available'] - required_qty
        return {
            'product_id': forecast['product_id'],
            'required_qty': required_qty,
            'current_free_qty': forecast['free_qty'],
            'current_virtual_available': forecast['virtual_available'],
            'simulated_post_demand_virtual': projected,
            'simulated_shortage_qty': max(-projected, 0.0),
            'read_only': True,
        }

    def _tool_simulate_replenishment_option(self, params):
        routes = self._tool_get_routes_and_rules(params)
        vendors = self._tool_get_vendor_lead_time(params)
        return {
            'product_id': routes['product_id'],
            'configured_actions': list({r['action'] for r in routes['rules']}),
            'vendor_count': len(vendors['sellers']),
            'read_only': True,
        }

    def _tool_simulate_schedule_scenario(self, params):
        mo = self.env['mrp.production'].browse(int(params.get('production_id', 0)))
        self._check_company_record(mo)
        new_qty = float(params.get('planned_qty') or mo.product_qty)
        ratio = new_qty / (mo.product_qty or 1.0)
        return {
            'production_id': mo.id,
            'original_qty': mo.product_qty,
            'simulated_qty': new_qty,
            'original_duration_minutes': mo.duration_expected,
            'simulated_duration_minutes': round(mo.duration_expected * ratio, 2),
            'live_records_modified': False,
        }

    def _tool_prepare_draft_rfq(self, params):
        rec = self.env['mrp.intelligence.recommendation'].browse(int(params.get('recommendation_id', 0)))
        self._check_company_record(rec)
        po = rec.action_create_draft_rfq()
        return {'created_po_id': po.get('res_id') if isinstance(po, dict) else False}

    def _tool_prepare_draft_mo(self, params):
        rec = self.env['mrp.intelligence.recommendation'].browse(int(params.get('recommendation_id', 0)))
        self._check_company_record(rec)
        mo = rec.action_create_draft_mo()
        return {'created_mo_id': mo.get('res_id') if isinstance(mo, dict) else False}

    def _tool_create_planner_activity(self, params):
        alert = self.env['mrp.intelligence.alert'].browse(int(params.get('alert_id', 0)))
        self._check_company_record(alert)
        alert.action_schedule_activity()
        return {'alert_id': alert.id, 'activity_scheduled': True}

    def _tool_save_scenario(self, params):
        scenario = self.env['mrp.intelligence.scenario'].browse(int(params.get('scenario_id', 0)))
        self._check_company_record(scenario)
        scenario.action_run_simulation()
        return {'scenario_id': scenario.id, 'state': scenario.state}
