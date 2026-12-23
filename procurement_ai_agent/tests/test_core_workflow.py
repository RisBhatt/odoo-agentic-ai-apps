# -*- coding: utf-8 -*-
import base64
import json
from datetime import timedelta

from odoo import fields
from odoo.exceptions import UserError, ValidationError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestProcurementAiWorkflow(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.product = cls.env['product.product'].create({
            'name': 'Industrial Pump Valve',
            'default_code': 'IPV-200',
            'purchase_ok': True,
            'standard_price': 100.0,
        })
        cls.vendor_fast = cls.env['res.partner'].create({'name': 'Fast Valve Co'})
        cls.vendor_cheap = cls.env['res.partner'].create({'name': 'Budget Valve Ltd'})
        cls.vendor_inactive = cls.env['res.partner'].create({'name': 'Old Blocked Vendor', 'active': False})

        cls.env['product.supplierinfo'].create([
            {
                'partner_id': cls.vendor_fast.id,
                'product_tmpl_id': cls.product.product_tmpl_id.id,
                'product_code': 'FV-200',
                'price': 105.0,
                'delay': 5,
            },
            {
                'partner_id': cls.vendor_cheap.id,
                'product_tmpl_id': cls.product.product_tmpl_id.id,
                'product_code': 'BV-200',
                'price': 85.0,
                'delay': 20,
            },
            {
                'partner_id': cls.vendor_inactive.id,
                'product_tmpl_id': cls.product.product_tmpl_id.id,
                'price': 50.0,
                'delay': 2,
            },
        ])
        cls.term_net60 = cls.env['account.payment.term'].create({'name': '60 Days Net Test'})

    def test_flow_a_from_rfq_and_shortlist_excludes_inactive(self):
        rfq = self.env['purchase.order'].create({
            'partner_id': self.vendor_fast.id,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'name': self.product.display_name,
                'product_qty': 5.0,
                'product_uom_id': self.product.uom_id.id,
                'price_unit': 100.0,
            })],
        })
        wiz = self.env['procurement.ai.analysis.wizard'].create({
            'source_type': 'rfq',
            'source_po_id': rfq.id,
            'auto_summarize': True,
        })
        action = wiz.action_create_analysis()
        analysis = self.env['procurement.ai.analysis'].browse(action['res_id'])
        self.assertEqual(analysis.source_po_id, rfq)
        self.assertEqual(len(analysis.line_ids), 1)
        self.assertTrue(analysis.demand_summary)
        self.assertIn(self.vendor_fast.id, analysis.suggested_vendor_ids.ids)
        self.assertIn(self.vendor_cheap.id, analysis.suggested_vendor_ids.ids)
        self.assertNotIn(self.vendor_inactive.id, analysis.suggested_vendor_ids.ids)

    def test_flow_b_csv_import_dedupe_and_human_review(self):
        analysis = self.env['procurement.ai.analysis'].create({
            'title': 'CSV Import Test',
            'line_ids': [(0, 0, {
                'product_id': self.product.id,
                'product_qty': 10.0,
                'product_uom_id': self.product.uom_id.id,
                'target_price': 100.0,
            })],
        })
        csv_content = (
            "Vendor: Fast Valve Co\n"
            "Quote No: Q-1001\n"
            "SKU,Description,Qty,Unit Price,Discount,Lead Time\n"
            "FV-200,Industrial Pump Valve,10,95.00,0,7\n"
        ).encode('utf-8')
        b64 = base64.b64encode(csv_content)
        wiz = self.env['procurement.ai.quote.import.wizard'].create({
            'analysis_id': analysis.id,
            'partner_id': self.vendor_fast.id,
            'import_mode': 'file',
            'quote_file': b64,
            'quote_filename': 'quote_fast.csv',
            'auto_match': True,
        })
        action = wiz.action_import_quote()
        quote = self.env['procurement.ai.quote'].browse(action['res_id'])
        self.assertEqual(quote.state, 'needs_review')
        self.assertEqual(quote.quote_reference, 'Q-1001')
        self.assertEqual(len(quote.line_ids), 1)
        # Auto-match stays 'suggested' — never silently auto-confirmed!
        line = quote.line_ids[0]
        self.assertEqual(line.match_state, 'suggested')
        self.assertEqual(line.product_id, self.product)
        self.assertEqual(line.original_price_unit, 95.0)
        self.assertTrue(quote.source_attachment_id)

        # Duplicate file hash MUST be blocked
        wiz_dup = self.env['procurement.ai.quote.import.wizard'].create({
            'analysis_id': analysis.id,
            'partner_id': self.vendor_fast.id,
            'import_mode': 'file',
            'quote_file': b64,
            'quote_filename': 'quote_fast_copy.csv',
        })
        with self.assertRaises(UserError):
            wiz_dup.action_import_quote()

        # Verify human correction increments correction_count while preserving original_price_unit
        line.write({'price_unit': 92.0})
        self.assertEqual(line.original_price_unit, 95.0)
        self.assertEqual(line.price_unit, 92.0)
        self.assertGreaterEqual(quote.correction_count, 1)

        quote.action_verify_quote()
        self.assertEqual(quote.state, 'verified')
        self.assertEqual(quote.reviewer_id, self.env.user)

    def test_flow_c_comparison_scoring_override_and_exceptions(self):
        analysis = self.env['procurement.ai.analysis'].create({
            'title': 'Compare Test',
            'line_ids': [(0, 0, {
                'product_id': self.product.id,
                'product_qty': 10.0,
                'product_uom_id': self.product.uom_id.id,
                'target_price': 100.0,
            })],
        })
        q_cheap = self.env['procurement.ai.quote'].create({
            'analysis_id': analysis.id,
            'partner_id': self.vendor_cheap.id,
            'currency_id': self.company.currency_id.id,
            'validity_date': fields.Date.context_today(analysis) + timedelta(days=15),
            'lead_time_days': 18,
            'payment_term_id': self.term_net60.id,
            'delivery_charge': 20.0,
            'line_ids': [(0, 0, {
                'product_id': self.product.id,
                'product_qty': 10.0,
                'product_uom_id': self.product.uom_id.id,
                'price_unit': 80.0,
                'match_state': 'confirmed',
            })],
        })
        q_expired = self.env['procurement.ai.quote'].create({
            'analysis_id': analysis.id,
            'partner_id': self.vendor_fast.id,
            'currency_id': self.company.currency_id.id,
            'validity_date': fields.Date.context_today(analysis) - timedelta(days=5),
            'lead_time_days': 3,
            'line_ids': [(0, 0, {
                'product_id': self.product.id,
                'product_qty': 10.0,
                'product_uom_id': self.product.uom_id.id,
                'price_unit': 50.0,
                'match_state': 'confirmed',
            })],
        })
        comp = analysis._run_comparison_snapshot()
        # Expired quote MUST be disqualified and raise an exception
        self.assertEqual(comp.recommended_vendor_id, self.vendor_cheap)
        expired_exc = analysis.exception_ids.filtered(lambda e: e.category == 'expired_quote')
        self.assertTrue(expired_exc)
        breakdown = json.loads(comp.score_breakdown)
        exp_entry = next(b for b in breakdown if b['quote_id'] == q_expired.id)
        self.assertTrue(exp_entry['disqualified'])

        # Override requires mandatory reason and preserves original recommendation
        wiz = self.env['procurement.ai.override.wizard'].create({
            'analysis_id': analysis.id,
            'comparison_id': comp.id,
            'quote_id': q_expired.id,
            'reason': 'Strategic urgent stockout waiver approved verbally by ops director.',
        })
        wiz.action_confirm_override()
        self.assertTrue(comp.is_overridden)
        self.assertEqual(comp.recommended_vendor_id, self.vendor_cheap)
        self.assertEqual(comp.override_vendor_id, self.vendor_fast)
        self.assertEqual(analysis.selected_vendor_id, self.vendor_fast)
        self.assertEqual(analysis.approval_state, 'overridden')

        # Resolving exception requires a reason
        with self.assertRaises(UserError):
            expired_exc[0].action_resolve()
        expired_exc[0].resolution_reason = 'Verified with vendor validity extension email.'
        expired_exc[0].action_resolve()
        self.assertEqual(expired_exc[0].state, 'resolved')

    def test_duplicate_quote_reference_blocked(self):
        analysis = self.env['procurement.ai.analysis'].create({
            'title': 'Dup Ref Test',
            'line_ids': [(0, 0, {
                'product_id': self.product.id,
                'product_qty': 1.0,
                'product_uom_id': self.product.uom_id.id,
            })],
        })
        self.env['procurement.ai.quote'].create({
            'analysis_id': analysis.id,
            'partner_id': self.vendor_fast.id,
            'quote_reference': 'REF-999',
        })
        with self.assertRaises(ValidationError):
            self.env['procurement.ai.quote'].create({
                'analysis_id': analysis.id,
                'partner_id': self.vendor_fast.id,
                'quote_reference': 'ref-999',
            })

    def test_draft_rfq_wizard_never_confirms_po(self):
        analysis = self.env['procurement.ai.analysis'].create({
            'title': 'Draft RFQ Only',
            'line_ids': [(0, 0, {
                'product_id': self.product.id,
                'product_qty': 4.0,
                'product_uom_id': self.product.uom_id.id,
            })],
        })
        wiz = self.env['procurement.ai.rfq.wizard'].create({
            'analysis_id': analysis.id,
            'mode': 'create_new',
            'vendor_ids': [(6, 0, [self.vendor_fast.id, self.vendor_cheap.id])],
            'confirm_draft_only': True,
        })
        action = wiz.action_prepare_rfqs()
        pos = self.env['purchase.order'].search(action['domain'])
        self.assertEqual(len(pos), 2)
        self.assertTrue(all(po.state == 'draft' for po in pos))
