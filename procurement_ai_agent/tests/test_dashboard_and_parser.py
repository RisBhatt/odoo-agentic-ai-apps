# -*- coding: utf-8 -*-
import io
from datetime import timedelta

from odoo import fields
from odoo.tests.common import TransactionCase, tagged

from ..services.quote_parser import QuoteParseError, parse_quote_file, sanitize_cell_text


@tagged('post_install', '-at_install')
class TestProcurementAiDashboardAndParser(TransactionCase):

    def test_parser_rejects_unsupported_and_corrupted_files(self):
        with self.assertRaises(QuoteParseError):
            parse_quote_file('malware.exe', b'MZ...', max_mb=10)
        with self.assertRaises(QuoteParseError):
            parse_quote_file('fake.pdf', b'not a real pdf', max_mb=10)
        with self.assertRaises(QuoteParseError):
            parse_quote_file('fake.xlsx', b'not a zip', max_mb=10)
        with self.assertRaises(QuoteParseError):
            parse_quote_file('huge.csv', b'a' * (2 * 1024 * 1024), max_mb=1)

    def test_parser_formula_injection_sanitized(self):
        self.assertEqual(sanitize_cell_text('=CMD|"/c calc"!A0'), 'CMD|"/c calc"!A0')
        self.assertEqual(sanitize_cell_text('+SUM(1,2)'), 'SUM(1,2)')

    def test_parser_xlsx_extraction(self):
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Vendor:', 'XLSX Test Supplier'])
        ws.append(['Quote No:', 'XLS-42'])
        ws.append(['SKU', 'Description', 'Qty', 'Unit Price', 'Lead Time'])
        ws.append(['SKU-1', 'Precision Gear', 12, 19.50, 9])
        buf = io.BytesIO()
        wb.save(buf)
        parsed = parse_quote_file('vendor_quote.xlsx', buf.getvalue(), max_mb=10)
        self.assertEqual(parsed['metadata']['quote_reference'], 'XLS-42')
        self.assertEqual(len(parsed['lines']), 1)
        self.assertEqual(parsed['lines'][0]['original_qty'], 12.0)
        self.assertEqual(parsed['lines'][0]['original_price_unit'], 19.5)

    def test_dashboard_reconciles_with_records(self):
        product = self.env['product.product'].create({'name': 'Dash Item', 'purchase_ok': True})
        vendor = self.env['res.partner'].create({'name': 'Dash Vendor'})
        analysis = self.env['procurement.ai.analysis'].create({
            'title': 'Dash Analysis',
            'line_ids': [(0, 0, {
                'product_id': product.id,
                'product_qty': 10.0,
                'product_uom_id': product.uom_id.id,
                'target_price': 50.0,
            })],
        })
        q1 = self.env['procurement.ai.quote'].create({
            'analysis_id': analysis.id,
            'partner_id': vendor.id,
            'line_ids': [(0, 0, {
                'product_id': product.id,
                'product_qty': 10.0,
                'product_uom_id': product.uom_id.id,
                'price_unit': 40.0,
                'match_state': 'confirmed',
            })],
        })
        q1._normalize_amounts()
        analysis._run_comparison_snapshot()
        dash = self.env['procurement.ai.dashboard'].create({'company_id': self.env.company.id})
        expected_pending = self.env['procurement.ai.analysis'].search_count([
            ('company_id', '=', self.env.company.id),
            ('state', 'not in', ('done', 'cancelled')),
        ])
        self.assertEqual(dash.pending_analyses, expected_pending)
        self.assertGreaterEqual(dash.estimated_savings_total, 100.0)

    def test_retention_purge_cron(self):
        log = self.env['procurement.ai.run.log']._record_event(
            operation='demand_summary',
            status='success',
            output_summary='Old expired entry',
            retention_days=1,
        )
        log.sudo().write({'expires_at': fields.Datetime.now() - timedelta(days=2)})
        self.env['procurement.ai.run.log']._cron_purge_expired_logs()
        self.assertFalse(log.exists())
