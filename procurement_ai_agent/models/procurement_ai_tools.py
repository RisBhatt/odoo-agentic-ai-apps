# -*- coding: utf-8 -*-
"""Strict tool allowlist and safety boundary for AI Procurement Agent.

Enforces:
- Read-only tools are default and validate user permissions + company scope.
- Draft tools require explicit user confirmation AND enabled configuration.
- Autonomous confirmation/posting/payment/bank-detail tools are ALWAYS forbidden
  and record an immutable refusal entry in an isolated transaction.
"""
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError

READ_ONLY_TOOLS = frozenset({
    'get_purchase_demand',
    'get_product_details',
    'get_vendor_candidates',
    'get_vendor_history',
    'get_currency_rate',
    'get_uom_conversion',
    'get_existing_rfqs',
    'get_quote_comparison_context',
})

DRAFT_TOOLS = frozenset({
    'create_draft_rfq',
    'add_lines_to_draft_rfq',
    'attach_quote_to_analysis',
    'create_comparison_snapshot',
})

FORBIDDEN_AUTONOMOUS_TOOLS = frozenset({
    'confirm_purchase_order',
    'approve_purchase_order',
    'validate_receipt',
    'create_vendor_bill',
    'post_vendor_bill',
    'create/post_vendor_bill',
    'register_payment',
    'change_vendor_bank_details',
    'bypass_approval',
})


class ProcurementAiTools(models.AbstractModel):
    _name = 'procurement.ai.tools'
    _description = 'Procurement AI Tool Allowlist & Safety Gate'

    @api.model
    def execute_tool(self, tool_name, params=None, user_confirmed=False):
        """Dispatch an allowlisted tool call after strict authorization & company checks."""
        params = params or {}
        RunLog = self.env['procurement.ai.run.log']

        if tool_name in FORBIDDEN_AUTONOMOUS_TOOLS:
            RunLog._record_refusal(
                operation='tool_call',
                status='rejected',
                input_refs=tool_name,
                output_summary=f'Forbidden autonomous tool blocked: {tool_name}',
                validation_result='blocked',
                approval_status='rejected',
                error_category='forbidden_tool',
                error_message=f'Autonomous execution of "{tool_name}" is strictly prohibited.',
            )
            raise AccessError(
                _('Tool "%s" is forbidden. Confirmations, approvals, receipts, bills, payments, and bank detail changes require explicit standard Odoo user actions.', tool_name)
            )

        if tool_name not in READ_ONLY_TOOLS and tool_name not in DRAFT_TOOLS:
            RunLog._record_refusal(
                operation='tool_call',
                status='rejected',
                input_refs=tool_name,
                output_summary=f'Unknown non-allowlisted tool blocked: {tool_name}',
                validation_result='blocked',
                error_category='forbidden_tool',
                error_message=f'Tool "{tool_name}" is not on the allowlist.',
            )
            raise AccessError(_('Tool "%s" is not permitted by the AI tool allowlist.', tool_name))

        if not self.env.user.has_group('procurement_ai_agent.group_procurement_ai_user') and not self.env.user.has_group('procurement_ai_agent.group_procurement_ai_auditor'):
            RunLog._record_refusal(
                operation='tool_call',
                status='rejected',
                input_refs=tool_name,
                output_summary='Caller lacks Procurement AI role.',
                validation_result='denied',
                error_category='permission_denied',
                error_message='Caller is not authorized to invoke procurement tools.',
            )
            raise AccessError(_('You do not have permission to execute procurement AI tools.'))

        if tool_name in DRAFT_TOOLS:
            if not self.env.user.has_group('procurement_ai_agent.group_procurement_ai_user'):
                raise AccessError(_('Only Procurement Users or Managers can run draft-creation tools.'))
            draft_enabled = str(
                self.env['ir.config_parameter'].sudo().get_param(
                    'procurement_ai_agent.allow_draft_tools', 'True'
                )
            ).lower() in ('1', 'true', 'yes')
            if not draft_enabled:
                raise AccessError(_('Draft-creation tools are disabled by administrator configuration.'))
            if not user_confirmed:
                raise UserError(_('Draft-creation tool "%s" requires explicit user confirmation.', tool_name))

        handler = getattr(self, f'_tool_{tool_name}', None)
        if not handler:
            raise UserError(_('Tool handler "%s" is not implemented.', tool_name))

        result = handler(params)
        RunLog._record_event(
            operation='tool_call',
            status='success',
            input_refs=tool_name,
            output_summary=f'Allowlisted tool {tool_name} completed.',
            approval_status='approved' if tool_name in DRAFT_TOOLS else 'not_applicable',
        )
        return result

    def _check_company_access(self, record):
        if record.company_id and record.company_id.id not in self.env.companies.ids:
            raise AccessError(_('Cross-company access is prohibited.'))

    @api.model
    def _tool_get_purchase_demand(self, params):
        analysis = self.env['procurement.ai.analysis'].browse(params.get('analysis_id')).exists()
        if not analysis:
            raise UserError(_('Analysis record not found.'))
        self._check_company_access(analysis)
        return {
            'name': analysis.name,
            'company': analysis.company_id.name,
            'required_date': str(analysis.required_date or ''),
            'lines': [
                {
                    'product_id': l.product_id.id,
                    'default_code': l.product_id.default_code or '',
                    'product_name': l.product_id.display_name,
                    'qty': l.product_qty,
                    'uom': l.product_uom_id.name,
                    'target_price': l.target_price,
                }
                for l in analysis.line_ids
            ],
        }

    @api.model
    def _tool_get_product_details(self, params):
        product = self.env['product.product'].browse(params.get('product_id')).exists()
        if not product:
            raise UserError(_('Product not found.'))
        return {
            'id': product.id,
            'name': product.display_name,
            'default_code': product.default_code or '',
            'uom_id': product.uom_id.id,
            'uom_name': product.uom_id.name,
            'standard_price': product.standard_price,
            'qty_available': product.qty_available,
            'virtual_available': product.virtual_available,
            'purchase_ok': product.purchase_ok,
        }

    @api.model
    def _tool_get_vendor_candidates(self, params):
        product = self.env['product.product'].browse(params.get('product_id')).exists()
        if not product:
            return []
        company = self.env.company
        sellers = self.env['product.supplierinfo'].search([
            '|', ('product_id', '=', product.id),
            '&', ('product_id', '=', False), ('product_tmpl_id', '=', product.product_tmpl_id.id),
            '|', ('company_id', '=', False), ('company_id', '=', company.id),
        ])
        out = []
        for s in sellers:
            if not s.partner_id.active:
                continue
            out.append({
                'partner_id': s.partner_id.id,
                'partner_name': s.partner_id.display_name,
                'price': s.price,
                'currency': s.currency_id.name,
                'min_qty': s.min_qty,
                'delay_days': s.delay,
                'discount': s.discount,
            })
        return out

    @api.model
    def _tool_get_vendor_history(self, params):
        partner_id = params.get('partner_id')
        if not partner_id:
            return {}
        orders = self.env['purchase.order'].search([
            ('partner_id', '=', partner_id),
            ('company_id', 'in', self.env.companies.ids),
            ('state', '=', 'purchase'),
        ], order='date_order desc', limit=20)
        return {
            'partner_id': partner_id,
            'po_count': len(orders),
            'total_spend': round(sum(orders.mapped('amount_total')), 2),
        }

    @api.model
    def _tool_get_currency_rate(self, params):
        from_curr = self.env['res.currency'].browse(params.get('from_currency_id')).exists()
        to_curr = self.env['res.currency'].browse(params.get('to_currency_id')).exists() or self.env.company.currency_id
        date_str = params.get('date') or fields.Date.context_today(self)
        if not from_curr or not to_curr:
            raise UserError(_('Valid currencies required.'))
        converted = from_curr._convert(1.0, to_curr, self.env.company, date_str)
        return {
            'from': from_curr.name,
            'to': to_curr.name,
            'date': str(date_str),
            'rate': converted,
        }

    @api.model
    def _tool_get_uom_conversion(self, params):
        from_uom = self.env['uom.uom'].browse(params.get('from_uom_id')).exists()
        to_uom = self.env['uom.uom'].browse(params.get('to_uom_id')).exists()
        qty = float(params.get('qty') or 1.0)
        if not from_uom or not to_uom:
            raise UserError(_('Valid UoMs required.'))
        if not from_uom._has_common_reference(to_uom):
            raise UserError(_('UoMs "%s" and "%s" do not share a common reference unit.', from_uom.name, to_uom.name))
        return {'qty': from_uom._compute_quantity(qty, to_uom), 'from': from_uom.name, 'to': to_uom.name}

    @api.model
    def _tool_get_existing_rfqs(self, params):
        analysis = self.env['procurement.ai.analysis'].browse(params.get('analysis_id')).exists()
        if not analysis:
            return []
        self._check_company_access(analysis)
        return [
            {'id': po.id, 'name': po.name, 'partner': po.partner_id.display_name, 'state': po.state}
            for po in analysis.rfq_ids
        ]

    @api.model
    def _tool_get_quote_comparison_context(self, params):
        analysis = self.env['procurement.ai.analysis'].browse(params.get('analysis_id')).exists()
        if not analysis:
            raise UserError(_('Analysis record not found.'))
        self._check_company_access(analysis)
        return {
            'analysis': analysis.name,
            'quote_count': len(analysis.quote_ids),
            'latest_comparison': analysis.latest_comparison_id.name if analysis.latest_comparison_id else False,
        }

    @api.model
    def _tool_create_draft_rfq(self, params):
        analysis = self.env['procurement.ai.analysis'].browse(params.get('analysis_id')).exists()
        partner = self.env['res.partner'].browse(params.get('partner_id')).exists()
        if not analysis or not partner:
            raise UserError(_('Analysis and Vendor are required.'))
        self._check_company_access(analysis)
        po = analysis._create_draft_rfq_for_vendor(partner)
        return {'po_id': po.id, 'name': po.name, 'state': po.state}

    @api.model
    def _tool_add_lines_to_draft_rfq(self, params):
        analysis = self.env['procurement.ai.analysis'].browse(params.get('analysis_id')).exists()
        po = self.env['purchase.order'].browse(params.get('po_id')).exists()
        if not analysis or not po:
            raise UserError(_('Analysis and Draft RFQ are required.'))
        self._check_company_access(analysis)
        self._check_company_access(po)
        analysis._add_lines_to_draft_rfq(po)
        return {'po_id': po.id, 'name': po.name, 'state': po.state}

    @api.model
    def _tool_attach_quote_to_analysis(self, params):
        analysis = self.env['procurement.ai.analysis'].browse(params.get('analysis_id')).exists()
        partner = self.env['res.partner'].browse(params.get('partner_id')).exists()
        if not analysis or not partner:
            raise UserError(_('Analysis and Vendor are required.'))
        self._check_company_access(analysis)
        quote = self.env['procurement.ai.quote'].create({
            'analysis_id': analysis.id,
            'partner_id': partner.id,
            'quote_reference': params.get('quote_reference') or False,
            'currency_id': analysis.currency_id.id,
        })
        return {'quote_id': quote.id, 'name': quote.name}

    @api.model
    def _tool_create_comparison_snapshot(self, params):
        analysis = self.env['procurement.ai.analysis'].browse(params.get('analysis_id')).exists()
        if not analysis:
            raise UserError(_('Analysis record not found.'))
        self._check_company_access(analysis)
        comp = analysis._run_comparison_snapshot()
        return {'comparison_id': comp.id, 'name': comp.name}
