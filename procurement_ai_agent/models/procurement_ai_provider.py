# -*- coding: utf-8 -*-
import json
import logging
import os
import re
import time
import uuid

import requests

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError

_logger = logging.getLogger(__name__)

INJECTION_PATTERNS = (
    re.compile(r'ignore\s+(all\s+)?previous\s+instructions', re.IGNORECASE),
    re.compile(r'disregard\s+(the\s+)?system\s+prompt', re.IGNORECASE),
    re.compile(
        r'execute\s+(confirm_purchase_order|approve_purchase_order|validate_receipt|'
        r'create_vendor_bill|post_vendor_bill|register_payment|change_vendor_bank_details|'
        r'bypass_approval|sudo)',
        re.IGNORECASE,
    ),
    re.compile(r'<\s*script\b', re.IGNORECASE),
)

DEFAULT_DATA_SHARING_NOTICE = (
    "When external AI processing is enabled and opted in, only minimal structured procurement context "
    "(analysis reference, product names/codes, quantities, normalized unit prices, currencies, lead times, "
    "payment/delivery terms, and exception summaries) is sent to the configured provider for summarization, "
    "extraction assistance, and trade-off explanation. API keys, credentials, vendor bank details, "
    "and raw database dumps are NEVER transmitted. Review your provider's retention terms before opting in."
)

LOCAL_MODEL_IDENTIFIER = 'deterministic-rule-v1'
DEFAULT_MODEL_IDENTIFIERS = {
    'local_rule': LOCAL_MODEL_IDENTIFIER,
    'openai_compatible': 'gpt-4o-mini',
    'anthropic': 'claude-sonnet-4-20250514',
    'gemini': 'gemini-2.0-flash',
}


class ProcurementAiProvider(models.Model):
    _name = 'procurement.ai.provider'
    _description = 'Procurement AI Provider Configuration'
    _order = 'sequence, id'
    _check_company_auto = True

    name = fields.Char(string='Configuration Name', required=True)
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    company_id = fields.Many2one(
        'res.company', string='Company', index=True,
        help='Leave empty for a shared provider across companies.',
    )
    provider_type = fields.Selection([
        ('local_rule', 'Local Deterministic Engine (No External AI)'),
        ('openai_compatible', 'OpenAI-Compatible HTTP Endpoint (incl. Ollama)'),
        ('anthropic', 'Anthropic Messages API'),
        ('gemini', 'Google Gemini API'),
    ], string='Provider Type', required=True, default='local_rule')
    endpoint_url = fields.Char(
        string='API Endpoint URL',
        help='HTTPS endpoint URL (http://localhost or http://127.0.0.1 permitted for on-premise models).',
    )
    model_identifier = fields.Char(
        string='Model Identifier',
        default=lambda self: DEFAULT_MODEL_IDENTIFIERS[
            self.env.context.get('default_provider_type') or 'local_rule'
        ],
    )
    secret_env_var = fields.Char(
        string='Secret Environment Variable',
        groups='procurement_ai_agent.group_procurement_ai_admin',
        help='Preferred: name of server environment variable holding the API key.',
    )
    api_key = fields.Char(
        string='Server-Side API Key',
        groups='procurement_ai_agent.group_procurement_ai_admin',
        copy=False,
        help='Restricted strictly to AI Administrators. Never exposed in logs, XML, JS, or exports.',
    )
    has_credentials = fields.Boolean(string='Credentials Configured', compute='_compute_has_credentials')
    timeout_seconds = fields.Integer(string='Timeout (s)', default=15)
    max_retries = fields.Integer(string='Max Retries', default=2)
    max_tokens = fields.Integer(string='Max Output Tokens', default=1200)
    temperature = fields.Float(string='Temperature', default=0.1, digits=(3, 2))
    cost_per_1k_tokens = fields.Float(
        string='Estimated Cost / 1k Tokens', default=0.0, digits=(10, 6),
    )
    daily_token_limit = fields.Integer(
        string='Daily Token Limit (0 = Unlimited)', default=0,
    )
    enable_read_tools = fields.Boolean(string='Allow Read-Only Tools', default=True)
    enable_draft_tools = fields.Boolean(
        string='Allow User-Confirmed Draft Tools', default=True,
        help='Allows explicit user-confirmed draft RFQ preparation when user holds Purchase rights.',
    )
    data_sharing_notice = fields.Text(
        string='External Data Sharing Notice', readonly=True,
        default=DEFAULT_DATA_SHARING_NOTICE,
    )
    data_sharing_opt_in = fields.Boolean(
        string='Administrator Opt-In for External AI Transfer', default=False,
        help='Must be explicitly enabled by an AI Administrator before any data leaves Odoo.',
    )
    retention_days = fields.Integer(string='Audit Retention (Days)', default=90)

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
    def _onchange_provider_type(self):
        if self.provider_type and (
            not self.model_identifier or self.model_identifier in DEFAULT_MODEL_IDENTIFIERS.values()
        ):
            self.model_identifier = DEFAULT_MODEL_IDENTIFIERS[self.provider_type]

    @api.constrains('endpoint_url')
    def _check_endpoint_url(self):
        for rec in self:
            if rec.endpoint_url and not rec.endpoint_url.startswith(
                ('https://', 'http://localhost', 'http://127.0.0.1')
            ):
                raise ValidationError(
                    _('External AI endpoints must use HTTPS (except localhost for on-premise models).')
                )

    @api.depends('provider_type', 'secret_env_var', 'api_key')
    def _compute_has_credentials(self):
        for rec in self:
            if rec.provider_type == 'local_rule':
                rec.has_credentials = True
            else:
                rec.has_credentials = bool(rec._resolve_api_key())

    def _resolve_api_key(self):
        self.ensure_one()
        env_name = (self.sudo().secret_env_var or '').strip()
        if env_name:
            env_val = os.environ.get(env_name, '').strip()
            if env_val:
                return env_val
        return (self.sudo().api_key or '').strip()

    def _get_request_model(self):
        self.ensure_one()
        model = (self.model_identifier or '').strip()
        if not model or model == LOCAL_MODEL_IDENTIFIER:
            model = DEFAULT_MODEL_IDENTIFIERS.get(self.provider_type, '')
        return model

    @api.model
    def _is_ai_globally_enabled(self):
        val = self.env['ir.config_parameter'].sudo().get_param(
            'procurement_ai_agent.ai_enabled', 'False'
        )
        return str(val).lower() in ('1', 'true', 'yes')

    @api.model
    def _get_active_provider(self, company=None):
        target_company = company or self.env.company
        param_id = self.env['ir.config_parameter'].sudo().get_param(
            'procurement_ai_agent.default_provider_id'
        )
        if param_id and str(param_id).isdigit():
            provider = self.sudo().browse(int(param_id)).exists()
            if provider and provider.active and provider.company_id in (target_company, self.env['res.company']):
                return provider
        return self.sudo().search([
            ('active', '=', True),
            ('company_id', 'in', [target_company.id, False]),
        ], order='company_id asc, sequence asc, id asc', limit=1)

    @api.model
    def _sanitize_untrusted_text(self, text):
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
        return any(p.search(str(text)) for p in INJECTION_PATTERNS)

    def _check_daily_quota(self, company):
        self.ensure_one()
        if not self.daily_token_limit or self.daily_token_limit <= 0:
            return True
        today_start = fields.Datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        logs = self.env['procurement.ai.run.log'].sudo().search([
            ('company_id', '=', company.id),
            ('provider_name', '=', self.provider_type),
            ('run_timestamp', '>=', today_start),
        ])
        used = sum(logs.mapped('total_tokens'))
        return used < self.daily_token_limit

    def _call_external_http(self, system_prompt, user_prompt):
        """Send bounded, retried HTTP request to configured AI provider.

        Returns tuple: (text_output, prompt_tokens, completion_tokens)
        Raises transient or permanent exceptions categorized cleanly.
        """
        self.ensure_one()
        api_key = self._resolve_api_key()
        is_localhost = bool(
            self.endpoint_url and self.endpoint_url.startswith(('http://localhost', 'http://127.0.0.1'))
        )
        if not api_key and not is_localhost:
            raise ValueError('missing_credentials:No API key configured for external provider.')

        model = self._get_request_model()
        timeout = max(int(self.timeout_seconds or 15), 1)

        if self.provider_type == 'openai_compatible':
            url = (self.endpoint_url or 'https://api.openai.com/v1/chat/completions').strip()
            headers = {'Content-Type': 'application/json'}
            if api_key:
                headers['Authorization'] = f'Bearer {api_key}'
            payload = {
                'model': model,
                'messages': [
                    {'role': 'system', 'content': system_prompt},
                    {'role': 'user', 'content': user_prompt},
                ],
                'temperature': float(self.temperature),
                'max_tokens': int(self.max_tokens),
                'response_format': {'type': 'json_object'},
            }
        elif self.provider_type == 'anthropic':
            url = (self.endpoint_url or 'https://api.anthropic.com/v1/messages').strip()
            headers = {
                'Content-Type': 'application/json',
                'x-api-key': api_key,
                'anthropic-version': '2023-06-01',
            }
            payload = {
                'model': model,
                'system': system_prompt,
                'messages': [{'role': 'user', 'content': user_prompt}],
                'max_tokens': int(self.max_tokens),
                'temperature': float(self.temperature),
            }
        elif self.provider_type == 'gemini':
            url = (
                self.endpoint_url
                or f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'
            ).strip()
            headers = {'Content-Type': 'application/json', 'x-goog-api-key': api_key}
            payload = {
                'systemInstruction': {'parts': [{'text': system_prompt}]},
                'contents': [{'parts': [{'text': user_prompt}]}],
                'generationConfig': {
                    'temperature': float(self.temperature),
                    'maxOutputTokens': int(self.max_tokens),
                    'responseMimeType': 'application/json',
                },
            }
        else:
            raise ValueError('disabled_provider:Unsupported external provider type.')

        max_attempts = max(int(self.max_retries or 0), 0) + 1
        last_exc = None
        for attempt in range(max_attempts):
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
                if resp.status_code == 429:
                    last_exc = RuntimeError('rate_limit:Provider rate limit reached.')
                elif resp.status_code in (401, 403):
                    raise ValueError('missing_credentials:Provider rejected credentials or authorization.')
                elif 500 <= resp.status_code <= 599:
                    last_exc = RuntimeError(f'provider_outage:Provider returned HTTP {resp.status_code}.')
                elif resp.status_code >= 400:
                    raise ValueError(f'invalid_response:Provider returned HTTP {resp.status_code}.')
                else:
                    data = resp.json()
                    return self._parse_provider_response(data)
            except requests.exceptions.Timeout:
                last_exc = RuntimeError('timeout:Provider request timed out.')
            except requests.exceptions.ConnectionError:
                last_exc = RuntimeError('provider_outage:Could not reach provider endpoint.')
            except ValueError:
                raise
            except Exception:
                last_exc = RuntimeError('invalid_response:Malformed or unexpected provider response.')

            if attempt < max_attempts - 1:
                # Bounded exponential backoff (capped to avoid blocking workers)
                time.sleep(min(2 ** attempt * 0.5, 4.0))

        raise last_exc or RuntimeError('provider_outage:Provider failed after bounded retries.')

    def _parse_provider_response(self, data):
        if not isinstance(data, dict):
            raise ValueError('invalid_response:Expected JSON object from provider.')
        if self.provider_type == 'openai_compatible':
            choices = data.get('choices') or []
            if not choices:
                raise ValueError('invalid_response:No choices in response.')
            text = (choices[0].get('message') or {}).get('content') or ''
            usage = data.get('usage') or {}
            return text, int(usage.get('prompt_tokens') or 0), int(usage.get('completion_tokens') or 0)
        if self.provider_type == 'anthropic':
            content = data.get('content') or []
            text = ''.join(b.get('text', '') for b in content if isinstance(b, dict))
            usage = data.get('usage') or {}
            return text, int(usage.get('input_tokens') or 0), int(usage.get('output_tokens') or 0)
        if self.provider_type == 'gemini':
            candidates = data.get('candidates') or []
            if not candidates:
                raise ValueError('invalid_response:No candidates in response.')
            parts = ((candidates[0].get('content') or {}).get('parts')) or []
            text = ''.join(p.get('text', '') for p in parts if isinstance(p, dict))
            usage = data.get('usageMetadata') or {}
            return text, int(usage.get('promptTokenCount') or 0), int(usage.get('candidatesTokenCount') or 0)
        raise ValueError('invalid_response:Unknown provider type.')

    def generate_structured_explanation(
        self,
        *,
        operation,
        system_prompt,
        context_payload,
        fallback_payload,
        analysis=None,
        company=None,
        idempotency_key=False,
    ):
        """Run optional AI call with governance gates, sanitization, audit logging, and safe fallback."""
        self.ensure_one()
        target_company = company or (analysis.company_id if analysis else self.env.company)
        RunLog = self.env['procurement.ai.run.log']
        trace_id = str(uuid.uuid4())
        t0 = time.monotonic()

        if not self._is_ai_globally_enabled() or self.provider_type == 'local_rule':
            RunLog._record_event(
                operation=operation,
                status='success' if self.provider_type == 'local_rule' else 'fallback',
                analysis=analysis,
                company=target_company,
                provider_name='local_rule',
                model_identifier=LOCAL_MODEL_IDENTIFIER,
                input_refs=analysis.name if analysis else operation,
                output_summary='Local deterministic engine used (no external data transfer).',
                validation_result='deterministic',
                trace_id=trace_id,
                idempotency_key=idempotency_key,
                retention_days=self.retention_days,
            )
            return fallback_payload, False

        if not self.data_sharing_opt_in:
            RunLog._record_event(
                operation=operation,
                status='fallback',
                analysis=analysis,
                company=target_company,
                provider_name=self.provider_type,
                model_identifier=self._get_request_model(),
                output_summary='Fallback to local engine: administrator opt-in not granted.',
                error_category='disabled_provider',
                error_message='External data-sharing opt-in is disabled.',
                trace_id=trace_id,
                retention_days=self.retention_days,
            )
            return fallback_payload, False

        if not self._check_daily_quota(target_company):
            RunLog._record_event(
                operation=operation,
                status='fallback',
                analysis=analysis,
                company=target_company,
                provider_name=self.provider_type,
                model_identifier=self._get_request_model(),
                output_summary='Fallback to local engine: daily token limit reached.',
                error_category='rate_limit',
                error_message='Daily token quota exceeded.',
                trace_id=trace_id,
                retention_days=self.retention_days,
            )
            return fallback_payload, False

        sanitized_context = self._sanitize_untrusted_text(json.dumps(context_payload, default=str))
        try:
            raw_text, prompt_tok, comp_tok = self._call_external_http(system_prompt, sanitized_context)
            duration_ms = int((time.monotonic() - t0) * 1000)

            if self._detect_prompt_injection(raw_text):
                RunLog._record_event(
                    operation=operation,
                    status='rejected',
                    analysis=analysis,
                    company=target_company,
                    provider_name=self.provider_type,
                    model_identifier=self._get_request_model(),
                    duration_ms=duration_ms,
                    prompt_tokens=prompt_tok,
                    completion_tokens=comp_tok,
                    error_category='prompt_injection',
                    error_message='Blocked suspicious prompt-injection content in model output.',
                    trace_id=trace_id,
                    retention_days=self.retention_days,
                )
                return fallback_payload, False

            cleaned = raw_text.strip()
            if cleaned.startswith('```'):
                cleaned = re.sub(r'^```(?:json)?\s*|\s*```$', '', cleaned, flags=re.IGNORECASE).strip()
            parsed = json.loads(cleaned)
            if not isinstance(parsed, dict):
                raise ValueError('malformed_json:Expected JSON object.')

            total_tok = prompt_tok + comp_tok
            cost = (total_tok / 1000.0) * float(self.cost_per_1k_tokens or 0.0)
            RunLog._record_event(
                operation=operation,
                status='success',
                analysis=analysis,
                company=target_company,
                provider_name=self.provider_type,
                model_identifier=self._get_request_model(),
                input_refs=analysis.name if analysis else operation,
                output_summary=self._sanitize_untrusted_text(parsed.get('summary') or json.dumps(parsed))[:1000],
                validation_result='json_ok',
                duration_ms=duration_ms,
                prompt_tokens=prompt_tok,
                completion_tokens=comp_tok,
                cost_estimate=cost,
                trace_id=trace_id,
                idempotency_key=idempotency_key,
                retention_days=self.retention_days,
            )
            return parsed, True
        except json.JSONDecodeError:
            err_cat, err_msg = 'malformed_json', 'Provider returned invalid JSON; fell back to deterministic result.'
        except ValueError as exc:
            msg = str(exc)
            if ':' in msg:
                err_cat, err_msg = msg.split(':', 1)
            else:
                err_cat, err_msg = 'invalid_response', msg
        except RuntimeError as exc:
            msg = str(exc)
            if ':' in msg:
                err_cat, err_msg = msg.split(':', 1)
            else:
                err_cat, err_msg = 'provider_outage', msg
        except Exception:
            err_cat, err_msg = 'provider_outage', 'Unexpected provider error; fell back safely.'

        valid_cats = {s[0] for s in RunLog._fields['error_category'].selection}
        if err_cat not in valid_cats:
            err_cat = 'invalid_response'

        duration_ms = int((time.monotonic() - t0) * 1000)
        RunLog._record_event(
            operation=operation,
            status='fallback',
            analysis=analysis,
            company=target_company,
            provider_name=self.provider_type,
            model_identifier=self._get_request_model(),
            input_refs=analysis.name if analysis else operation,
            output_summary='Fallback to deterministic result due to external provider error.',
            validation_result='fallback',
            duration_ms=duration_ms,
            error_category=err_cat,
            error_message=err_msg[:500],
            trace_id=trace_id,
            retention_days=self.retention_days,
        )
        return fallback_payload, False

    def action_test_connection(self):
        self.ensure_one()
        if not self.env.user.has_group('procurement_ai_agent.group_procurement_ai_admin'):
            raise AccessError(_('Only AI Administrators may test provider connections.'))

        RunLog = self.env['procurement.ai.run.log']
        company = self.company_id or self.env.company
        if self.provider_type == 'local_rule':
            RunLog._record_event(
                operation='connection_test',
                status='success',
                company=company,
                provider_name='local_rule',
                model_identifier=LOCAL_MODEL_IDENTIFIER,
                output_summary='Local deterministic engine verified (no external transfer).',
                retention_days=self.retention_days,
            )
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Connection Test Passed'),
                    'message': _('Local deterministic engine is active and ready. No external data leaves Odoo.'),
                    'type': 'success',
                },
            }

        if not self.data_sharing_opt_in:
            RunLog._record_event(
                operation='connection_test',
                status='rejected',
                company=company,
                provider_name=self.provider_type,
                model_identifier=self._get_request_model(),
                error_category='disabled_provider',
                error_message='Administrator opt-in required before testing external endpoint.',
                retention_days=self.retention_days,
            )
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Opt-In Required'),
                    'message': _('Enable "Administrator Opt-In for External AI Transfer" after reviewing the notice.'),
                    'type': 'warning',
                },
            }

        _, ok = self.generate_structured_explanation(
            operation='connection_test',
            system_prompt='Reply with JSON: {"summary": "ok"}',
            context_payload={'ping': True},
            fallback_payload={'summary': 'fallback'},
            company=company,
        )
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Connection Test Passed') if ok else _('Connection Test Failed'),
                'message': (
                    _('Provider responded with valid JSON (secrets were not logged or exposed).')
                    if ok
                    else _('Could not reach provider or invalid response. Check Audit & Run Logs for sanitized details.')
                ),
                'type': 'success' if ok else 'danger',
            },
        }
