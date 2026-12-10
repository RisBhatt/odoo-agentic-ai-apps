# -*- coding: utf-8 -*-
{
    'name': 'MRP Intelligence Agent',
    'version': '19.0.1.0.0',
    'category': 'Supply Chain/Manufacturing',
    'summary': 'AI-assisted manufacturing readiness, shortage, replenishment, and capacity intelligence',
    'description': """
        Manufacturing Intelligence Agent (mrp_intelligence_agent)
        =========================================================
        An AI-assisted manufacturing planning and operations intelligence module for Odoo MRP and Inventory.

        Key Capabilities:
        - Deterministic Manufacturing Order (MO) material readiness and shortage classification
        - Multi-level and phantom/kit BoM explosion without double-counting
        - Route-aware replenishment evaluation (Buy, Manufacture, Transfer, Subcontract) and MTO/MTS explanation
        - Work-center load, calendar capacity, and non-destructive what-if scenario simulation
        - Daily production intelligence briefings, operational alerts, and planner activity tracking
        - Explicit user-confirmed draft RFQ and draft MO preparation (no autonomous confirmation)
        - Configurable external AI provider adapter with administrator opt-in, data-sharing notice,
        strict tool allowlist, prompt-injection defense, tamper-resistant audit logs, and offline deterministic fallback
    """,
    'author': 'Rishit Bhatt',
    'support': 'rishitbhatt1809@gmail.com',
    'depends': [
        'mrp',
        'stock',
        'purchase_stock',
        'resource',
        'mail',
    ],
    'data': [
        'security/mrp_intelligence_security.xml',
        'security/ir.model.access.csv',
        'data/ir_config_parameter_data.xml',
        'data/ir_sequence_data.xml',
        'data/ir_cron_data.xml',
        'wizard/mrp_intelligence_analysis_wizard_views.xml',
        'views/mrp_intelligence_provider_views.xml',
        'views/mrp_intelligence_run_log_views.xml',
        'views/mrp_intelligence_analysis_views.xml',
        'views/mrp_intelligence_recommendation_views.xml',
        'views/mrp_intelligence_scenario_views.xml',
        'views/mrp_intelligence_alert_views.xml',
        'views/mrp_production_views.xml',
        'views/res_config_settings_views.xml',
        'views/mrp_intelligence_menus.xml',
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
