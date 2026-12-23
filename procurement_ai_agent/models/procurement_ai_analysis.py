# -*- coding: utf-8 -*-
import json
import logging
from datetime import timedelta

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError, ValidationError

from ..services.scoring_engine import (
    compute_weighted_scores,
    detect_outliers,
    estimate_payment_term_score,
)

_logger = logging.getLogger(__name__)


class ProcurementAiAnalysis(models.Model):
    _name = 'procurement.ai.analysis'
    _description = 'AI Procurement Analysis'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'create_date desc, id desc'
    _check_company_auto = True

    name = fields.Char(
        string='Reference', required=True, readonly=True, copy=False,
        default=lambda self: _('New'), index=True,
    )
    title = fields.Char(string='Analysis Title', tracking=True)
    company_id = fields.Many2one(
        'res.company', string='Company', required=True,
        default=lambda self: self.env.company, index=True,
    )
    currency_id = fields.Many2one(
        'res.currency', string='Analysis Currency', required=True,
        default=lambda self: self.env.company.currency_id,
    )
    requester_id = fields.Many2one(
        'res.users', string='Responsible Buyer', required=True,
        default=lambda self: self.env.user, tracking=True, index=True,
    )
    state = fields.Selection([
        ('draft', 'Draft'),
        ('in_review', 'Demand Reviewed'),
        ('rfq_prepared', 'RFQ Drafts Prepared'),
        ('quotes_received', 'Quotes Received'),
        ('compared', 'Compared'),
        ('decided', 'Vendor Selected'),
        ('done', 'Completed'),
        ('cancelled', 'Cancelled'),
    ], string='Status', default='draft', required=True, tracking=True, index=True)
    approval_state = fields.Selection([
        ('not_required', 'Standard Policy'),
        ('pending_review', 'Pending Manager Review'),
        ('approved', 'Sourcing Decision Approved'),
        ('overridden', 'Recommendation Overridden'),
        ('rejected', 'Rejected'),
    ], string='Decision Status', default='not_required', tracking=True)

    source_type = fields.Selection([
        ('manual', 'Manual Selection'),
        ('rfq', 'Existing RFQ / Purchase Order'),
        ('replenishment', 'Replenishment / Orderpoint'),
    ], string='Source Type', default='manual', required=True)
    source_po_id = fields.Many2one(
        'purchase.order', string='Source RFQ/PO', check_company=True,
        copy=False, ondelete='set null',
    )
    source_ref = fields.Char(string='Source Reference')
    warehouse_id = fields.Many2one('stock.warehouse', string='Destination Warehouse', check_company=True)
    required_date = fields.Date(
        string='Required Date', default=lambda self: fields.Date.context_today(self) + timedelta(days=14),
        tracking=True,
    )
    analytic_context = fields.Char(string='Analytic / Project Context')
    notes = fields.Text(string='Buyer Notes')

    criteria_set_id = fields.Many2one(
        'procurement.ai.criteria', string='Scoring Criteria', check_company=True,
        default=lambda self: self._default_criteria_id(),
    )
    currency_rate_policy = fields.Selection([
        ('today', 'Comparison Date (Today)'),
        ('analysis_date', 'Analysis Creation Date'),
        ('quote_date', 'Each Quotation Date'),
    ], string='Currency Rate Policy', default=lambda self: self._default_currency_rate_policy(), required=True)

    line_ids = fields.One2many('procurement.ai.analysis.line', 'analysis_id', string='Demand Lines', copy=True)
    suggested_vendor_ids = fields.Many2many(
        'res.partner', 'procurement_ai_analysis_vendor_rel', 'analysis_id', 'partner_id',
        string='Shortlisted Vendors',
        domain="[('active', '=', True)]",
    )
    rfq_ids = fields.One2many('purchase.order', 'procurement_analysis_id', string='Linked RFQs/POs')
    quote_ids = fields.One2many('procurement.ai.quote', 'analysis_id', string='Vendor Quotations')
    comparison_ids = fields.One2many('procurement.ai.comparison', 'analysis_id', string='Comparison Snapshots')
    exception_ids = fields.One2many('procurement.ai.exception', 'analysis_id', string='Exceptions')

    demand_summary = fields.Text(string='Demand Summary (Editable)', help='Review and edit before proceeding.')
    demand_evidence = fields.Text(string='Source Evidence & Missing Info', readonly=True)
    shortlist_notes = fields.Text(string='Vendor Shortlist Rationale', readonly=True)

    latest_comparison_id = fields.Many2one(
        'procurement.ai.comparison', string='Latest Comparison', compute='_compute_latest_comparison', store=True,
    )
    recommended_vendor_id = fields.Many2one(
        'res.partner', string='Recommended Vendor', compute='_compute_latest_comparison', store=True,
    )
    selected_vendor_id = fields.Many2one('res.partner', string='Final Selected Vendor', tracking=True)
    selected_quote_id = fields.Many2one('procurement.ai.quote', string='Selected Quotation', check_company=True)
    recommendation_summary = fields.Text(string='Recommendation Explanation')
    override_reason = fields.Text(string='Manager Override Reason', tracking=True)

    # Metrics & smart-button counts
    rfq_count = fields.Integer(compute='_compute_counts')
    quote_count = fields.Integer(compute='_compute_counts')
    comparison_count = fields.Integer(compute='_compute_counts')
    exception_count = fields.Integer(compute='_compute_counts')
    open_exception_count = fields.Integer(compute='_compute_counts')
    estimated_baseline_total = fields.Monetary(
        string='Baseline Total (Estimate)', currency_field='currency_id',
        compute='_compute_estimated_savings', store=True,
    )
    estimated_savings = fields.Monetary(
        string='Estimated Savings (Estimate)', currency_field='currency_id',
        compute='_compute_estimated_savings', store=True,
        help='Clearly labelled estimate comparing baseline (highest eligible quote or target total) against selected/recommended quote.',
    )
    decided_date = fields.Datetime(string='Decision Date', readonly=True)

    @api.model
    def _default_criteria_id(self):
        return self.env['procurement.ai.criteria'].search([
            ('active', '=', True),
            ('company_id', 'in', [self.env.company.id, False]),
        ], order='company_id asc, version desc, id desc', limit=1)

    @api.model
    def _default_currency_rate_policy(self):
        val = self.env['ir.config_parameter'].sudo().get_param(
            'procurement_ai_agent.currency_rate_policy', 'today'
        )
        return val if val in ('today', 'analysis_date', 'quote_date') else 'today'

    @api.model_create_multi
    def create(self, vals_list):
        seq = self.env['ir.sequence']
        for vals in vals_list:
            if not vals.get('name') or vals['name'] == _('New'):
                vals['name'] = seq.next_by_code('procurement.ai.analysis') or _('New')
        return super().create(vals_list)

    @api.depends('comparison_ids', 'comparison_ids.version', 'comparison_ids.recommended_vendor_id')
    def _compute_latest_comparison(self):
        for rec in self:
            latest = rec.comparison_ids.sorted(key=lambda c: (c.version, c.id), reverse=True)[:1]
            rec.latest_comparison_id = latest
            rec.recommended_vendor_id = latest.recommended_vendor_id if latest else False

    @api.depends('rfq_ids', 'quote_ids', 'comparison_ids', 'exception_ids', 'exception_ids.state')
    def _compute_counts(self):
        for rec in self:
            rec.rfq_count = len(rec.rfq_ids)
            rec.quote_count = len(rec.quote_ids)
            rec.comparison_count = len(rec.comparison_ids)
            rec.exception_count = len(rec.exception_ids)
            rec.open_exception_count = len(rec.exception_ids.filtered(lambda e: e.state == 'open'))

    @api.depends(
        'line_ids.product_qty', 'line_ids.target_price',
        'quote_ids.normalized_landed_total', 'quote_ids.state',
        'selected_quote_id', 'latest_comparison_id.recommended_quote_id',
    )
    def _compute_estimated_savings(self):
        for rec in self:
            chosen = rec.selected_quote_id or rec.latest_comparison_id.recommended_quote_id
            if not chosen or chosen.normalized_landed_total <= 0:
                rec.estimated_baseline_total = 0.0
                rec.estimated_savings = 0.0
                continue
            target_total = sum((l.target_price or 0.0) * (l.product_qty or 0.0) for l in rec.line_ids)
            eligible_totals = [
                q.normalized_landed_total for q in rec.quote_ids
                if q.state != 'excluded' and q.normalized_landed_total > 0
            ]
            baseline = max(eligible_totals) if len(eligible_totals) >= 2 else target_total
            rec.estimated_baseline_total = round(baseline, 2)
            rec.estimated_savings = round(max(baseline - chosen.normalized_landed_total, 0.0), 2) if baseline > 0 else 0.0

    def unlink(self):
        if not self.env.user.has_group('procurement_ai_agent.group_procurement_ai_manager') and not self.env.su:
            raise AccessError(_('Only Procurement Managers can delete procurement analyses.'))
        for rec in self:
            if rec.state in ('decided', 'done') and not self.env.su:
                raise UserError(_('Completed or decided analyses cannot be deleted; archive or cancel instead.'))
        return super().unlink()

    def _gather_demand_context(self):
        """Read permitted product, vendor, stock, and purchase history context."""
        self.ensure_one()
        missing = []
        lines_ctx = []
        for line in self.line_ids:
            product = line.product_id
            if not product:
                missing.append(f'Line "{line.description or line.id}": missing Odoo product link.')
                continue
            if not line.product_uom_id:
                missing.append(f'Product {product.display_name}: missing UoM.')
            if line.product_qty <= 0:
                missing.append(f'Product {product.display_name}: quantity must be > 0.')
            if not line.target_price:
                missing.append(f'Product {product.display_name}: no target/reference price set.')

            last_po_line = self.env['purchase.order.line'].search([
                ('product_id', '=', product.id),
                ('order_id.company_id', '=', self.company_id.id),
                ('order_id.state', '=', 'purchase'),
            ], order='create_date desc, id desc', limit=1)
            last_price = last_po_line.price_unit if last_po_line else 0.0
            if last_po_line and last_po_line.currency_id != self.currency_id:
                last_price = last_po_line.currency_id._convert(
                    last_price, self.currency_id, self.company_id, fields.Date.context_today(self)
                )
            lines_ctx.append({
                'product_code': product.default_code or '',
                'product_name': product.display_name,
                'qty': line.product_qty,
                'uom': line.product_uom_id.name if line.product_uom_id else '',
                'qty_on_hand': round(product.qty_available, 2),
                'qty_forecast': round(product.virtual_available, 2),
                'target_price': line.target_price,
                'last_purchase_price': round(last_price, 4),
            })
        if not self.required_date:
            missing.append('Required delivery date is not set.')
        if not self.warehouse_id:
            missing.append('Destination warehouse is not specified.')
        return lines_ctx, missing

    def action_generate_demand_summary(self):
        """Summarize demand with evidence and missing-info highlights (works offline)."""
        for rec in self:
            if not rec.line_ids:
                raise UserError(_('Please add at least one demand line before summarizing.'))
            lines_ctx, missing = rec._gather_demand_context()
            det_lines = [
                f"- {l['product_name']} ({l['product_code'] or 'no code'}): "
                f"{l['qty']} {l['uom']} | On hand: {l['qty_on_hand']} | "
                f"Target: {l['target_price'] or 'N/A'} | Last PO: {l['last_purchase_price'] or 'N/A'}"
                for l in lines_ctx
            ]
            deterministic_summary = (
                f"Demand Analysis {rec.name} ({rec.company_id.name})\n"
                f"Source: {dict(rec._fields['source_type'].selection).get(rec.source_type)} "
                f"{rec.source_ref or (rec.source_po_id.name if rec.source_po_id else '')}\n"
                f"Required Date: {rec.required_date or 'Not set'} | Warehouse: {rec.warehouse_id.name if rec.warehouse_id else 'Not set'}\n"
                f"Items ({len(lines_ctx)}):\n" + '\n'.join(det_lines)
            )
            evidence_text = '\n'.join(
                [f"Source records scanned: {len(lines_ctx)} line(s) for company {rec.company_id.name}."]
                + ([f"Missing/ambiguous info:\n" + '\n'.join(f'  * {m}' for m in missing)] if missing else ['No missing demand metadata detected.'])
            )

            provider = self.env['procurement.ai.provider']._get_active_provider(rec.company_id)
            summary_out = deterministic_summary
            if provider:
                res, used_ai = provider.generate_structured_explanation(
                    operation='demand_summary',
                    system_prompt=(
                        'You are a procurement demand analyst. Summarize the purchase requirement clearly, '
                        'note missing information or risks, and do NOT invent prices or quantities. '
                        'Reply strictly as JSON: {"summary": "..."}'
                    ),
                    context_payload={
                        'analysis': rec.name,
                        'required_date': str(rec.required_date or ''),
                        'currency': rec.currency_id.name,
                        'lines': lines_ctx,
                        'missing_fields': missing,
                    },
                    fallback_payload={'summary': deterministic_summary},
                    analysis=rec,
                )
                if used_ai and res.get('summary'):
                    summary_out = provider._sanitize_untrusted_text(res['summary'])

            rec.write({
                'demand_summary': summary_out,
                'demand_evidence': evidence_text,
                'state': 'in_review' if rec.state == 'draft' else rec.state,
            })
            rec.message_post(body=_('Demand summary generated and ready for buyer review.'))
        return True

    def action_suggest_vendors(self):
        """Suggest approved, active vendors from product.supplierinfo and purchase history."""
        for rec in self:
            if not rec.line_ids:
                raise UserError(_('Add demand lines before suggesting vendors.'))
            products = rec.line_ids.mapped('product_id')
            SupplierInfo = self.env['product.supplierinfo']
            sellers = SupplierInfo.search([
                '|', ('product_id', 'in', products.ids),
                '&', ('product_id', '=', False), ('product_tmpl_id', 'in', products.mapped('product_tmpl_id').ids),
                '|', ('company_id', '=', False), ('company_id', '=', rec.company_id.id),
            ])
            candidates = {}
            excluded_inactive = []
            for s in sellers:
                partner = s.partner_id
                if not partner.active:
                    excluded_inactive.append(partner.display_name)
                    continue
                entry = candidates.setdefault(partner.id, {
                    'partner': partner,
                    'covered_products': set(),
                    'avg_delay': [],
                })
                if s.product_id:
                    entry['covered_products'].add(s.product_id.id)
                else:
                    entry['covered_products'].update(
                        products.filtered(lambda p: p.product_tmpl_id == s.product_tmpl_id).ids
                    )
                entry['avg_delay'].append(s.delay)

            # Also include historical PO vendors for these products
            hist_lines = self.env['purchase.order.line'].search([
                ('product_id', 'in', products.ids),
                ('order_id.company_id', '=', rec.company_id.id),
                ('order_id.state', '=', 'purchase'),
            ], order='create_date desc', limit=50)
            for hl in hist_lines:
                partner = hl.order_id.partner_id
                if not partner.active:
                    if partner.display_name not in excluded_inactive:
                        excluded_inactive.append(partner.display_name)
                    continue
                entry = candidates.setdefault(partner.id, {
                    'partner': partner,
                    'covered_products': set(),
                    'avg_delay': [],
                })
                entry['covered_products'].add(hl.product_id.id)

            ranked = sorted(
                candidates.values(),
                key=lambda c: (-len(c['covered_products']), sum(c['avg_delay']) / len(c['avg_delay']) if c['avg_delay'] else 999),
            )
            suggested_ids = [c['partner'].id for c in ranked[:10]]
            note_lines = [
                f"- {c['partner'].display_name}: covers {len(c['covered_products'])}/{len(products)} requested product(s)"
                + (f", avg lead time {round(sum(c['avg_delay'])/len(c['avg_delay']), 1)}d" if c['avg_delay'] else '')
                for c in ranked[:10]
            ]
            if excluded_inactive:
                note_lines.append('Excluded inactive/archived vendors: ' + ', '.join(sorted(set(excluded_inactive))))
            if not note_lines:
                note_lines.append('No approved vendor-product relationships found. Please select vendors manually.')

            rec.write({
                'suggested_vendor_ids': [(6, 0, suggested_ids)],
                'shortlist_notes': '\n'.join(note_lines),
            })
            self.env['procurement.ai.run.log']._record_event(
                operation='vendor_shortlist',
                status='success',
                analysis=rec,
                input_refs=f'{rec.name} ({len(products)} products)',
                output_summary=f'Suggested {len(suggested_ids)} active vendor(s); excluded {len(set(excluded_inactive))} inactive.',
            )
        return True

    def _create_draft_rfq_for_vendor(self, partner):
        """Create ONE draft RFQ (never sent or confirmed!) using standard Odoo vendor pricelists."""
        self.ensure_one()
        if not self.env.user.has_group('purchase.group_purchase_user'):
            raise AccessError(_('Purchase User rights are required to create draft RFQs.'))
        if not partner.active:
            raise UserError(_('Cannot create an RFQ for inactive/blocked vendor %s.', partner.display_name))

        # Duplicate check: return existing draft RFQ for this vendor + analysis if present
        existing = self.env['purchase.order'].search([
            ('procurement_analysis_id', '=', self.id),
            ('partner_id', '=', partner.id),
            ('state', '=', 'draft'),
            ('company_id', '=', self.company_id.id),
        ], limit=1)
        if existing:
            return existing

        po_vals = {
            'partner_id': partner.id,
            'company_id': self.company_id.id,
            'currency_id': (
                partner.with_company(self.company_id).property_purchase_currency_id.id
                or self.currency_id.id
            ),
            'origin': self.name,
            'procurement_analysis_id': self.id,
            'date_planned': fields.Datetime.to_datetime(self.required_date) if self.required_date else fields.Datetime.now(),
            'payment_term_id': partner.with_company(self.company_id).property_supplier_payment_term_id.id or False,
        }
        if self.warehouse_id and self.warehouse_id.in_type_id:
            po_vals['picking_type_id'] = self.warehouse_id.in_type_id.id

        po = self.env['purchase.order'].create(po_vals)
        self._add_lines_to_draft_rfq(po)
        if self.state in ('draft', 'in_review'):
            self.state = 'rfq_prepared'
        self.message_post(body=_('Prepared Draft RFQ %s for %s (not sent or confirmed).', po.name, partner.display_name))
        self.env['procurement.ai.run.log']._record_event(
            operation='draft_rfq',
            status='success',
            analysis=self,
            input_refs=f'{self.name} -> {partner.display_name}',
            output_summary=f'Created draft RFQ {po.name} (state=draft).',
            approval_status='approved',
        )
        return po

    def _add_lines_to_draft_rfq(self, po):
        """Append demand lines to an existing draft RFQ (refuses confirmed/locked POs)."""
        self.ensure_one()
        if po.state not in ('draft',):
            raise UserError(_('Lines can only be added to draft RFQs. %s is in state "%s".', po.name, po.state))
        if po.company_id != self.company_id:
            raise AccessError(_('Draft RFQ company does not match analysis company.'))

        POL = self.env['purchase.order.line']
        existing_product_ids = set(po.order_line.mapped('product_id').ids)
        for line in self.line_ids:
            if not line.product_id or line.product_id.id in existing_product_ids:
                continue
            uom = line.product_uom_id or line.product_id.uom_id
            vals = POL._prepare_purchase_order_line(
                product_id=line.product_id,
                product_qty=line.product_qty,
                product_uom=uom,
                company_id=self.company_id,
                partner_id=po.partner_id,
                po=po,
            )
            vals['procurement_analysis_line_id'] = line.id
            if line.description:
                vals['name'] = line.description
            if line.required_date:
                vals['date_planned'] = fields.Datetime.to_datetime(line.required_date)
            POL.create(vals)
        if not po.procurement_analysis_id:
            po.procurement_analysis_id = self.id

    def action_open_rfq_wizard(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Prepare Draft RFQ(s)'),
            'res_model': 'procurement.ai.rfq.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_analysis_id': self.id,
                'default_vendor_ids': [(6, 0, self.suggested_vendor_ids.ids)],
            },
        }

    def action_open_quote_import_wizard(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Import Vendor Quotation'),
            'res_model': 'procurement.ai.quote.import.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_analysis_id': self.id},
        }

    def action_open_override_wizard(self):
        self.ensure_one()
        if not self.env.user.has_group('procurement_ai_agent.group_procurement_ai_manager'):
            raise AccessError(_('Only Procurement Managers may override recommendations.'))
        if not self.latest_comparison_id:
            raise UserError(_('Run a quote comparison before overriding a recommendation.'))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Override Recommendation'),
            'res_model': 'procurement.ai.override.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_analysis_id': self.id,
                'default_comparison_id': self.latest_comparison_id.id,
            },
        }

    def _get_conversion_rate_date(self, quote=None):
        self.ensure_one()
        if self.currency_rate_policy == 'analysis_date' and self.create_date:
            return self.create_date.date()
        if self.currency_rate_policy == 'quote_date' and quote and quote.quote_date:
            return quote.quote_date
        return fields.Date.context_today(self)

    def _raise_exception(self, category, severity, evidence, quote=None):
        """Create an actionable exception idempotently (avoid duplicates of identical open issues)."""
        self.ensure_one()
        Exc = self.env['procurement.ai.exception']
        existing = Exc.search([
            ('analysis_id', '=', self.id),
            ('quote_id', '=', quote.id if quote else False),
            ('category', '=', category),
            ('state', '=', 'open'),
        ], limit=1)
        if existing:
            existing.evidence = evidence
            return existing
        exc = Exc.create({
            'analysis_id': self.id,
            'quote_id': quote.id if quote else False,
            'company_id': self.company_id.id,
            'severity': severity,
            'category': category,
            'evidence': evidence,
            'assigned_to': self.requester_id.id,
        })
        self.env['procurement.ai.run.log']._record_event(
            operation='exception_raised',
            status='success',
            analysis=self,
            input_refs=f'{self.name} / {quote.name if quote else "analysis"}',
            output_summary=f'[{severity.upper()}] {category}: {evidence[:300]}',
        )
        return exc

    def _run_comparison_snapshot(self):
        """Execute deterministic normalization, exception detection, weighted scoring, and immutable snapshot."""
        self.ensure_one()
        quotes = self.quote_ids.filtered(lambda q: q.state != 'excluded')
        if not quotes:
            raise UserError(_('At least one non-excluded vendor quotation is required to run a comparison.'))

        criteria = self.criteria_set_id or self._default_criteria_id()
        if not criteria:
            raise UserError(_('No active Scoring Criteria configured for this company.'))

        today = fields.Date.context_today(self)
        demand_qty_by_product = {}
        target_price_by_product = {}
        for l in self.line_ids:
            if not l.product_id:
                continue
            qty_base = l.product_uom_id._compute_quantity(l.product_qty, l.product_id.uom_id) if (
                l.product_uom_id and l.product_uom_id._has_common_reference(l.product_id.uom_id)
            ) else l.product_qty
            demand_qty_by_product[l.product_id.id] = demand_qty_by_product.get(l.product_id.id, 0.0) + qty_base
            if l.target_price:
                target_price_by_product[l.product_id.id] = l.target_price

        metrics_list = []
        snapshot_rows = []
        assumptions = []
        exclusions = []

        for q in quotes:
            rate_date = self._get_conversion_rate_date(q)
            q._normalize_amounts(target_currency=self.currency_id, rate_date=rate_date)

            # Warnings & exception checks
            warnings = []
            missing_terms = []
            if q.currency_id != self.currency_id:
                assumptions.append(
                    f'{q.name} ({q.partner_id.display_name}): converted {q.currency_id.name} -> {self.currency_id.name} '
                    f'at rate {q.currency_rate_used:.6f} (date {rate_date}).'
                )
            if q.is_expired:
                self._raise_exception(
                    'expired_quote', 'high',
                    f'Quotation {q.name} from {q.partner_id.display_name} expired on {q.validity_date}.',
                    quote=q,
                )
                warnings.append('Expired quotation')
            if not q.payment_term_id and not q.payment_terms_text:
                missing_terms.append('payment terms')
            if not q.incoterm_id and not q.delivery_terms_text:
                missing_terms.append('delivery/incoterms')
            if q.normalized_tax_total == 0 and any(not l.tax_ids for l in q.line_ids):
                missing_terms.append('tax treatment')
            if missing_terms:
                self._raise_exception(
                    'missing_terms', 'medium',
                    f'Quotation {q.name} is missing: {", ".join(missing_terms)}.',
                    quote=q,
                )
                warnings.append('Missing: ' + ', '.join(missing_terms))

            unmatched_lines = q.line_ids.filtered(lambda l: l.match_state in ('unmatched', 'suggested') or not l.product_id)
            if unmatched_lines:
                self._raise_exception(
                    'incomplete_mapping', 'medium',
                    f'Quotation {q.name} has {len(unmatched_lines)} unconfirmed/unmatched line(s).',
                    quote=q,
                )
                warnings.append(f'{len(unmatched_lines)} unconfirmed line match(es)')

            # Quantity mismatch & price variance checks against demand / target / last PO
            quoted_qty_by_product = {}
            for ql in q.line_ids:
                if ql.product_id:
                    qty_base = ql.product_uom_id._compute_quantity(ql.product_qty, ql.product_id.uom_id) if (
                        ql.product_uom_id and ql.product_uom_id._has_common_reference(ql.product_id.uom_id)
                    ) else ql.product_qty
                    quoted_qty_by_product[ql.product_id.id] = quoted_qty_by_product.get(ql.product_id.id, 0.0) + qty_base

                    ref_price = target_price_by_product.get(ql.product_id.id, 0.0)
                    if not ref_price:
                        last_pol = self.env['purchase.order.line'].search([
                            ('product_id', '=', ql.product_id.id),
                            ('order_id.company_id', '=', self.company_id.id),
                            ('order_id.state', '=', 'purchase'),
                        ], order='create_date desc, id desc', limit=1)
                        if last_pol:
                            ref_price = last_pol.currency_id._convert(
                                last_pol.price_unit, self.currency_id, self.company_id, rate_date
                            )
                    if ref_price > 0 and ql.normalized_unit_price > 0:
                        var_pct = (ql.normalized_unit_price - ref_price) / ref_price * 100.0
                        if abs(var_pct) >= criteria.price_variance_threshold_pct:
                            self._raise_exception(
                                'price_variance', 'high' if var_pct > criteria.price_variance_threshold_pct else 'low',
                                f'Quote {q.name} line {ql.product_id.display_name}: unit price {ql.normalized_unit_price:.2f} '
                                f'{self.currency_id.name} vs reference {ref_price:.2f} ({var_pct:+.1f}%).',
                                quote=q,
                            )
                            warnings.append(f'Price variance {var_pct:+.1f}% on {ql.product_id.display_name}')

            qty_mismatches = []
            for pid, req_qty in demand_qty_by_product.items():
                got_qty = quoted_qty_by_product.get(pid, 0.0)
                if abs(got_qty - req_qty) > 0.001:
                    prod = self.env['product.product'].browse(pid)
                    qty_mismatches.append(f'{prod.display_name}: req {req_qty} vs quoted {got_qty}')
            if qty_mismatches:
                self._raise_exception(
                    'qty_mismatch', 'medium',
                    f'Quote {q.name} quantity mismatch: ' + '; '.join(qty_mismatches),
                    quote=q,
                )
                warnings.append('Quantity mismatch vs demand')

            if criteria.lead_time_outlier_days > 0 and q.lead_time_days > criteria.lead_time_outlier_days:
                self._raise_exception(
                    'lead_time_outlier', 'medium',
                    f'Quote {q.name} lead time ({q.lead_time_days}d) exceeds threshold ({criteria.lead_time_outlier_days}d).',
                    quote=q,
                )
                warnings.append(f'Long lead time ({q.lead_time_days}d)')

            # Payment term score
            pt_label = q.payment_term_id.name if q.payment_term_id else (q.payment_terms_text or '')
            pay_score, pay_note = estimate_payment_term_score(pt_label)
            if not pt_label:
                assumptions.append(f'{q.name}: {pay_note}')

            # Vendor history score (authorized company POs only)
            hist_orders = self.env['purchase.order'].search([
                ('partner_id', '=', q.partner_id.id),
                ('company_id', '=', self.company_id.id),
                ('state', '=', 'purchase'),
            ], limit=20)
            hist_score = min(50.0 + len(hist_orders) * 5.0, 100.0) if hist_orders else 50.0

            # Compliance/completeness score
            comp_score = 100.0
            comp_score -= 15.0 * len(missing_terms)
            comp_score -= 20.0 if unmatched_lines else 0.0
            comp_score -= 15.0 if qty_mismatches else 0.0
            comp_score = max(comp_score, 10.0)

            metrics_list.append({
                'quote_id': q.id,
                'quote_name': q.name,
                'vendor_id': q.partner_id.id,
                'vendor_name': q.partner_id.display_name,
                'currency': q.currency_id.name,
                'analysis_currency': self.currency_id.name,
                'rate_date': str(rate_date),
                'currency_rate_used': q.currency_rate_used,
                'subtotal': q.normalized_subtotal,
                'tax_total': q.normalized_tax_total,
                'delivery_charge': q.normalized_delivery_charge,
                'landed_total': q.normalized_landed_total,
                'lead_time_days': q.lead_time_days,
                'payment_terms': pt_label or 'Unknown',
                'incoterms': q.incoterm_id.name if q.incoterm_id else (q.delivery_terms_text or 'Unknown'),
                'validity_date': str(q.validity_date or 'Not stated'),
                'payment_term_score': pay_score,
                'vendor_history_score': hist_score,
                'compliance_score': comp_score,
                'is_expired': q.is_expired,
                'is_blocked': not q.partner_id.active,
                'has_unmatched_lines': bool(unmatched_lines),
                'missing_terms': missing_terms,
                'warnings': warnings,
            })

            snapshot_rows.append({
                'quote_id': q.id,
                'quote_name': q.name,
                'vendor': q.partner_id.display_name,
                'original_currency': q.currency_id.name,
                'rate_date': str(rate_date),
                'rate_used': q.currency_rate_used,
                'normalized_subtotal': q.normalized_subtotal,
                'normalized_tax': q.normalized_tax_total,
                'normalized_delivery': q.normalized_delivery_charge,
                'normalized_landed_total': q.normalized_landed_total,
                'lead_time_days': q.lead_time_days,
                'lines': [
                    {
                        'description': l.original_description or (l.product_id.display_name if l.product_id else ''),
                        'product': l.product_id.display_name if l.product_id else 'UNMATCHED',
                        'qty': l.product_qty,
                        'uom': l.product_uom_id.name if l.product_uom_id else l.original_uom,
                        'normalized_unit_price': l.normalized_unit_price,
                        'discount': l.discount,
                        'normalized_line_total': l.normalized_line_total,
                        'match_state': l.match_state,
                        'confidence': l.confidence,
                    }
                    for l in q.line_ids
                ],
            })

        # Statistical outlier detection across quotes
        totals = [m['landed_total'] for m in metrics_list if m['landed_total'] > 0]
        if len(totals) >= 3:
            outlier_idxs = detect_outliers(totals, threshold_pct=criteria.outlier_deviation_pct or 25.0)
            for idx in outlier_idxs:
                m = metrics_list[idx]
                q_rec = self.env['procurement.ai.quote'].browse(m['quote_id'])
                self._raise_exception(
                    'suspicious_outlier', 'medium',
                    f'Quote {m["quote_name"]} landed total ({m["landed_total"]:.2f} {self.currency_id.name}) '
                    f'deviates significantly from peer median.',
                    quote=q_rec,
                )
                m['warnings'].append('Statistical price outlier')

        # Track excluded quotes explicitly
        for ex_q in self.quote_ids.filtered(lambda q: q.state == 'excluded'):
            exclusions.append(f'{ex_q.name} ({ex_q.partner_id.display_name}): excluded by user prior to comparison.')

        scored, recommended = compute_weighted_scores(
            metrics_list,
            criteria._as_weights_dict(),
            criteria._as_constraints_dict(),
        )
        for s in scored:
            if s['disqualified']:
                exclusions.append(
                    f"{s['quote_name']} ({s['vendor_name']}): disqualified — {'; '.join(s['disqualification_reasons'])}"
                )

        # Deterministic recommendation narrative
        if recommended:
            det_rec = (
                f"Recommended Vendor: {recommended['vendor_name']} ({recommended['quote_name']}) — "
                f"Weighted Score {recommended['total_score']}/100 | "
                f"Normalized Landed Total: {recommended['landed_total']:.2f} {self.currency_id.name} | "
                f"Lead Time: {recommended['lead_time_days'] or 'Unknown'} day(s). "
                f"Scores: Price {recommended['scores']['price']}, Lead Time {recommended['scores']['lead_time']}, "
                f"Payment Terms {recommended['scores']['payment_terms']}, History {recommended['scores']['vendor_history']}, "
                f"Compliance {recommended['scores']['compliance']}. "
                "NOTE: AI recommendation is decision-support only and NOT a purchase approval."
            )
        else:
            det_rec = (
                "No eligible vendor quotation passed all hard constraints. "
                "Review exclusions, exceptions, or scoring criteria before selecting a vendor."
            )

        # Optional AI qualitative explanation (never replaces deterministic numbers!)
        ai_explanation = det_rec
        provider = self.env['procurement.ai.provider']._get_active_provider(self.company_id)
        if provider:
            res, used_ai = provider.generate_structured_explanation(
                operation='ai_explanation',
                system_prompt=(
                    'You are a procurement decision-support analyst. Explain trade-offs between the scored '
                    'vendor quotations using ONLY the provided deterministic numbers. Do NOT invent missing '
                    'data, recalculate totals, or approve purchases. Reply strictly as JSON: {"summary": "..."}'
                ),
                context_payload={
                    'analysis': self.name,
                    'currency': self.currency_id.name,
                    'criteria': criteria.name,
                    'scored_quotes': scored,
                    'assumptions': assumptions,
                    'exclusions': exclusions,
                },
                fallback_payload={'summary': det_rec},
                analysis=self,
            )
            if used_ai and res.get('summary'):
                ai_explanation = det_rec + '\n\nQualitative Analysis:\n' + provider._sanitize_untrusted_text(res['summary'])

        next_version = max(self.comparison_ids.mapped('version') or [0]) + 1
        comp = self.env['procurement.ai.comparison'].sudo().create({
            'analysis_id': self.id,
            'company_id': self.company_id.id,
            'currency_id': self.currency_id.id,
            'criteria_set_id': criteria.id,
            'criteria_version': criteria.version,
            'version': next_version,
            'currency_rate_policy': self.currency_rate_policy,
            'currency_rate_date': today,
            'quote_ids': [(6, 0, quotes.ids)],
            'recommended_quote_id': recommended['quote_id'] if recommended else False,
            'recommended_vendor_id': recommended['vendor_id'] if recommended else False,
            'recommended_score': recommended['total_score'] if recommended else 0.0,
            'normalized_snapshot': json.dumps(snapshot_rows, indent=2),
            'score_breakdown': json.dumps(scored, indent=2),
            'recommendation': ai_explanation,
            'assumptions': '\n'.join(assumptions) if assumptions else 'All quotes matched analysis currency; no extra assumptions.',
            'exclusions': '\n'.join(exclusions) if exclusions else 'No quotations excluded or disqualified.',
            'created_by': self.env.user.id,
        })
        self.write({
            'recommendation_summary': ai_explanation,
            'state': 'compared' if self.state not in ('decided', 'done') else self.state,
        })
        self.env['procurement.ai.run.log']._record_event(
            operation='quote_comparison',
            status='success',
            analysis=self,
            input_refs=f'{self.name} v{next_version} ({len(quotes)} quotes)',
            output_summary=f'Comparison v{next_version} created. Recommended: {recommended["vendor_name"] if recommended else "None"}.',
        )
        self.message_post(body=_('Comparison snapshot %s created.', comp.name))
        return comp

    def action_run_comparison(self):
        self.ensure_one()
        comp = self._run_comparison_snapshot()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'procurement.ai.comparison',
            'res_id': comp.id,
            'view_mode': 'form',
        }

    def action_select_recommended_vendor(self):
        """Explicit human selection of the recommended vendor (does NOT confirm a PO!)."""
        self.ensure_one()
        if not self.latest_comparison_id or not self.latest_comparison_id.recommended_vendor_id:
            raise UserError(_('No eligible recommended vendor available. Run comparison or select manually.'))
        self.write({
            'selected_vendor_id': self.latest_comparison_id.recommended_vendor_id.id,
            'selected_quote_id': self.latest_comparison_id.recommended_quote_id.id,
            'state': 'decided',
            'approval_state': 'approved' if self.env.user.has_group('procurement_ai_agent.group_procurement_ai_manager') else 'pending_review',
            'decided_date': fields.Datetime.now(),
        })
        if self.selected_quote_id:
            self.selected_quote_id.state = 'selected'
        self.message_post(body=_(
            'Vendor %s selected based on comparison %s. Standard Odoo PO approval still applies.',
            self.selected_vendor_id.display_name, self.latest_comparison_id.name,
        ))
        return True

    def action_approve_decision(self):
        self.ensure_one()
        if not self.env.user.has_group('procurement_ai_agent.group_procurement_ai_manager'):
            raise AccessError(_('Only Procurement Managers may approve sourcing decisions.'))
        if not self.selected_vendor_id:
            raise UserError(_('Select a vendor before approving the sourcing decision.'))
        self.write({
            'approval_state': 'approved',
            'state': 'decided',
            'decided_date': self.decided_date or fields.Datetime.now(),
        })
        self.message_post(body=_('Sourcing decision approved by %s.', self.env.user.display_name))
        return True

    def action_mark_done(self):
        for rec in self:
            if not rec.selected_vendor_id:
                raise UserError(_('Select a vendor before completing the analysis.'))
            rec.state = 'done'
        return True

    def action_cancel(self):
        for rec in self:
            rec.state = 'cancelled'
        return True

    def action_reset_draft(self):
        for rec in self:
            if rec.state == 'done':
                raise UserError(_('Completed analyses cannot be reset to draft.'))
            rec.state = 'draft'
        return True

    def action_view_rfqs(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Linked RFQs / POs'),
            'res_model': 'purchase.order',
            'view_mode': 'list,form',
            'domain': [('procurement_analysis_id', '=', self.id)],
            'context': {'default_procurement_analysis_id': self.id},
        }

    def action_view_quotes(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Vendor Quotations'),
            'res_model': 'procurement.ai.quote',
            'view_mode': 'list,kanban,form',
            'domain': [('analysis_id', '=', self.id)],
            'context': {'default_analysis_id': self.id},
        }

    def action_view_comparisons(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Comparison Snapshots'),
            'res_model': 'procurement.ai.comparison',
            'view_mode': 'list,form',
            'domain': [('analysis_id', '=', self.id)],
        }

    def action_view_exceptions(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Exceptions'),
            'res_model': 'procurement.ai.exception',
            'view_mode': 'list,form',
            'domain': [('analysis_id', '=', self.id)],
            'context': {'default_analysis_id': self.id},
        }


class ProcurementAiAnalysisLine(models.Model):
    _name = 'procurement.ai.analysis.line'
    _description = 'AI Procurement Analysis Demand Line'
    _order = 'sequence, id'
    _check_company_auto = True

    analysis_id = fields.Many2one(
        'procurement.ai.analysis', string='Analysis', required=True, ondelete='cascade', index=True,
    )
    company_id = fields.Many2one(
        'res.company', related='analysis_id.company_id', store=True, index=True,
    )
    currency_id = fields.Many2one('res.currency', related='analysis_id.currency_id', store=True)
    sequence = fields.Integer(default=10)
    product_id = fields.Many2one(
        'product.product', string='Product', domain="[('purchase_ok', '=', True)]",
    )
    internal_ref = fields.Char(related='product_id.default_code', string='Internal Ref', readonly=True)
    description = fields.Text(string='Description')
    product_qty = fields.Float(string='Quantity', digits='Product Unit', default=1.0, required=True)
    product_uom_id = fields.Many2one('uom.uom', string='Unit')
    required_date = fields.Date(string='Required Date')
    target_price = fields.Monetary(string='Target Unit Price', currency_field='currency_id')
    source_line_ref = fields.Char(string='Source Line Ref')
    notes = fields.Char(string='Notes')

    @api.onchange('product_id')
    def _onchange_product_id(self):
        if self.product_id:
            if not self.description:
                self.description = self.product_id.display_name
            if not self.product_uom_id:
                self.product_uom_id = self.product_id.uom_id
            if not self.target_price:
                self.target_price = self.product_id.standard_price

    @api.constrains('product_qty')
    def _check_positive_qty(self):
        for rec in self:
            if rec.product_qty <= 0:
                raise ValidationError(_('Demand line quantity must be greater than zero.'))
