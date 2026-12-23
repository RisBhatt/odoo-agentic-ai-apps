# -*- coding: utf-8 -*-
import uuid
from datetime import timedelta

from odoo import api, fields, models, _
from odoo.exceptions import AccessError


class ProcurementAiRunLog(models.Model):
    _name = 'procurement.ai.run.log'
    _description = 'Procurement AI Audit & Run Log'
    _order = 'run_timestamp desc, id desc'
    _rec_name = 'name'

    name = fields.Char(
        string='Reference', required=True, readonly=True, copy=False,
        default=lambda self: _('New'),
    )
    trace_id = fields.Char(
        string='Trace ID', required=True, readonly=True, index=True,
        default=lambda self: str(uuid.uuid4()),
    )
    idempotency_key = fields.Char(string='Idempotency Key', readonly=True, index=True)
    analysis_id = fields.Many2one(
        'procurement.ai.analysis', string='Analysis', readonly=True,
        ondelete='set null', index=True,
    )
    company_id = fields.Many2one(
        'res.company', string='Company', required=True, readonly=True,
        default=lambda self: self.env.company, index=True,
    )
    user_id = fields.Many2one(
        'res.users', string='Requesting User', required=True, readonly=True,
        default=lambda self: self.env.user, index=True,
    )
    run_timestamp = fields.Datetime(
        string='Timestamp', required=True, readonly=True,
        default=fields.Datetime.now, index=True,
    )
    operation = fields.Selection([
        ('demand_summary', 'Demand Summary'),
        ('vendor_shortlist', 'Vendor Shortlist'),
        ('quote_extraction', 'Quote Extraction'),
        ('product_match', 'Product Matching'),
        ('quote_comparison', 'Quote Comparison'),
        ('ai_explanation', 'AI Explanation'),
        ('recommendation_override', 'Recommendation Override'),
        ('exception_raised', 'Exception Raised'),
        ('exception_resolved', 'Exception Resolved'),
        ('draft_rfq', 'Prepare Draft RFQ'),
        ('connection_test', 'Provider Connection Test'),
        ('tool_call', 'Tool Execution'),
    ], string='Operation', required=True, readonly=True, index=True)
    provider_name = fields.Char(string='Provider', readonly=True)
    model_identifier = fields.Char(string='Model', readonly=True)
    status = fields.Selection([
        ('success', 'Success'),
        ('fallback', 'Deterministic Fallback'),
        ('error', 'Error'),
        ('rejected', 'Rejected'),
    ], string='Status', required=True, readonly=True, default='success', index=True)
    input_refs = fields.Char(string='Input References', readonly=True)
    output_summary = fields.Text(string='Output Summary', readonly=True)
    validation_result = fields.Char(string='Validation Result', readonly=True)
    approval_status = fields.Selection([
        ('not_applicable', 'N/A'),
        ('pending_review', 'Pending User Review'),
        ('approved', 'User Confirmed'),
        ('overridden', 'Overridden'),
        ('rejected', 'Rejected'),
    ], string='Approval', readonly=True, default='not_applicable')
    duration_ms = fields.Integer(string='Duration (ms)', readonly=True, default=0)
    prompt_tokens = fields.Integer(string='Prompt Tokens', readonly=True, default=0)
    completion_tokens = fields.Integer(string='Completion Tokens', readonly=True, default=0)
    total_tokens = fields.Integer(string='Total Tokens', readonly=True, default=0)
    cost_estimate = fields.Float(string='Estimated Cost', digits=(12, 6), readonly=True, default=0.0)
    error_category = fields.Selection([
        ('none', 'None'),
        ('missing_credentials', 'Missing Credentials'),
        ('disabled_provider', 'Disabled Provider'),
        ('timeout', 'Timeout'),
        ('rate_limit', 'Rate Limit'),
        ('invalid_response', 'Invalid Response'),
        ('malformed_json', 'Malformed JSON'),
        ('unsupported_file', 'Unsupported File'),
        ('duplicate_submission', 'Duplicate Submission'),
        ('permission_denied', 'Permission Denied'),
        ('provider_outage', 'Provider Outage'),
        ('prompt_injection', 'Prompt Injection Blocked'),
        ('forbidden_tool', 'Forbidden Tool Blocked'),
        ('validation_error', 'Validation Error'),
    ], string='Error Category', readonly=True, default='none', index=True)
    error_message = fields.Text(string='Sanitized Error Detail', readonly=True)
    expires_at = fields.Datetime(string='Retention Expiry', readonly=True, index=True)

    _unique_company_idempotency = models.UniqueIndex(
        '(company_id, idempotency_key) WHERE idempotency_key IS NOT NULL',
        'Idempotency key must be unique per company.',
    )

    @api.model
    def _record_event(
        self,
        *,
        operation,
        status='success',
        analysis=None,
        company=None,
        user=None,
        provider_name=False,
        model_identifier=False,
        input_refs=False,
        output_summary=False,
        validation_result='ok',
        approval_status='not_applicable',
        duration_ms=0,
        prompt_tokens=0,
        completion_tokens=0,
        cost_estimate=0.0,
        error_category='none',
        error_message=False,
        trace_id=False,
        idempotency_key=False,
        retention_days=None,
    ):
        """Create an audit log record via controlled elevation after verifying company access."""
        target_company = company or (analysis.company_id if analysis else self.env.company)
        target_user = user or self.env.user
        if target_company.id not in target_user.company_ids.ids and not self.env.su:
            raise AccessError(_("User does not have access to company %s.", target_company.display_name))

        if idempotency_key:
            existing = self.sudo().search([
                ('company_id', '=', target_company.id),
                ('idempotency_key', '=', idempotency_key),
            ], limit=1)
            if existing:
                return existing

        if retention_days is None:
            raw_ret = self.env['ir.config_parameter'].sudo().get_param(
                'procurement_ai_agent.audit_retention_days', '90'
            )
            retention_days = int(raw_ret) if str(raw_ret).isdigit() else 90

        seq_name = self.env['ir.sequence'].sudo().next_by_code('procurement.ai.run.log') or _('New')
        now = fields.Datetime.now()
        safe_retention = max(int(retention_days or 90), 1)
        vals = {
            'name': seq_name,
            'trace_id': trace_id or str(uuid.uuid4()),
            'idempotency_key': idempotency_key or False,
            'analysis_id': analysis.id if analysis else False,
            'company_id': target_company.id,
            'user_id': target_user.id,
            'run_timestamp': now,
            'operation': operation,
            'provider_name': provider_name or 'deterministic',
            'model_identifier': model_identifier or 'deterministic-rule-v1',
            'status': status,
            'input_refs': (input_refs or '')[:500],
            'output_summary': (output_summary or '')[:4000],
            'validation_result': (validation_result or '')[:255],
            'approval_status': approval_status,
            'duration_ms': max(int(duration_ms or 0), 0),
            'prompt_tokens': max(int(prompt_tokens or 0), 0),
            'completion_tokens': max(int(completion_tokens or 0), 0),
            'total_tokens': max(int((prompt_tokens or 0) + (completion_tokens or 0)), 0),
            'cost_estimate': max(float(cost_estimate or 0.0), 0.0),
            'error_category': error_category or 'none',
            'error_message': (error_message or '')[:1000] if error_message else False,
            'expires_at': now + timedelta(days=safe_retention),
        }
        return self.sudo().create(vals)

    @api.model
    def _record_refusal(self, **kwargs):
        """Persist a refusal audit log in an independent cursor so it survives rollbacks."""
        company = kwargs.pop('company', None) or self.env.company
        user = kwargs.pop('user', None) or self.env.user
        analysis = kwargs.pop('analysis', None)
        analysis_id = analysis.id if analysis else False
        try:
            with self.env.registry.cursor() as cr:
                iso_env = self.env(cr=cr)
                iso_analysis = iso_env['procurement.ai.analysis'].browse(analysis_id) if analysis_id else None
                iso_env[self._name]._record_event(
                    analysis=iso_analysis,
                    company=iso_env['res.company'].browse(company.id),
                    user=iso_env['res.users'].browse(user.id),
                    **kwargs,
                )
        except Exception:
            # Never mask the original security exception if isolated logging fails (e.g. test savepoint)
            pass

    def write(self, vals):
        if not self.env.su:
            raise AccessError(_("Audit logs are immutable and cannot be modified."))
        return super().write(vals)

    def unlink(self):
        if not self.env.su and not self.env.context.get('procurement_ai_retention_purge'):
            raise AccessError(_("Audit logs are tamper-resistant and cannot be deleted by users."))
        return super().unlink()

    @api.model
    def _cron_purge_expired_logs(self):
        now = fields.Datetime.now()
        expired = self.sudo().search([('expires_at', '!=', False), ('expires_at', '<=', now)])
        if expired:
            expired.with_context(procurement_ai_retention_purge=True).unlink()
        return True
