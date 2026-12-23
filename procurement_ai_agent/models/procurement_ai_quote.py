# -*- coding: utf-8 -*-
import logging
import re

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError, ValidationError

_logger = logging.getLogger(__name__)


class ProcurementAiQuote(models.Model):
    _name = 'procurement.ai.quote'
    _description = 'Normalized Vendor Quotation'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'create_date desc, id desc'
    _check_company_auto = True

    name = fields.Char(
        string='Reference', required=True, readonly=True, copy=False,
        default=lambda self: _('New'), index=True,
    )
    analysis_id = fields.Many2one(
        'procurement.ai.analysis', string='Analysis', required=True,
        ondelete='cascade', index=True, check_company=True,
    )
    company_id = fields.Many2one(
        'res.company', related='analysis_id.company_id', store=True, index=True,
    )
    analysis_currency_id = fields.Many2one(
        'res.currency', related='analysis_id.currency_id', store=True, string='Analysis Currency',
    )
    partner_id = fields.Many2one('res.partner', string='Vendor', required=True, tracking=True)
    purchase_order_id = fields.Many2one(
        'purchase.order', string='Linked RFQ/PO', check_company=True, ondelete='set null',
    )
    source_attachment_id = fields.Many2one(
        'ir.attachment', string='Original Quote Document', ondelete='set null',
    )
    file_hash = fields.Char(string='Document SHA-256', readonly=True, index=True)
    parser_used = fields.Char(string='Parser / Source', readonly=True)
    extracted_excerpt = fields.Text(string='Extracted Text Excerpt (Untrusted)', readonly=True)
    extraction_warnings = fields.Text(string='Extraction Warnings', readonly=True)

    quote_reference = fields.Char(string='Vendor Quote Ref', tracking=True, index=True)
    quote_date = fields.Date(string='Quote Date', default=fields.Date.context_today)
    validity_date = fields.Date(string='Valid Until')
    is_expired = fields.Boolean(string='Expired', compute='_compute_is_expired', store=False)
    currency_id = fields.Many2one(
        'res.currency', string='Quote Currency', required=True,
        default=lambda self: self.env.company.currency_id,
    )
    payment_term_id = fields.Many2one('account.payment.term', string='Payment Terms', check_company=True)
    payment_terms_text = fields.Char(string='Payment Terms (Extracted)')
    incoterm_id = fields.Many2one('account.incoterms', string='Incoterm')
    delivery_terms_text = fields.Char(string='Delivery Terms (Extracted)')
    delivery_charge = fields.Monetary(string='Delivery / Freight Charge', currency_field='currency_id', default=0.0)
    lead_time_days = fields.Integer(string='Lead Time (Days)', default=0)
    quality_compliance_notes = fields.Text(string='Quality / Compliance Notes')
    notes = fields.Text(string='Notes')

    state = fields.Selection([
        ('draft', 'Draft (Manual)'),
        ('extracted', 'Extracted (Unverified)'),
        ('needs_review', 'Needs Human Review'),
        ('verified', 'Verified'),
        ('selected', 'Selected'),
        ('excluded', 'Excluded'),
    ], string='Status', default='draft', required=True, tracking=True, index=True)

    reviewer_id = fields.Many2one('res.users', string='Verified By', readonly=True)
    reviewed_date = fields.Datetime(string='Verified Date', readonly=True)

    line_ids = fields.One2many('procurement.ai.quote.line', 'quote_id', string='Quotation Lines', copy=True)

    # Original quote currency totals
    amount_untaxed = fields.Monetary(
        string='Subtotal (Quote Curr.)', currency_field='currency_id', compute='_compute_totals', store=True,
    )
    amount_tax = fields.Monetary(
        string='Taxes (Quote Curr.)', currency_field='currency_id', compute='_compute_totals', store=True,
    )
    total = fields.Monetary(
        string='Landed Total (Quote Curr.)', currency_field='currency_id', compute='_compute_totals', store=True,
    )

    # Normalized totals in analysis currency (updated deterministically during comparison)
    currency_rate_used = fields.Float(string='FX Rate Used', digits=(12, 6), default=1.0, readonly=True)
    currency_rate_date = fields.Date(string='FX Rate Date', readonly=True)
    normalized_subtotal = fields.Monetary(
        string='Normalized Subtotal', currency_field='analysis_currency_id', readonly=True,
    )
    normalized_tax_total = fields.Monetary(
        string='Normalized Taxes', currency_field='analysis_currency_id', readonly=True,
    )
    normalized_delivery_charge = fields.Monetary(
        string='Normalized Delivery', currency_field='analysis_currency_id', readonly=True,
    )
    normalized_landed_total = fields.Monetary(
        string='Normalized Landed Total', currency_field='analysis_currency_id', readonly=True,
    )

    unmatched_line_count = fields.Integer(compute='_compute_line_stats')
    avg_confidence = fields.Float(string='Avg Confidence', compute='_compute_line_stats', digits=(3, 2))
    correction_count = fields.Integer(string='Human Corrections', default=0, readonly=True)

    _unique_analysis_file_hash = models.UniqueIndex(
        '(analysis_id, file_hash) WHERE file_hash IS NOT NULL',
        'Duplicate document detected: this exact file has already been imported into this analysis.',
    )

    @api.model_create_multi
    def create(self, vals_list):
        seq = self.env['ir.sequence']
        for vals in vals_list:
            if not vals.get('name') or vals['name'] == _('New'):
                vals['name'] = seq.next_by_code('procurement.ai.quote') or _('New')
            # Prevent duplicate vendor quote reference inside the same analysis
            if vals.get('analysis_id') and vals.get('partner_id') and vals.get('quote_reference'):
                dup = self.search([
                    ('analysis_id', '=', vals['analysis_id']),
                    ('partner_id', '=', vals['partner_id']),
                    ('quote_reference', '=ilike', vals['quote_reference'].strip()),
                ], limit=1)
                if dup:
                    raise ValidationError(_(
                        'Duplicate quotation detected: vendor quote reference "%s" already exists (%s).',
                        vals['quote_reference'], dup.name,
                    ))
        quotes = super().create(vals_list)
        for q in quotes:
            if q.analysis_id.state in ('draft', 'in_review', 'rfq_prepared'):
                q.analysis_id.state = 'quotes_received'
        return quotes

    @api.depends('validity_date')
    def _compute_is_expired(self):
        today = fields.Date.context_today(self)
        for rec in self:
            rec.is_expired = bool(rec.validity_date and rec.validity_date < today)

    @api.depends('line_ids.line_subtotal', 'line_ids.line_tax', 'delivery_charge')
    def _compute_totals(self):
        for rec in self:
            untaxed = sum(rec.line_ids.mapped('line_subtotal'))
            tax = sum(rec.line_ids.mapped('line_tax'))
            rec.amount_untaxed = round(untaxed, 2)
            rec.amount_tax = round(tax, 2)
            rec.total = round(untaxed + tax + (rec.delivery_charge or 0.0), 2)

    @api.depends('line_ids.match_state', 'line_ids.confidence')
    def _compute_line_stats(self):
        for rec in self:
            unmatched = rec.line_ids.filtered(lambda l: l.match_state != 'confirmed')
            rec.unmatched_line_count = len(unmatched)
            confs = rec.line_ids.mapped('confidence')
            rec.avg_confidence = round(sum(confs) / len(confs), 2) if confs else 0.0

    def _normalize_amounts(self, target_currency=None, rate_date=None):
        """Deterministically convert quote amounts using Odoo currency rates and UoMs."""
        for rec in self:
            target = target_currency or rec.analysis_id.currency_id or rec.company_id.currency_id
            r_date = rate_date or fields.Date.context_today(rec)
            if rec.currency_id == target:
                rate = 1.0
            else:
                rate = rec.currency_id._convert(1.0, target, rec.company_id, r_date, round=False)

            subtotal_norm = 0.0
            tax_norm = 0.0
            for line in rec.line_ids:
                u_price_norm = line.price_unit * (1.0 - (line.discount or 0.0) / 100.0) * rate
                l_sub_norm = line.line_subtotal * rate
                l_tax_norm = line.line_tax * rate
                line.write({
                    'normalized_unit_price': round(u_price_norm, 4),
                    'normalized_line_total': round(l_sub_norm + l_tax_norm, 2),
                })
                subtotal_norm += l_sub_norm
                tax_norm += l_tax_norm

            delivery_norm = (rec.delivery_charge or 0.0) * rate
            rec.write({
                'currency_rate_used': round(rate, 6),
                'currency_rate_date': r_date,
                'normalized_subtotal': round(subtotal_norm, 2),
                'normalized_tax_total': round(tax_norm, 2),
                'normalized_delivery_charge': round(delivery_norm, 2),
                'normalized_landed_total': round(subtotal_norm + tax_norm + delivery_norm, 2),
            })

    def action_auto_match_products(self):
        """Suggest Odoo product matches with evidence and confidence.

        NEVER silently merges two different products based only on similar names:
        all suggestions stay in 'suggested' state until a human confirms them.
        """
        for rec in self:
            demand_products = rec.analysis_id.line_ids.mapped('product_id')
            for line in rec.line_ids:
                if line.match_state == 'confirmed' and line.product_id:
                    continue
                best_product = False
                best_conf = 0.0
                evidence_parts = []
                vref = (line.vendor_product_ref or '').strip().lower()
                desc = (line.original_description or '').strip().lower()

                # 1. Exact vendor product_code match in product.supplierinfo
                if vref:
                    si = self.env['product.supplierinfo'].search([
                        ('partner_id', '=', rec.partner_id.id),
                        ('product_code', '=ilike', line.vendor_product_ref.strip()),
                        '|', ('company_id', '=', False), ('company_id', '=', rec.company_id.id),
                    ], limit=1)
                    if si:
                        best_product = si.product_id or si.product_tmpl_id.product_variant_id
                        best_conf = 0.96
                        evidence_parts.append(f'Exact supplier code match "{si.product_code}"')

                # 2. Exact internal reference (default_code) match
                if not best_product and vref:
                    prod = self.env['product.product'].search([
                        ('default_code', '=ilike', line.vendor_product_ref.strip()),
                        ('purchase_ok', '=', True),
                    ], limit=1)
                    if prod:
                        best_product = prod
                        best_conf = 0.92
                        evidence_parts.append(f'Exact internal ref match "{prod.default_code}"')

                # 3. Token overlap against demand products (conservative — never auto-confirmed!)
                if not best_product and desc and demand_products:
                    desc_tokens = set(re.findall(r'[a-z0-9]+', desc))
                    best_overlap = 0.0
                    for dp in demand_products:
                        dp_tokens = set(re.findall(r'[a-z0-9]+', (dp.display_name + ' ' + (dp.default_code or '')).lower()))
                        if not dp_tokens:
                            continue
                        overlap = len(desc_tokens & dp_tokens) / max(len(dp_tokens), 1)
                        if overlap > best_overlap and overlap >= 0.4:
                            best_overlap = overlap
                            best_product = dp
                            best_conf = round(min(0.82, 0.45 + overlap * 0.4), 2)
                            evidence_parts = [f'Token overlap ({round(overlap*100)}%) with demand product "{dp.display_name}" — human confirmation required.']

                if best_product:
                    line.write({
                        'suggested_product_id': best_product.id,
                        'product_id': line.product_id.id or best_product.id,
                        'product_uom_id': line.product_uom_id.id or best_product.uom_id.id,
                        'match_state': 'suggested',
                        'confidence': best_conf,
                        'match_evidence': '; '.join(evidence_parts),
                    })
                else:
                    line.write({
                        'match_state': 'unmatched',
                        'match_evidence': 'No confident match found. Please select the Odoo product manually.',
                    })
            if rec.state == 'extracted':
                rec.state = 'needs_review'
        return True

    def action_verify_quote(self):
        """Explicit human verification step confirming extracted values & matches."""
        for rec in self:
            if not rec.line_ids:
                raise UserError(_('Add at least one quotation line before verifying.'))
            rec.line_ids.filtered(lambda l: l.product_id and l.match_state != 'rejected').write({
                'match_state': 'confirmed',
            })
            rec._normalize_amounts(
                target_currency=rec.analysis_id.currency_id,
                rate_date=rec.analysis_id._get_conversion_rate_date(rec),
            )
            rec.write({
                'state': 'verified',
                'reviewer_id': self.env.user.id,
                'reviewed_date': fields.Datetime.now(),
            })
            rec.message_post(body=_('Quotation verified by %s.', self.env.user.display_name))
        return True

    def action_exclude_quote(self):
        for rec in self:
            rec.state = 'excluded'
            rec.message_post(body=_('Quotation excluded from comparison by %s.', self.env.user.display_name))
        return True

    def action_reopen_review(self):
        for rec in self:
            rec.state = 'needs_review'
        return True

    def action_create_or_update_draft_rfq(self):
        """Create a draft RFQ from a verified quote (never confirms!)."""
        self.ensure_one()
        if not self.env.user.has_group('purchase.group_purchase_user'):
            raise AccessError(_('Purchase User rights are required to create draft RFQs.'))
        if self.state not in ('verified', 'selected'):
            raise UserError(_('Verify the quotation before preparing a draft RFQ.'))
        if not self.partner_id.active:
            raise UserError(_('Cannot create an RFQ for an inactive/blocked vendor.'))

        if self.purchase_order_id and self.purchase_order_id.state == 'draft':
            po = self.purchase_order_id
        else:
            po = self.env['purchase.order'].create({
                'partner_id': self.partner_id.id,
                'company_id': self.company_id.id,
                'currency_id': self.currency_id.id,
                'partner_ref': self.quote_reference or False,
                'origin': f'{self.analysis_id.name} / {self.name}',
                'procurement_analysis_id': self.analysis_id.id,
                'procurement_quote_id': self.id,
                'payment_term_id': self.payment_term_id.id or False,
                'incoterm_id': self.incoterm_id.id or False,
            })
            self.purchase_order_id = po.id

        POL = self.env['purchase.order.line']
        existing_prods = set(po.order_line.mapped('product_id').ids)
        for line in self.line_ids:
            if not line.product_id or line.product_id.id in existing_prods:
                continue
            POL.create({
                'order_id': po.id,
                'product_id': line.product_id.id,
                'name': line.original_description or line.product_id.display_name,
                'product_qty': line.product_qty,
                'product_uom_id': (line.product_uom_id or line.product_id.uom_id).id,
                'price_unit': line.price_unit,
                'discount': line.discount,
                'tax_ids': [(6, 0, line.tax_ids.ids)],
            })
        self.message_post(body=_('Prepared Draft RFQ %s from verified quotation (not confirmed).', po.name))
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'purchase.order',
            'res_id': po.id,
            'view_mode': 'form',
        }

    @api.model
    def _cron_flag_expired_quotes(self):
        today = fields.Date.context_today(self)
        expired = self.search([
            ('validity_date', '!=', False),
            ('validity_date', '<', today),
            ('state', 'not in', ('excluded', 'selected')),
        ])
        for q in expired:
            q.analysis_id._raise_exception(
                'expired_quote', 'high',
                f'Quotation {q.name} from {q.partner_id.display_name} expired on {q.validity_date}.',
                quote=q,
            )
        return True


class ProcurementAiQuoteLine(models.Model):
    _name = 'procurement.ai.quote.line'
    _description = 'Normalized Vendor Quotation Line'
    _order = 'sequence, id'
    _check_company_auto = True

    quote_id = fields.Many2one(
        'procurement.ai.quote', string='Quotation', required=True, ondelete='cascade', index=True,
    )
    company_id = fields.Many2one('res.company', related='quote_id.company_id', store=True, index=True)
    currency_id = fields.Many2one('res.currency', related='quote_id.currency_id', store=True)
    analysis_currency_id = fields.Many2one('res.currency', related='quote_id.analysis_currency_id', store=True)
    sequence = fields.Integer(default=10)

    # Original extracted values (preserved separately from normalized values!)
    vendor_product_ref = fields.Char(string='Vendor Product Ref')
    original_description = fields.Char(string='Extracted Description')
    original_qty = fields.Float(string='Extracted Qty', digits='Product Unit', readonly=True)
    original_uom = fields.Char(string='Extracted UoM', readonly=True)
    original_price_unit = fields.Float(string='Extracted Unit Price', digits='Product Price', readonly=True)
    original_discount = fields.Float(string='Extracted Disc (%)', readonly=True)
    original_tax_text = fields.Char(string='Extracted Tax', readonly=True)
    original_delivery_days = fields.Integer(string='Extracted Lead Days', readonly=True)
    uncertain_fields = fields.Char(string='Uncertain / Missing Fields', readonly=True)

    # Normalized / human-reviewed values
    suggested_product_id = fields.Many2one('product.product', string='Suggested Product', readonly=True)
    product_id = fields.Many2one('product.product', string='Matched Odoo Product', domain="[('purchase_ok', '=', True)]")
    product_qty = fields.Float(string='Quantity', digits='Product Unit', required=True, default=1.0)
    product_uom_id = fields.Many2one('uom.uom', string='Unit')
    price_unit = fields.Float(string='Unit Price', digits='Product Price', default=0.0)
    discount = fields.Float(string='Discount (%)', default=0.0)
    tax_ids = fields.Many2many(
        'account.tax', string='Taxes', domain="[('type_tax_use', '=', 'purchase')]",
    )
    delivery_days = fields.Integer(string='Lead Time (Days)', default=0)
    notes = fields.Char(string='Notes')

    line_subtotal = fields.Monetary(
        string='Subtotal', currency_field='currency_id', compute='_compute_line_amounts', store=True,
    )
    line_tax = fields.Monetary(
        string='Taxes', currency_field='currency_id', compute='_compute_line_amounts', store=True,
    )
    line_total = fields.Monetary(
        string='Total', currency_field='currency_id', compute='_compute_line_amounts', store=True,
    )
    normalized_unit_price = fields.Float(
        string='Norm. Unit Price', digits='Product Price', readonly=True,
    )
    normalized_line_total = fields.Monetary(
        string='Norm. Line Total', currency_field='analysis_currency_id', readonly=True,
    )

    match_state = fields.Selection([
        ('unmatched', 'Unmatched'),
        ('suggested', 'Suggested (Confirm)'),
        ('confirmed', 'Confirmed'),
        ('rejected', 'Rejected'),
    ], string='Match Status', default='unmatched', required=True)
    confidence = fields.Float(string='Confidence', digits=(3, 2), default=0.0)
    match_evidence = fields.Char(string='Match Evidence', readonly=True)

    @api.depends('product_qty', 'price_unit', 'discount', 'tax_ids', 'currency_id', 'product_id')
    def _compute_line_amounts(self):
        for rec in self:
            net_unit = (rec.price_unit or 0.0) * (1.0 - (rec.discount or 0.0) / 100.0)
            if rec.tax_ids and rec.currency_id:
                res = rec.tax_ids.compute_all(
                    net_unit, currency=rec.currency_id, quantity=rec.product_qty or 0.0,
                    product=rec.product_id or None, partner=rec.quote_id.partner_id or None,
                )
                rec.line_subtotal = round(res['total_excluded'], 2)
                rec.line_tax = round(res['total_included'] - res['total_excluded'], 2)
                rec.line_total = round(res['total_included'], 2)
            else:
                sub = round(net_unit * (rec.product_qty or 0.0), 2)
                rec.line_subtotal = sub
                rec.line_tax = 0.0
                rec.line_total = sub

    def write(self, vals):
        tracked = {'product_id', 'product_qty', 'price_unit', 'discount', 'product_uom_id', 'tax_ids', 'delivery_days'}
        is_correction = bool(tracked & set(vals.keys())) and not self.env.context.get('skip_correction_count')
        res = super().write(vals)
        if is_correction:
            for q in self.mapped('quote_id'):
                if q.state in ('extracted', 'needs_review', 'verified'):
                    q.sudo().write({'correction_count': q.correction_count + 1})
        return res

    def action_confirm_match(self):
        for rec in self:
            if not rec.product_id:
                raise UserError(_('Select an Odoo product before confirming the match.'))
            rec.match_state = 'confirmed'
        return True
