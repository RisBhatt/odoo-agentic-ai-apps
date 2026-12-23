# -*- coding: utf-8 -*-
import base64
import logging

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError, ValidationError

from ..services.quote_parser import QuoteParseError, parse_quote_file

_logger = logging.getLogger(__name__)


class ProcurementAiAnalysisWizard(models.TransientModel):
    _name = 'procurement.ai.analysis.wizard'
    _description = 'Start AI Procurement Analysis Wizard'

    source_type = fields.Selection([
        ('manual', 'Manual Product Selection'),
        ('rfq', 'Existing RFQ / Purchase Order'),
        ('replenishment', 'Replenishment / Orderpoint'),
    ], string='Demand Source', required=True, default='manual')
    title = fields.Char(string='Analysis Title')
    company_id = fields.Many2one('res.company', default=lambda self: self.env.company, required=True)
    source_po_id = fields.Many2one('purchase.order', string='Source RFQ/PO', check_company=True)
    orderpoint_ids = fields.Many2many('stock.warehouse.orderpoint', string='Replenishment Orderpoints')
    product_ids = fields.Many2many('product.product', string='Products', domain="[('purchase_ok', '=', True)]")
    warehouse_id = fields.Many2one('stock.warehouse', string='Destination Warehouse', check_company=True)
    required_date = fields.Date(string='Required Date')
    auto_summarize = fields.Boolean(string='Generate Demand Summary & Shortlist', default=True)

    def action_create_analysis(self):
        self.ensure_one()
        if not self.env.user.has_group('procurement_ai_agent.group_procurement_ai_user'):
            raise AccessError(_('Only Procurement Users or Managers can create analyses.'))

        line_vals = []
        source_ref = ''
        warehouse = self.warehouse_id
        if self.source_type == 'rfq':
            if not self.source_po_id:
                raise UserError(_('Please select a source RFQ / Purchase Order.'))
            if self.source_po_id.company_id != self.company_id:
                raise AccessError(_('Source RFQ must belong to the active company.'))
            source_ref = self.source_po_id.name
            if not warehouse and self.source_po_id.picking_type_id:
                warehouse = self.source_po_id.picking_type_id.warehouse_id
            for pol in self.source_po_id.order_line.filtered(lambda l: l.product_id):
                line_vals.append((0, 0, {
                    'product_id': pol.product_id.id,
                    'description': pol.name or pol.product_id.display_name,
                    'product_qty': pol.product_qty or 1.0,
                    'product_uom_id': (pol.product_uom_id or pol.product_id.uom_id).id,
                    'required_date': pol.date_planned.date() if pol.date_planned else self.required_date,
                    'target_price': pol.price_unit or pol.product_id.standard_price,
                    'source_line_ref': f'{self.source_po_id.name}#{pol.id}',
                }))
        elif self.source_type == 'replenishment':
            if not self.orderpoint_ids:
                raise UserError(_('Please select at least one replenishment orderpoint.'))
            source_ref = ', '.join(self.orderpoint_ids.mapped('name'))
            for op in self.orderpoint_ids:
                if op.company_id != self.company_id:
                    raise AccessError(_('Orderpoint must belong to the active company.'))
                if not warehouse and op.warehouse_id:
                    warehouse = op.warehouse_id
                qty = op.qty_to_order if op.qty_to_order > 0 else max(op.product_max_qty - op.product_min_qty, 1.0)
                line_vals.append((0, 0, {
                    'product_id': op.product_id.id,
                    'description': op.product_id.display_name,
                    'product_qty': qty,
                    'product_uom_id': (op.product_uom or op.product_id.uom_id).id,
                    'required_date': self.required_date,
                    'target_price': op.product_id.standard_price,
                    'source_line_ref': op.name,
                }))
        else:
            if not self.product_ids:
                raise UserError(_('Please select at least one product.'))
            for prod in self.product_ids:
                line_vals.append((0, 0, {
                    'product_id': prod.id,
                    'description': prod.display_name,
                    'product_qty': 1.0,
                    'product_uom_id': prod.uom_id.id,
                    'required_date': self.required_date,
                    'target_price': prod.standard_price,
                }))

        analysis = self.env['procurement.ai.analysis'].create({
            'title': self.title or (f'Analysis: {source_ref}' if source_ref else _('Procurement Analysis')),
            'company_id': self.company_id.id,
            'source_type': self.source_type,
            'source_po_id': self.source_po_id.id if self.source_type == 'rfq' else False,
            'source_ref': source_ref,
            'warehouse_id': warehouse.id if warehouse else False,
            'required_date': self.required_date or fields.Date.context_today(self),
            'line_ids': line_vals,
        })
        if self.auto_summarize and analysis.line_ids:
            analysis.action_generate_demand_summary()
            analysis.action_suggest_vendors()

        return {
            'type': 'ir.actions.act_window',
            'res_model': 'procurement.ai.analysis',
            'res_id': analysis.id,
            'view_mode': 'form',
        }


class ProcurementAiQuoteImportWizard(models.TransientModel):
    _name = 'procurement.ai.quote.import.wizard'
    _description = 'Import Vendor Quotation (CSV, XLSX, PDF, or Manual)'

    analysis_id = fields.Many2one('procurement.ai.analysis', string='Analysis', required=True)
    partner_id = fields.Many2one('res.partner', string='Vendor', required=True, domain="[('active', '=', True)]")
    import_mode = fields.Selection([
        ('file', 'Upload File (CSV / XLSX / PDF)'),
        ('manual', 'Manual Draft Entry'),
    ], string='Import Mode', default='file', required=True)
    quote_file = fields.Binary(string='Quotation File', attachment=False)
    quote_filename = fields.Char(string='File Name')
    quote_reference = fields.Char(string='Vendor Quote Reference')
    currency_id = fields.Many2one('res.currency', string='Quote Currency')
    validity_date = fields.Date(string='Valid Until')
    lead_time_days = fields.Integer(string='Lead Time (Days)', default=0)
    delivery_charge = fields.Float(string='Delivery / Freight Charge', default=0.0)
    auto_match = fields.Boolean(string='Suggest Product Matches (Requires Review)', default=True)

    def _try_optional_idp_adapter(self, raw_bytes, filename):
        """Optional integration hook: only runs if document_idp_ai is installed."""
        if 'document.idp.ai' not in self.env:
            return None
        try:
            adapter = self.env['document.idp.ai']
            if hasattr(adapter, 'extract_vendor_quote'):
                return adapter.extract_vendor_quote(raw_bytes=raw_bytes, filename=filename)
        except Exception as exc:
            _logger.warning('Optional document_idp_ai adapter failed; falling back to local parser: %s', exc)
        return None

    def action_import_quote(self):
        self.ensure_one()
        if not self.env.user.has_group('procurement_ai_agent.group_procurement_ai_user'):
            raise AccessError(_('Only Procurement Users or Managers can import quotations.'))
        analysis = self.analysis_id
        if analysis.company_id.id not in self.env.companies.ids:
            raise AccessError(_('Cross-company quote import is forbidden.'))

        if self.import_mode == 'manual':
            line_vals = [
                (0, 0, {
                    'product_id': l.product_id.id,
                    'original_description': l.description or (l.product_id.display_name if l.product_id else ''),
                    'product_qty': l.product_qty,
                    'product_uom_id': (l.product_uom_id or (l.product_id.uom_id if l.product_id else False)).id if (l.product_uom_id or l.product_id) else False,
                    'price_unit': l.target_price or 0.0,
                    'delivery_days': self.lead_time_days,
                    'match_state': 'confirmed' if l.product_id else 'unmatched',
                    'confidence': 1.0 if l.product_id else 0.0,
                })
                for l in analysis.line_ids
            ]
            quote = self.env['procurement.ai.quote'].create({
                'analysis_id': analysis.id,
                'partner_id': self.partner_id.id,
                'quote_reference': self.quote_reference or False,
                'currency_id': (self.currency_id or analysis.currency_id).id,
                'validity_date': self.validity_date,
                'lead_time_days': self.lead_time_days,
                'delivery_charge': self.delivery_charge,
                'parser_used': 'manual_entry',
                'state': 'draft',
                'line_ids': line_vals,
            })
            return {
                'type': 'ir.actions.act_window',
                'res_model': 'procurement.ai.quote',
                'res_id': quote.id,
                'view_mode': 'form',
            }

        if not self.quote_file or not self.quote_filename:
            raise UserError(_('Please attach a CSV, XLSX, or PDF quotation file.'))

        raw_bytes = base64.b64decode(self.quote_file)
        max_mb_raw = self.env['ir.config_parameter'].sudo().get_param('procurement_ai_agent.max_upload_mb', '10')
        max_mb = int(max_mb_raw) if str(max_mb_raw).isdigit() else 10

        try:
            parsed = self._try_optional_idp_adapter(raw_bytes, self.quote_filename)
            if not parsed:
                parsed = parse_quote_file(self.quote_filename, raw_bytes, max_mb=max_mb)
        except QuoteParseError as exc:
            self.env['procurement.ai.run.log']._record_event(
                operation='quote_extraction',
                status='error',
                analysis=analysis,
                input_refs=self.quote_filename,
                error_category='unsupported_file',
                error_message=str(exc),
            )
            raise UserError(_('%s', str(exc))) from exc

        file_hash = parsed.get('file_hash')
        dup = self.env['procurement.ai.quote'].search([
            ('analysis_id', '=', analysis.id),
            ('file_hash', '=', file_hash),
        ], limit=1)
        if dup:
            self.env['procurement.ai.run.log']._record_event(
                operation='quote_extraction',
                status='rejected',
                analysis=analysis,
                input_refs=self.quote_filename,
                error_category='duplicate_submission',
                error_message=f'Duplicate file hash matched existing quote {dup.name}.',
            )
            raise UserError(_('Duplicate document detected: this exact file was already imported as %s.', dup.name))

        # Preserve original attachment securely
        attachment = self.env['ir.attachment'].create({
            'name': self.quote_filename,
            'datas': self.quote_file,
            'res_model': 'procurement.ai.analysis',
            'res_id': analysis.id,
        })

        meta = parsed.get('metadata') or {}
        quote_currency = self.currency_id or analysis.currency_id
        if not self.currency_id and meta.get('currency'):
            found_curr = self.env['res.currency'].search([('name', '=', meta['currency'])], limit=1)
            if found_curr:
                quote_currency = found_curr

        line_vals = []
        for row in parsed.get('lines') or []:
            uom_rec = False
            if row.get('original_uom'):
                uom_rec = self.env['uom.uom'].search([('name', '=ilike', row['original_uom'])], limit=1)
            uncertain = ', '.join(row.get('uncertain_fields') or [])
            line_vals.append((0, 0, {
                'vendor_product_ref': row.get('vendor_product_ref') or '',
                'original_description': row.get('original_description') or '',
                'original_qty': row.get('original_qty') or 0.0,
                'original_uom': row.get('original_uom') or '',
                'original_price_unit': row.get('original_price_unit') or 0.0,
                'original_discount': row.get('original_discount') or 0.0,
                'original_tax_text': row.get('original_tax_text') or '',
                'original_delivery_days': row.get('original_delivery_days') or 0,
                'uncertain_fields': uncertain,
                # Seed editable working values from extracted values (still unverified!)
                'product_qty': row.get('original_qty') or 1.0,
                'product_uom_id': uom_rec.id if uom_rec else False,
                'price_unit': row.get('original_price_unit') or 0.0,
                'discount': row.get('original_discount') or 0.0,
                'delivery_days': row.get('original_delivery_days') or self.lead_time_days,
                'match_state': 'unmatched',
                'confidence': row.get('confidence') or 0.0,
            }))

        warnings = parsed.get('warnings') or []
        quote = self.env['procurement.ai.quote'].create({
            'analysis_id': analysis.id,
            'partner_id': self.partner_id.id,
            'source_attachment_id': attachment.id,
            'file_hash': file_hash,
            'parser_used': parsed.get('parser') or 'local_parser',
            'extracted_excerpt': parsed.get('raw_excerpt') or '',
            'extraction_warnings': '\n'.join(warnings) if warnings else False,
            'quote_reference': self.quote_reference or meta.get('quote_reference') or False,
            'quote_date': meta.get('quote_date') or fields.Date.context_today(self),
            'validity_date': self.validity_date or meta.get('validity_date') or False,
            'currency_id': quote_currency.id,
            'payment_terms_text': meta.get('payment_terms') or False,
            'delivery_terms_text': meta.get('incoterms') or False,
            'delivery_charge': self.delivery_charge or meta.get('delivery_charge') or 0.0,
            'lead_time_days': self.lead_time_days or meta.get('lead_time_days') or 0,
            'state': 'extracted',
            'line_ids': line_vals,
        })
        attachment.write({'res_model': 'procurement.ai.quote', 'res_id': quote.id})

        if warnings:
            analysis._raise_exception(
                'parsing_issue', 'medium',
                f'Document {self.quote_filename} imported for {quote.name} with warnings: ' + '; '.join(warnings),
                quote=quote,
            )

        if self.auto_match and quote.line_ids:
            quote.action_auto_match_products()

        self.env['procurement.ai.run.log']._record_event(
            operation='quote_extraction',
            status='success',
            analysis=analysis,
            provider_name=parsed.get('parser') or 'local_parser',
            model_identifier='deterministic-parser-v1',
            input_refs=self.quote_filename,
            output_summary=f'Extracted {len(line_vals)} line(s) into {quote.name}; awaiting human review.',
            approval_status='pending_review',
        )
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'procurement.ai.quote',
            'res_id': quote.id,
            'view_mode': 'form',
        }


class ProcurementAiRfqWizard(models.TransientModel):
    _name = 'procurement.ai.rfq.wizard'
    _description = 'User-Confirmed Draft RFQ Preparation Wizard'

    analysis_id = fields.Many2one('procurement.ai.analysis', string='Analysis', required=True)
    mode = fields.Selection([
        ('create_new', 'Create One Draft RFQ per Selected Vendor'),
        ('append_existing', 'Add Lines to an Existing Draft RFQ'),
    ], string='Action', default='create_new', required=True)
    vendor_ids = fields.Many2many('res.partner', string='Selected Vendors', domain="[('active', '=', True)]")
    existing_po_id = fields.Many2one(
        'purchase.order', string='Existing Draft RFQ',
        domain="[('state', '=', 'draft')]",
    )
    confirm_draft_only = fields.Boolean(
        string='I confirm this creates/updates DRAFT RFQs only (no email sent, no PO confirmed).',
        default=False,
    )

    def action_prepare_rfqs(self):
        self.ensure_one()
        if not self.confirm_draft_only:
            raise UserError(_('Please tick the confirmation checkbox to proceed.'))
        if not self.env.user.has_group('purchase.group_purchase_user'):
            raise AccessError(_('Purchase User rights are required to create draft RFQs.'))

        tools = self.env['procurement.ai.tools']
        if self.mode == 'create_new':
            if not self.vendor_ids:
                raise UserError(_('Select at least one active vendor.'))
            created_ids = []
            for vendor in self.vendor_ids:
                res = tools.execute_tool(
                    'create_draft_rfq',
                    params={'analysis_id': self.analysis_id.id, 'partner_id': vendor.id},
                    user_confirmed=True,
                )
                created_ids.append(res['po_id'])
            return {
                'type': 'ir.actions.act_window',
                'name': _('Prepared Draft RFQs'),
                'res_model': 'purchase.order',
                'view_mode': 'list,form',
                'domain': [('id', 'in', created_ids)],
            }
        else:
            if not self.existing_po_id:
                raise UserError(_('Select an existing draft RFQ.'))
            res = tools.execute_tool(
                'add_lines_to_draft_rfq',
                params={'analysis_id': self.analysis_id.id, 'po_id': self.existing_po_id.id},
                user_confirmed=True,
            )
            return {
                'type': 'ir.actions.act_window',
                'res_model': 'purchase.order',
                'res_id': res['po_id'],
                'view_mode': 'form',
            }


class ProcurementAiOverrideWizard(models.TransientModel):
    _name = 'procurement.ai.override.wizard'
    _description = 'Manager Override Recommendation Wizard'

    analysis_id = fields.Many2one('procurement.ai.analysis', string='Analysis', required=True)
    comparison_id = fields.Many2one('procurement.ai.comparison', string='Comparison Snapshot', required=True)
    quote_id = fields.Many2one(
        'procurement.ai.quote', string='Selected Override Quote',
        domain="[('analysis_id', '=', analysis_id), ('state', '!=', 'excluded')]",
        required=True,
    )
    reason = fields.Text(string='Mandatory Override Reason', required=True)

    def action_confirm_override(self):
        self.ensure_one()
        if not self.env.user.has_group('procurement_ai_agent.group_procurement_ai_manager'):
            raise AccessError(_('Only Procurement Managers may override sourcing recommendations.'))
        if not (self.reason or '').strip():
            raise ValidationError(_('A clear reason is mandatory to override a recommendation.'))

        now = fields.Datetime.now()
        self.comparison_id.with_context(procurement_ai_override_write=True).write({
            'is_overridden': True,
            'override_vendor_id': self.quote_id.partner_id.id,
            'override_quote_id': self.quote_id.id,
            'override_reason': self.reason.strip(),
            'override_by': self.env.user.id,
            'override_date': now,
        })
        self.analysis_id.write({
            'selected_vendor_id': self.quote_id.partner_id.id,
            'selected_quote_id': self.quote_id.id,
            'override_reason': self.reason.strip(),
            'approval_state': 'overridden',
            'state': 'decided',
            'decided_date': now,
        })
        self.quote_id.state = 'selected'
        self.analysis_id.message_post(body=_(
            'Recommendation overridden by %s in favor of %s (%s). Reason: %s',
            self.env.user.display_name, self.quote_id.partner_id.display_name,
            self.quote_id.name, self.reason.strip(),
        ))
        self.env['procurement.ai.run.log']._record_event(
            operation='recommendation_override',
            status='success',
            analysis=self.analysis_id,
            input_refs=self.comparison_id.name,
            output_summary=f'Overridden to {self.quote_id.partner_id.display_name}: {self.reason.strip()[:300]}',
            approval_status='overridden',
        )
        return {'type': 'ir.actions.act_window_close'}
