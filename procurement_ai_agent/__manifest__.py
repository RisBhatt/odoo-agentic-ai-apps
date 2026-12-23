# -*- coding: utf-8 -*-
{
    'name': 'AI Procurement Agent',
    'version': '19.0.1.0.0',
    'category': 'Supply Chain/Purchase',
    'summary': 'AI-assisted procurement demand analysis, quote normalization, comparison, and governed sourcing decisions',
    'description': """
        AI Procurement Agent (procurement_ai_agent)
        ===========================================
        An AI-assisted procurement decision-support addon for Odoo Purchase (Community & Enterprise).

        Key Capabilities:
        - Start procurement analyses from existing RFQs, replenishment orderpoints, or manual product lines
        - Demand summary with vendor shortlist suggestions (excluding blocked/inactive vendors)
        - Safe vendor quote ingestion (manual entry, CSV, XLSX, PDF) with MIME/size validation and hash deduplication
        - Separate preservation of original extracted values and normalized values with human review workflow
        - Product matching suggestions with evidence and confidence score (never silently merges products)
        - Deterministic normalization (currency rate/date, UoM conversion, discount, tax, delivery charges)
        - Versioned weighted criteria scoring engine with hard-constraint disqualification and override reasons
        - Automated exception detection (price variance, lead time outlier, expired quote, missing terms, qty mismatch, duplicate)
        - Explicit user-confirmed Draft RFQ creation/update (never confirms POs, validates receipts, posts bills, or triggers payments)
        - Optional external AI provider adapters (OpenAI-compatible/Ollama, Anthropic, Gemini) with admin opt-in, data-sharing notice,
          strict tool allowlist, prompt-injection defense, bounded retries, tamper-resistant audit logs, and manual/local fallback
        - Operational KPI dashboard with clearly labelled savings estimates
        - Optional safe adapter hook when document_idp_ai is installed (works fully standalone without it)
    """,
    'author': 'Rishit Bhatt',
    'support': 'rishitbhatt1809@gmail.com',
    'depends': [
        'purchase',
        'purchase_stock',
        'stock',
        'account',
        'mail',
    ],
    'data': [
        'security/procurement_ai_security.xml',
        'security/ir.model.access.csv',
        'data/ir_sequence_data.xml',
        'data/ir_config_parameter_data.xml',
        'data/ir_cron_data.xml',
        'data/procurement_ai_criteria_data.xml',
        'wizard/procurement_ai_wizards_views.xml',
        'views/procurement_ai_provider_views.xml',
        'views/procurement_ai_run_log_views.xml',
        'views/procurement_ai_criteria_views.xml',
        'views/procurement_ai_quote_views.xml',
        'views/procurement_ai_comparison_views.xml',
        'views/procurement_ai_exception_views.xml',
        'views/procurement_ai_analysis_views.xml',
        'views/procurement_ai_dashboard_views.xml',
        'views/purchase_order_views.xml',
        'views/res_config_settings_views.xml',
        'views/procurement_ai_menus.xml',
    ],
    'images': [
        'static/description/banner.png',
    ],
    'uninstall_hook': '_uninstall_hook',
    'installable': True,
    'application': True,
    'auto_install': False,
    'license': 'OPL-1',
    'price': 9.0,
    'currency': 'USD',
}
