# -*- coding: utf-8 -*-
"""Deterministic procurement comparison, scoring, and exception-detection engine.

LLM outputs MUST NEVER be the source of arithmetic totals, tax calculations,
currency conversion, or hard-constraint eligibility decisions.
"""
import re
import statistics


def estimate_payment_term_score(payment_term_name):
    """Score payment terms from buyer cash-flow perspective (0..100).

    Longer net days score higher for the buyer; prepaid/unknown score lower.
    """
    if not payment_term_name:
        return 50.0, 'Payment terms missing (neutral 50/100 assumed).'
    text = str(payment_term_name).lower()
    if any(k in text for k in ('prepaid', 'advance', '100% upfront', 'immediate', 'cod', 'cash')):
        return 25.0, f'Immediate/advance payment term ({payment_term_name}).'
    m = re.search(r'(\d{1,3})\s*(?:days?|d)\b', text)
    if not m:
        m = re.search(r'\bnet\s*(\d{1,3})\b', text)
    if m:
        days = int(m.group(1))
        if days >= 60:
            return 100.0, f'{days}-day credit term (favorable buyer cash flow).'
        if days >= 45:
            return 85.0, f'{days}-day credit term.'
        if days >= 30:
            return 70.0, f'{days}-day credit term.'
        if days >= 15:
            return 55.0, f'{days}-day credit term.'
        return 35.0, f'Short {days}-day credit term.'
    return 50.0, f'Unrecognized payment term phrasing ({payment_term_name}); neutral 50/100.'


def compute_weighted_scores(quote_metrics_list, weights, hard_constraints):
    """Apply deterministic weighted criteria scoring and hard-constraint disqualification.

    quote_metrics_list: list of dicts with keys:
      quote_id, vendor_name, landed_total, lead_time_days, payment_term_score,
      vendor_history_score, compliance_score, is_expired, is_blocked,
      has_unmatched_lines, missing_terms, warnings
    weights: dict with price, lead_time, payment_terms, vendor_history, compliance
    hard_constraints: dict with exclude_expired, exclude_blocked, require_matched_lines, max_lead_time_days
    """
    total_w = sum(max(float(v or 0.0), 0.0) for v in weights.values())
    if total_w <= 0:
        norm_w = {
            'price': 0.45,
            'lead_time': 0.25,
            'payment_terms': 0.10,
            'vendor_history': 0.10,
            'compliance': 0.10,
        }
    else:
        norm_w = {k: max(float(v or 0.0), 0.0) / total_w for k, v in weights.items()}

    # First evaluate hard constraints
    for qm in quote_metrics_list:
        reasons = []
        if hard_constraints.get('exclude_expired') and qm.get('is_expired'):
            reasons.append('Quotation is expired.')
        if hard_constraints.get('exclude_blocked') and qm.get('is_blocked'):
            reasons.append('Vendor is inactive/archived.')
        if hard_constraints.get('require_matched_lines') and qm.get('has_unmatched_lines'):
            reasons.append('One or more quotation lines are not matched to an Odoo product.')
        max_lt = int(hard_constraints.get('max_lead_time_days') or 0)
        if max_lt > 0 and (qm.get('lead_time_days') or 0) > max_lt:
            reasons.append(f"Lead time ({qm.get('lead_time_days')}d) exceeds maximum allowed ({max_lt}d).")
        if (qm.get('landed_total') or 0.0) <= 0.0:
            reasons.append('Normalized landed total must be greater than zero.')
        qm['disqualified'] = bool(reasons)
        qm['disqualification_reasons'] = reasons

    eligible = [q for q in quote_metrics_list if not q['disqualified']]
    min_price = min((q['landed_total'] for q in eligible), default=0.0)
    lead_times = [q['lead_time_days'] for q in eligible if q.get('lead_time_days', 0) > 0]
    min_lt = min(lead_times, default=0)

    results = []
    for qm in quote_metrics_list:
        if qm['disqualified']:
            price_score = 0.0
            lt_score = 0.0
            total_score = 0.0
        else:
            # Price score: cheapest eligible gets 100; inversely proportional thereafter
            price_val = qm['landed_total']
            price_score = round((min_price / price_val) * 100.0, 2) if price_val > 0 else 0.0
            # Lead time score: fastest gets 100; missing lead time gets neutral-low 40
            lt_val = qm.get('lead_time_days') or 0
            if lt_val <= 0:
                lt_score = 40.0
            elif min_lt > 0:
                lt_score = round((min_lt / lt_val) * 100.0, 2)
            else:
                lt_score = 100.0

            pay_score = round(float(qm.get('payment_term_score', 50.0)), 2)
            hist_score = round(float(qm.get('vendor_history_score', 50.0)), 2)
            comp_score = round(float(qm.get('compliance_score', 50.0)), 2)

            total_score = round(
                price_score * norm_w.get('price', 0.0)
                + lt_score * norm_w.get('lead_time', 0.0)
                + pay_score * norm_w.get('payment_terms', 0.0)
                + hist_score * norm_w.get('vendor_history', 0.0)
                + comp_score * norm_w.get('compliance', 0.0),
                2,
            )

        entry = dict(qm)
        entry['scores'] = {
            'price': price_score,
            'lead_time': lt_score,
            'payment_terms': round(float(qm.get('payment_term_score', 50.0)), 2),
            'vendor_history': round(float(qm.get('vendor_history_score', 50.0)), 2),
            'compliance': round(float(qm.get('compliance_score', 50.0)), 2),
        }
        entry['normalized_weights'] = {k: round(v * 100.0, 2) for k, v in norm_w.items()}
        entry['total_score'] = total_score
        results.append(entry)

    # Sort eligible first by descending total_score, then ascending landed_total
    results.sort(key=lambda r: (r['disqualified'], -r['total_score'], r['landed_total'] or float('inf')))
    for rank, r in enumerate(results, start=1):
        r['rank'] = rank if not r['disqualified'] else 0

    recommended = next((r for r in results if not r['disqualified']), None)
    return results, recommended


def detect_outliers(values, threshold_pct=25.0):
    """Return indices of values that deviate significantly from the median."""
    if len(values) < 3:
        return set()
    med = statistics.median(values)
    if med <= 0:
        return set()
    outliers = set()
    for idx, val in enumerate(values):
        deviation_pct = abs(val - med) / med * 100.0
        if deviation_pct >= threshold_pct:
            outliers.add(idx)
    return outliers
