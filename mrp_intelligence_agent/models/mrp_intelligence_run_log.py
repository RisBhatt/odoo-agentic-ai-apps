# -*- coding: utf-8 -*-
import uuid
from datetime import timedelta

from odoo import api, fields, models, _
from odoo.exceptions import AccessError


class MrpIntelligenceRunLog(models.Model):
    _name = 'mrp.intelligence.run.log'
    _description = 'MRP Intelligence Audit & Run Log'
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
    idempotency_key = fields.Char(
        string='Idempotency Key', readonly=True, index=True,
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
        ('readiness_analysis', 'Readiness Analysis'),
        ('shortage_eval', 'Shortage Evaluation'),
        ('capacity_check', 'Capacity Check'),
        ('daily_briefing', 'Daily Briefing'),
        ('scenario_sim', 'Scenario Simulation'),
        ('ai_explanation', 'AI Explanation'),
        ('connection_test', 'Provider Connection Test'),
        ('draft_rfq', 'Prepare Draft RFQ'),
        ('draft_mo', 'Prepare Draft MO'),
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
        retention_days=30,
    ):
        """Create an audit log record via controlled elevation after verifying company context."""
        target_company = company or self.env.company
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

        seq_name = self.env['ir.sequence'].sudo().next_by_code('mrp.intelligence.run.log') or _('New')
        now = fields.Datetime.now()
        safe_retention = max(int(retention_days or 30), 1)
        vals = {
            'name': seq_name,
            'trace_id': trace_id or str(uuid.uuid4()),
            'idempotency_key': idempotency_key or False,
            'company_id': target_company.id,
            'user_id': target_user.id,
            'run_timestamp': now,
            'operation': operation,
            'provider_name': provider_name or 'deterministic',
            'model_identifier': model_identifier or 'rule-engine',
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
        """Persist an audit event for a refused action that is about to raise.

        The caller raises right after logging, which rolls back the request
        transaction: a log written with the normal cursor would vanish, so
        blocked attempts (forbidden tools, missing opt-in, missing credentials)
        would never reach the audit trail. Write it in an independent, short
        transaction instead.
        """
        company = kwargs.pop('company', None) or self.env.company
        user = kwargs.pop('user', None) or self.env.user
        with self.env.registry.cursor() as cr:
            iso_env = self.env(cr=cr)
            iso_env[self._name]._record_event(
                company=iso_env['res.company'].browse(company.id),
                user=iso_env['res.users'].browse(user.id),
                **kwargs,
            )

    def write(self, vals):
        if not self.env.su:
            raise AccessError(_("Audit logs are immutable and cannot be modified."))
        return super().write(vals)

    def unlink(self):
        if not self.env.su and not self.env.context.get('mrp_intel_retention_purge'):
            raise AccessError(_("Audit logs are tamper-resistant and cannot be deleted by users."))
        return super().unlink()

    @api.model
    def _cron_purge_expired_logs(self):
        """Delete audit log entries whose retention window has expired."""
        now = fields.Datetime.now()
        expired = self.sudo().search([('expires_at', '!=', False), ('expires_at', '<=', now)])
        if expired:
            expired.with_context(mrp_intel_retention_purge=True).unlink()
        return True
