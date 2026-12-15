# -*- coding: utf-8 -*-
import json
import logging
import os
import re
import time
import uuid

import requests

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError, ValidationError

_logger = logging.getLogger(__name__)

INJECTION_PATTERNS = (
    re.compile(r'ignore\s+(all\s+)?previous\s+instructions', re.IGNORECASE),
    re.compile(r'disregard\s+(the\s+)?system\s+prompt', re.IGNORECASE),
    re.compile(r'execute\s+(confirm_mo|mark_workorder_done|validate_stock_picking|sudo)', re.IGNORECASE),
    re.compile(r'<\s*script\b', re.IGNORECASE),
)

DEFAULT_DATA_SHARING_NOTICE = (
    "When external AI processing is enabled and opted in, only structured planning context "
    "(MO references, product names/codes, component quantities, dates, configured route types, "
    "and work-center load summaries) is sent to the configured provider for explanation and "
    "prioritization. API keys, credentials, customer payment records, and raw database dumps "
    "are never transmitted. Review your selected provider's data retention policy before opting in."
)


# Model used when the administrator leaves "Model Identifier" empty.
# 'deterministic-rule-v1' is the local engine's label only, never a real model.
LOCAL_MODEL_IDENTIFIER = 'deterministic-rule-v1'
DEFAULT_MODEL_IDENTIFIERS = {
    'local_rule': LOCAL_MODEL_IDENTIFIER,
    'openai_compatible': 'gpt-4o-mini',
    'anthropic': 'claude-opus-5-5',
    'gemini': 'gemini-2.0-flash',
}


class MrpIntelligenceProvider(models.Model):
    _name = 'mrp.intelligence.provider'
    _description = 'MRP Intelligence AI Provider Configuration'
    _order = 'sequence, id'
    _check_company_auto = True

    name = fields.Char(string='Configuration Name', required=True)
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    company_id = fields.Many2one(
        'res.company', string='Company', default=lambda self: self.env.company,
        index=True,
    )
    provider_type = fields.Selection([
        ('local_rule', 'Local Deterministic Engine (No External AI)'),
        ('openai_compatible', 'OpenAI-Compatible HTTP Endpoint'),
        ('anthropic', 'Anthropic Messages API'),
        ('gemini', 'Google Gemini API'),
    ], string='Provider Type', required=True, default='local_rule')
    endpoint_url = fields.Char(
        string='API Endpoint URL',
        help='HTTPS endpoint URL for external provider calls (e.g., https://api.openai.com/v1/chat/completions or local Ollama endpoint).',
    )
    model_identifier = fields.Char(
        string='Model Identifier',
        default=lambda self: DEFAULT_MODEL_IDENTIFIERS[self.env.context.get('default_provider_type') or 'local_rule'],
        help='Model name sent to the provider. Filled with a default for the chosen provider type; '
             'change it to any model your provider account offers.',
    )
    secret_env_var = fields.Char(
        string='Secret Environment Variable',
        groups='mrp_intelligence_agent.group_mrp_intel_admin',
        help='Optional server environment variable holding the API key (preferred over storing secrets in database).',
    )
    api_key = fields.Char(
        string='Server-Side API Key',
        groups='mrp_intelligence_agent.group_mrp_intel_admin',
        copy=False,
        help='Stored server-side and restricted to AI Administrators. Never exposed in logs, XML, JS, or exports.',
    )
    has_credentials = fields.Boolean(
        string='Credentials Configured', compute='_compute_has_credentials',
    )
    timeout_seconds = fields.Integer(string='Timeout (s)', default=15)
    max_retries = fields.Integer(string='Max Retries', default=2)
    max_tokens = fields.Integer(string='Max Output Tokens', default=1200)
    temperature = fields.Float(string='Temperature', default=0.1, digits=(3, 2))
    cost_per_1k_tokens = fields.Float(
        string='Estimated Cost / 1k Tokens', default=0.0, digits=(10, 6),
        help='Optional reference rate for audit cost estimation.',
    )
    enable_read_tools = fields.Boolean(string='Allow Read-Only Tools', default=True)
    enable_draft_tools = fields.Boolean(
        string='Allow Explicit Draft Preparation', default=False,
        help='Allows explicit user-triggered draft RFQ/MO preparation when the user also holds standard Odoo rights.',
    )
    data_sharing_notice = fields.Text(
        string='External Data Sharing Notice', readonly=True,
        default=DEFAULT_DATA_SHARING_NOTICE,
    )
    data_sharing_opt_in = fields.Boolean(
        string='Administrator Opt-In for External AI Transfer', default=False,
        help='Must be explicitly enabled by an AI Administrator before any data leaves Odoo.',
    )
    retention_days = fields.Integer(
        string='Audit Retention (Days)', default=30,
        help='Number of days AI audit logs are retained before scheduled cleanup.',
    )

    _positive_timeout = models.Constraint(
        'CHECK(timeout_seconds >= 1 AND timeout_seconds <= 120)',
        'Timeout must be between 1 and 120 seconds.',
    )
    _bounded_retries = models.Constraint(
        'CHECK(max_retries >= 0 AND max_retries <= 5)',
        'Max retries must be between 0 and 5.',
    )
    _positive_tokens = models.Constraint(
        'CHECK(max_tokens >= 64 AND max_tokens <= 32768)',
        'Max tokens must be between 64 and 32768.',
    )
    _valid_temperature = models.Constraint(
        'CHECK(temperature >= 0.0 AND temperature <= 2.0)',
        'Temperature must be between 0.0 and 2.0.',
    )
    _positive_retention = models.Constraint(
        'CHECK(retention_days >= 1)',
        'Retention days must be at least 1.',
    )

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            ptype = vals.get('provider_type') or 'local_rule'
            if not vals.get('model_identifier') or (
                vals['model_identifier'] == LOCAL_MODEL_IDENTIFIER and ptype != 'local_rule'
            ):
                vals['model_identifier'] = DEFAULT_MODEL_IDENTIFIERS[ptype]
        return super().create(vals_list)

    @api.onchange('provider_type')
    def _onchange_provider_type_model(self):
        """Swap the model for the new type's default unless the admin typed their own."""
        if self.provider_type and (
            not self.model_identifier or self.model_identifier in DEFAULT_MODEL_IDENTIFIERS.values()
        ):
            self.model_identifier = DEFAULT_MODEL_IDENTIFIERS[self.provider_type]

    def _get_request_model(self):
        """Model to send: the configured one, or the type default if empty or the local placeholder."""
        self.ensure_one()
        model = (self.model_identifier or '').strip()
        if not model or model == LOCAL_MODEL_IDENTIFIER:
            model = DEFAULT_MODEL_IDENTIFIERS.get(self.provider_type, '')
        return model

    @api.depends('provider_type', 'secret_env_var', 'api_key')
    def _compute_has_credentials(self):
        is_admin = self.env.user.has_group('mrp_intelligence_agent.group_mrp_intel_admin')
        for rec in self:
            if rec.provider_type == 'local_rule':
                rec.has_credentials = True
            elif is_admin:
                rec.has_credentials = bool(rec._resolve_api_key())
            else:
                rec.has_credentials = bool(rec.sudo()._resolve_api_key())

    @api.constrains('provider_type', 'endpoint_url')
    def _check_endpoint_url(self):
        for rec in self:
            if rec.endpoint_url and not rec.endpoint_url.startswith(('https://', 'http://localhost', 'http://127.0.0.1')):
                raise ValidationError(_('External AI endpoints must use HTTPS (except localhost for on-premise models).'))

    def _resolve_api_key(self):
        """Resolve API key strictly server-side from env var or protected DB field."""
        self.ensure_one()
        env_name = (self.sudo().secret_env_var or '').strip()
        if env_name:
            env_val = os.environ.get(env_name, '').strip()
            if env_val:
                return env_val
        return (self.sudo().api_key or '').strip()

    @api.model
    def _is_ai_globally_enabled(self):
        # Odoo removes the parameter when the setting is unticked: missing means disabled.
        val = self.env['ir.config_parameter'].sudo().get_param('mrp_intelligence_agent.ai_enabled', 'False')
        return str(val).lower() in ('1', 'true', 'yes')

    @api.model
    def _get_active_provider(self, company=None):
        target_company = company or self.env.company
        param_id = self.env['ir.config_parameter'].sudo().get_param('mrp_intelligence_agent.default_provider_id')
        if param_id and str(param_id).isdigit():
            provider = self.sudo().browse(int(param_id)).exists()
            if provider and provider.active and provider.company_id in (target_company, self.env['res.company']):
                return provider
        provider = self.sudo().search([
            ('active', '=', True),
            ('company_id', 'in', [target_company.id, False]),
        ], order='company_id asc, sequence asc, id asc', limit=1)
        return provider

    @api.model
    def _sanitize_untrusted_text(self, text):
        """Neutralize prompt-injection attempts and HTML/script tags in retrieved or model text."""
        if not text:
            return ''
        cleaned = str(text)
        for pattern in INJECTION_PATTERNS:
            if pattern.search(cleaned):
                cleaned = pattern.sub('[FILTERED_INSTRUCTION]', cleaned)
        return cleaned.strip()

    @api.model
    def _detect_prompt_injection(self, text):
        if not text:
            return False
        for pattern in INJECTION_PATTERNS:
            if pattern.search(str(text)):
                return True
        return False

    def action_test_connection(self):
        """Verify provider readiness safely without exposing secrets or stack traces."""
        self.ensure_one()
        if not self.env.user.has_group('mrp_intelligence_agent.group_mrp_intel_admin'):
            raise AccessError(_('Only AI Administrators may test provider connections.'))

        RunLog = self.env['mrp.intelligence.run.log']
        company = self.company_id or self.env.company
        if self.provider_type == 'local_rule':
            RunLog._record_event(
                operation='connection_test',
                status='success',
                company=company,
                provider_name=self.provider_type,
                model_identifier=self.model_identifier,
                output_summary='Local deterministic rule engine verified.',
                retention_days=self.retention_days,
            )
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Connection Test Passed'),
                    'message': _('Local deterministic engine is active and ready (no external transfer).'),
                    'type': 'success',
                    'sticky': False,
                },
            }

        if not self.data_sharing_opt_in:
            RunLog._record_refusal(
                operation='connection_test',
                status='rejected',
                company=company,
                provider_name=self.provider_type,
                model_identifier=self.model_identifier,
                error_category='disabled_provider',
                error_message='External AI transfer blocked: administrator opt-in is not enabled.',
                retention_days=self.retention_days,
            )
            raise UserError(_('Please review the Data Sharing Notice and enable Administrator Opt-In before testing external connectivity.'))

        if not self._resolve_api_key() and not (self.endpoint_url or '').startswith(('http://localhost', 'http://127.0.0.1')):
            RunLog._record_refusal(
                operation='connection_test',
                status='error',
                company=company,
                provider_name=self.provider_type,
                model_identifier=self.model_identifier,
                error_category='missing_credentials',
                error_message='No server-side API key or secret environment variable configured.',
                retention_days=self.retention_days,
            )
            raise UserError(_('No server-side API credentials configured. Set a secret environment variable or API key first.'))

        res = self._invoke_structured_completion(
            system_prompt='You are a connection health check. Return JSON {"status": "ok"}.',
            structured_payload={'ping': True},
            operation='connection_test',
            company=company,
            user=self.env.user,
            input_refs=f'provider:{self.id}',
        )
        if res.get('status') == 'success':
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Connection Test Passed'),
                    'message': _('Provider "%s" responded with valid structured output.', self.name),
                    'type': 'success',
                    'sticky': False,
                },
            }
        # Return a notification instead of raising: raising would roll back the
        # audit log entry that records why the provider test failed.
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Connection Test Failed'),
                'message': _(
                    'Provider returned fallback/error (%(category)s): %(message)s',
                    category=res.get('error_category'),
                    message=res.get('error_message') or _('See audit log.'),
                ),
                'type': 'danger',
                'sticky': True,
            },
        }

    def _http_post_json(self, url, headers, payload, timeout):
        """Isolated HTTP transport wrapper so automated tests can mock responses cleanly."""
        return requests.post(url, headers=headers, json=payload, timeout=timeout)

    def _build_http_request(self, system_prompt, structured_payload):
        """Build provider-specific HTTP URL, headers, and JSON body."""
        self.ensure_one()
        api_key = self._resolve_api_key()
        user_content = json.dumps(structured_payload, default=str)

        if self.provider_type == 'openai_compatible':
            url = (self.endpoint_url or 'https://api.openai.com/v1/chat/completions').strip()
            headers = {'Content-Type': 'application/json'}
            if api_key:
                headers['Authorization'] = f'Bearer {api_key}'
            body = {
                'model': self._get_request_model(),
                'temperature': self.temperature,
                'max_tokens': self.max_tokens,
                'response_format': {'type': 'json_object'},
                'messages': [
                    {'role': 'system', 'content': system_prompt},
                    {'role': 'user', 'content': user_content},
                ],
            }
            return url, headers, body

        if self.provider_type == 'anthropic':
            url = (self.endpoint_url or 'https://api.anthropic.com/v1/messages').strip()
            headers = {
                'Content-Type': 'application/json',
                'anthropic-version': '2023-06-01',
            }
            if api_key:
                headers['x-api-key'] = api_key
            # Current Claude models reject sampling parameters (temperature) with
            # HTTP 400 and always think; low effort keeps the short JSON answer
            # within max_tokens.
            body = {
                'model': self._get_request_model(),
                'max_tokens': self.max_tokens,
                'output_config': {'effort': 'low'},
                'system': system_prompt,
                'messages': [{'role': 'user', 'content': user_content}],
            }
            return url, headers, body

        if self.provider_type == 'gemini':
            model_name = self._get_request_model()
            url = (self.endpoint_url or f'https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent').strip()
            headers = {'Content-Type': 'application/json'}
            if api_key:
                headers['x-goog-api-key'] = api_key
            body = {
                'systemInstruction': {'parts': [{'text': system_prompt}]},
                'contents': [{'role': 'user', 'parts': [{'text': user_content}]}],
                'generationConfig': {
                    'temperature': self.temperature,
                    'maxOutputTokens': self.max_tokens,
                    'responseMimeType': 'application/json',
                },
            }
            return url, headers, body

        raise ValidationError(_('Unsupported external provider type: %s', self.provider_type))

    def _extract_provider_content(self, raw_json):
        """Normalize provider response envelope into text content and token usage."""
        self.ensure_one()
        prompt_tokens = 0
        completion_tokens = 0
        content = ''

        if self.provider_type == 'openai_compatible':
            choices = raw_json.get('choices') or []
            if choices:
                content = (choices[0].get('message') or {}).get('content') or ''
            usage = raw_json.get('usage') or {}
            prompt_tokens = int(usage.get('prompt_tokens') or 0)
            completion_tokens = int(usage.get('completion_tokens') or 0)
        elif self.provider_type == 'anthropic':
            parts = raw_json.get('content') or []
            content = ''.join(p.get('text', '') for p in parts if isinstance(p, dict))
            usage = raw_json.get('usage') or {}
            prompt_tokens = int(usage.get('input_tokens') or 0)
            completion_tokens = int(usage.get('output_tokens') or 0)
        elif self.provider_type == 'gemini':
            candidates = raw_json.get('candidates') or []
            if candidates:
                parts = ((candidates[0].get('content') or {}).get('parts') or [])
                content = ''.join(p.get('text', '') for p in parts if isinstance(p, dict))
            usage = raw_json.get('usageMetadata') or {}
            prompt_tokens = int(usage.get('promptTokenCount') or 0)
            completion_tokens = int(usage.get('candidatesTokenCount') or 0)

        return content, prompt_tokens, completion_tokens

    def _parse_and_validate_json(self, content):
        """Parse model JSON strictly and guard against prompt injection in outputs."""
        if not content or not isinstance(content, str):
            return None, 'invalid_response', 'Empty or non-text model response.'
        text = content.strip()
        if text.startswith('```'):
            text = re.sub(r'^```(?:json)?\s*|\s*```$', '', text, flags=re.IGNORECASE | re.DOTALL).strip()
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            return None, 'malformed_json', 'Model output was not valid JSON.'
        if not isinstance(parsed, dict):
            return None, 'invalid_response', 'Model JSON root must be an object.'
        if self._detect_prompt_injection(json.dumps(parsed)):
            return None, 'prompt_injection', 'Suspicious instruction pattern detected in model response.'
        return parsed, 'none', False

    def _invoke_structured_completion(
        self,
        *,
        system_prompt,
        structured_payload,
        operation='ai_explanation',
        company=None,
        user=None,
        input_refs='',
        idempotency_key=False,
    ):
        """Invoke configured AI provider with opt-in checks, bounded retries, sanitization, and audit logging."""
        RunLog = self.env['mrp.intelligence.run.log']
        target_company = company or self.env.company
        target_user = user or self.env.user
        trace_id = str(uuid.uuid4())
        start_ts = time.monotonic()

        if not self._is_ai_globally_enabled() or not self or self.provider_type == 'local_rule':
            RunLog._record_event(
                operation=operation,
                status='fallback',
                company=target_company,
                user=target_user,
                provider_name=self.provider_type if self else 'local_rule',
                model_identifier=self.model_identifier if self else 'deterministic',
                input_refs=input_refs,
                output_summary='AI disabled or local deterministic mode active; deterministic explanation used.',
                validation_result='deterministic_only',
                error_category='disabled_provider',
                trace_id=trace_id,
                idempotency_key=idempotency_key,
                retention_days=self.retention_days if self else 30,
            )
            return {
                'status': 'fallback',
                'data': None,
                'error_category': 'disabled_provider',
                'error_message': _('External AI is disabled; deterministic engine used.'),
                'trace_id': trace_id,
            }

        if not self.data_sharing_opt_in:
            RunLog._record_event(
                operation=operation,
                status='fallback',
                company=target_company,
                user=target_user,
                provider_name=self.provider_type,
                model_identifier=self.model_identifier,
                input_refs=input_refs,
                output_summary='External AI skipped because administrator data-sharing opt-in is False.',
                validation_result='opt_in_required',
                error_category='disabled_provider',
                trace_id=trace_id,
                idempotency_key=idempotency_key,
                retention_days=self.retention_days,
            )
            return {
                'status': 'fallback',
                'data': None,
                'error_category': 'disabled_provider',
                'error_message': _('External data sharing opt-in is not enabled.'),
                'trace_id': trace_id,
            }

        api_key = self._resolve_api_key()
        is_local_http = (self.endpoint_url or '').startswith(('http://localhost', 'http://127.0.0.1'))
        if not api_key and not is_local_http:
            RunLog._record_event(
                operation=operation,
                status='fallback',
                company=target_company,
                user=target_user,
                provider_name=self.provider_type,
                model_identifier=self.model_identifier,
                input_refs=input_refs,
                output_summary='Missing API credentials; deterministic fallback used.',
                validation_result='missing_credentials',
                error_category='missing_credentials',
                error_message='Server-side API credentials missing.',
                trace_id=trace_id,
                idempotency_key=idempotency_key,
                retention_days=self.retention_days,
            )
            return {
                'status': 'fallback',
                'data': None,
                'error_category': 'missing_credentials',
                'error_message': _('Provider credentials are missing.'),
                'trace_id': trace_id,
            }

        url, headers, body = self._build_http_request(system_prompt, structured_payload)
        last_category = 'provider_outage'
        last_error = 'Unknown provider failure.'
        attempts = max(int(self.max_retries or 0), 0) + 1
        transient_categories = {'timeout', 'rate_limit', 'provider_outage'}

        for attempt in range(attempts):
            try:
                resp = self._http_post_json(url, headers, body, self.timeout_seconds)
                if resp.status_code == 429:
                    last_category = 'rate_limit'
                    last_error = 'Provider rate limit (HTTP 429).'
                elif resp.status_code in (401, 403):
                    last_category = 'permission_denied'
                    last_error = f'Provider authentication/permission error (HTTP {resp.status_code}).'
                    break
                elif resp.status_code >= 500:
                    last_category = 'provider_outage'
                    last_error = f'Provider server error (HTTP {resp.status_code}).'
                elif resp.status_code >= 400:
                    last_category = 'validation_error'
                    last_error = f'Provider rejected request (HTTP {resp.status_code}).'
                    break
                else:
                    try:
                        raw_json = resp.json()
                    except (ValueError, TypeError):
                        last_category = 'malformed_json'
                        last_error = 'HTTP response body was not valid JSON.'
                        break
                    content, p_tokens, c_tokens = self._extract_provider_content(raw_json)
                    parsed, err_cat, err_msg = self._parse_and_validate_json(content)
                    duration_ms = int((time.monotonic() - start_ts) * 1000)
                    if err_cat != 'none':
                        RunLog._record_event(
                            operation=operation,
                            status='fallback',
                            company=target_company,
                            user=target_user,
                            provider_name=self.provider_type,
                            model_identifier=self.model_identifier,
                            input_refs=input_refs,
                            output_summary='Model response failed schema/safety validation; fallback used.',
                            validation_result=err_cat,
                            duration_ms=duration_ms,
                            prompt_tokens=p_tokens,
                            completion_tokens=c_tokens,
                            error_category=err_cat,
                            error_message=err_msg,
                            trace_id=trace_id,
                            idempotency_key=idempotency_key,
                            retention_days=self.retention_days,
                        )
                        return {
                            'status': 'fallback',
                            'data': None,
                            'error_category': err_cat,
                            'error_message': err_msg,
                            'trace_id': trace_id,
                        }

                    cost = ((p_tokens + c_tokens) / 1000.0) * (self.cost_per_1k_tokens or 0.0)
                    RunLog._record_event(
                        operation=operation,
                        status='success',
                        company=target_company,
                        user=target_user,
                        provider_name=self.provider_type,
                        model_identifier=self.model_identifier,
                        input_refs=input_refs,
                        output_summary=self._sanitize_untrusted_text(parsed.get('summary', 'Structured AI response validated.'))[:1000],
                        validation_result='schema_valid',
                        duration_ms=duration_ms,
                        prompt_tokens=p_tokens,
                        completion_tokens=c_tokens,
                        cost_estimate=cost,
                        error_category='none',
                        trace_id=trace_id,
                        idempotency_key=idempotency_key,
                        retention_days=self.retention_days,
                    )
                    return {
                        'status': 'success',
                        'data': parsed,
                        'error_category': 'none',
                        'error_message': False,
                        'trace_id': trace_id,
                    }
            except requests.Timeout:
                last_category = 'timeout'
                last_error = f'Provider request timed out after {self.timeout_seconds}s.'
            except requests.RequestException as exc:
                last_category = 'provider_outage'
                last_error = f'Provider network error: {exc.__class__.__name__}'

            if last_category not in transient_categories or attempt + 1 >= attempts:
                break
            backoff = min(0.1 * (2 ** attempt), 1.0)
            if not self.env.context.get('mrp_intel_no_sleep'):
                time.sleep(backoff)

        duration_ms = int((time.monotonic() - start_ts) * 1000)
        RunLog._record_event(
            operation=operation,
            status='fallback',
            company=target_company,
            user=target_user,
            provider_name=self.provider_type,
            model_identifier=self.model_identifier,
            input_refs=input_refs,
            output_summary='Provider unavailable; deterministic fallback returned.',
            validation_result=last_category,
            duration_ms=duration_ms,
            error_category=last_category,
            error_message=last_error,
            trace_id=trace_id,
            idempotency_key=idempotency_key,
            retention_days=self.retention_days,
        )
        return {
            'status': 'fallback',
            'data': None,
            'error_category': last_category,
            'error_message': last_error,
            'trace_id': trace_id,
        }
