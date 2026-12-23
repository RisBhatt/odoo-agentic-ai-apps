# -*- coding: utf-8 -*-
from odoo.exceptions import AccessError, UserError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestProcurementAiSecurity(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company_a = cls.env.company
        cls.company_b = cls.env['res.company'].create({'name': 'Company B Procurement Test'})

        cls.group_user = cls.env.ref('procurement_ai_agent.group_procurement_ai_user')
        cls.group_manager = cls.env.ref('procurement_ai_agent.group_procurement_ai_manager')
        cls.group_auditor = cls.env.ref('procurement_ai_agent.group_procurement_ai_auditor')
        cls.group_admin = cls.env.ref('procurement_ai_agent.group_procurement_ai_admin')

        cls.user_buyer = cls.env['res.users'].create({
            'name': 'PAI Buyer',
            'login': 'pai_buyer',
            'email': 'buyer@example.com',
            'company_id': cls.company_a.id,
            'company_ids': [(6, 0, [cls.company_a.id])],
            'group_ids': [(6, 0, [cls.group_user.id])],
        })
        cls.user_manager = cls.env['res.users'].create({
            'name': 'PAI Manager',
            'login': 'pai_manager',
            'email': 'manager@example.com',
            'company_id': cls.company_a.id,
            'company_ids': [(6, 0, [cls.company_a.id])],
            'group_ids': [(6, 0, [cls.group_manager.id])],
        })
        cls.user_auditor = cls.env['res.users'].create({
            'name': 'PAI Auditor',
            'login': 'pai_auditor',
            'email': 'auditor@example.com',
            'company_id': cls.company_a.id,
            'company_ids': [(6, 0, [cls.company_a.id])],
            'group_ids': [(6, 0, [cls.group_auditor.id])],
        })
        cls.user_ai_admin = cls.env['res.users'].create({
            'name': 'PAI AI Admin',
            'login': 'pai_ai_admin',
            'email': 'aiadmin@example.com',
            'company_id': cls.company_a.id,
            'company_ids': [(6, 0, [cls.company_a.id])],
            'group_ids': [(6, 0, [cls.group_admin.id])],
        })
        cls.user_company_b = cls.env['res.users'].create({
            'name': 'PAI Buyer Co B',
            'login': 'pai_buyer_b',
            'email': 'buyerb@example.com',
            'company_id': cls.company_b.id,
            'company_ids': [(6, 0, [cls.company_b.id])],
            'group_ids': [(6, 0, [cls.group_manager.id])],
        })

        cls.product = cls.env['product.product'].create({
            'name': 'Steel Bolt M10',
            'default_code': 'SB-M10',
            'purchase_ok': True,
            'standard_price': 10.0,
        })
        cls.vendor = cls.env['res.partner'].create({'name': 'Acme Steel Supply'})
        cls.analysis_a = cls.env['procurement.ai.analysis'].create({
            'title': 'Company A Analysis',
            'company_id': cls.company_a.id,
            'line_ids': [(0, 0, {
                'product_id': cls.product.id,
                'product_qty': 10.0,
                'product_uom_id': cls.product.uom_id.id,
                'target_price': 10.0,
            })],
        })
        cls.quote_a = cls.env['procurement.ai.quote'].create({
            'analysis_id': cls.analysis_a.id,
            'partner_id': cls.vendor.id,
            'currency_id': cls.company_a.currency_id.id,
            'line_ids': [(0, 0, {
                'product_id': cls.product.id,
                'product_qty': 10.0,
                'product_uom_id': cls.product.uom_id.id,
                'price_unit': 9.5,
                'match_state': 'confirmed',
            })],
        })
        cls.comp_a = cls.analysis_a._run_comparison_snapshot()
        cls.log_a = cls.env['procurement.ai.run.log'].search([('analysis_id', '=', cls.analysis_a.id)], limit=1)

    def test_auditor_is_read_only(self):
        self.assertTrue(self.analysis_a.with_user(self.user_auditor).read(['name']))
        self.assertTrue(self.comp_a.with_user(self.user_auditor).read(['name']))
        self.assertTrue(self.log_a.with_user(self.user_auditor).read(['name']))
        with self.assertRaises(AccessError):
            self.analysis_a.with_user(self.user_auditor).write({'title': 'Tampered'})
        with self.assertRaises(AccessError):
            self.quote_a.with_user(self.user_auditor).write({'notes': 'Tampered'})
        with self.assertRaises(AccessError):
            self.env['procurement.ai.analysis'].with_user(self.user_auditor).create({'title': 'No'})

    def test_ai_admin_isolated_from_purchasing_records(self):
        # AI Admin can manage providers and read logs, NOT purchasing records
        provider = self.env['procurement.ai.provider'].with_user(self.user_ai_admin).create({
            'name': 'Admin Test Provider',
            'provider_type': 'local_rule',
        })
        self.assertTrue(provider.exists())
        self.assertTrue(self.log_a.with_user(self.user_ai_admin).read(['name']))
        with self.assertRaises(AccessError):
            self.analysis_a.with_user(self.user_ai_admin).read(['name'])
        with self.assertRaises(AccessError):
            self.quote_a.with_user(self.user_ai_admin).read(['name'])

    def test_user_cannot_read_logs_or_secrets_or_override(self):
        with self.assertRaises(AccessError):
            self.env['procurement.ai.run.log'].with_user(self.user_buyer).search([])
        with self.assertRaises(AccessError):
            self.analysis_a.with_user(self.user_buyer).unlink()
        with self.assertRaises(AccessError):
            self.analysis_a.with_user(self.user_buyer).action_open_override_wizard()
        with self.assertRaises(AccessError):
            self.env['procurement.ai.criteria'].with_user(self.user_buyer).create({'name': 'Hack'})

    def test_multi_company_isolation(self):
        other_res = self.env['procurement.ai.analysis'].with_user(self.user_company_b).search([
            ('id', '=', self.analysis_a.id),
        ])
        self.assertFalse(other_res)
        other_logs = self.env['procurement.ai.run.log'].with_user(self.user_company_b).search([
            ('id', '=', self.log_a.id),
        ])
        self.assertFalse(other_logs)

    def test_audit_log_and_comparison_immutability(self):
        with self.assertRaises(AccessError):
            self.log_a.with_user(self.user_manager).write({'output_summary': 'Tampered'})
        with self.assertRaises(AccessError):
            self.log_a.with_user(self.user_manager).unlink()
        with self.assertRaises(AccessError):
            self.comp_a.with_user(self.user_manager).write({'recommendation': 'Tampered'})
        with self.assertRaises(AccessError):
            self.comp_a.with_user(self.user_manager).unlink()

    def test_forbidden_autonomous_tools_always_blocked(self):
        tools = self.env['procurement.ai.tools'].with_user(self.user_manager)
        for forbidden in (
            'confirm_purchase_order',
            'approve_purchase_order',
            'validate_receipt',
            'create_vendor_bill',
            'post_vendor_bill',
            'register_payment',
            'change_vendor_bank_details',
            'bypass_approval',
        ):
            with self.assertRaises(AccessError):
                tools.execute_tool(forbidden, user_confirmed=True)

    def test_draft_tool_requires_confirmation(self):
        tools = self.env['procurement.ai.tools'].with_user(self.user_buyer)
        with self.assertRaises(UserError):
            tools.execute_tool(
                'create_draft_rfq',
                params={'analysis_id': self.analysis_a.id, 'partner_id': self.vendor.id},
                user_confirmed=False,
            )
        res = tools.execute_tool(
            'create_draft_rfq',
            params={'analysis_id': self.analysis_a.id, 'partner_id': self.vendor.id},
            user_confirmed=True,
        )
        po = self.env['purchase.order'].browse(res['po_id'])
        self.assertEqual(po.state, 'draft')
        self.assertEqual(po.procurement_analysis_id, self.analysis_a)

    def test_manager_cannot_see_api_key_field(self):
        provider = self.env['procurement.ai.provider'].create({
            'name': 'Secret Provider',
            'provider_type': 'openai_compatible',
            'endpoint_url': 'https://api.example.com/v1/chat/completions',
            'api_key': 'sk-super-secret-value',
        })
        # Manager reading provider must not get api_key via normal field_get/read
        with self.assertRaises(AccessError):
            provider.with_user(self.user_manager).read(['api_key'])
        # AI Admin CAN read api_key
        self.assertEqual(provider.with_user(self.user_ai_admin).api_key, 'sk-super-secret-value')
