# Decisions & TODO Log — `procurement_ai_agent`

This log records architectural and specification decisions made during development of `procurement_ai_agent` for Odoo 19.0 (Community & Enterprise).

## Confirmed Defaults & Rationale

| Topic | Decision | Rationale |
|---|---|---|
| Target edition & dependencies | Odoo 19.0 Community & Enterprise; depends strictly on `purchase`, `purchase_stock`, `stock`, `account`, `mail`. | Zero Enterprise-only dependencies so the addon installs cleanly on both editions. |
| Odoo 19 API compliance | Uses `res.groups.privilege` / `privilege_id` / `user_ids`, `models.Constraint` / `models.UniqueIndex`, `<list>`, `<t t-name="card">`, `<chatter/>`, `purchase.order.line.product_uom_id`, `tax_ids`, and `uom.uom._has_common_reference()`. | Verified directly against Odoo 19.0 source code in workspace. |
| License & publisher | `OPL-1`, Author `Rishit Bhatt`, Support `rishitbhatt1809@gmail.com`. | Matches sibling addon `mrp_intelligence_agent` in this repository. Can be switched to `LGPL-3` if desired. |
| Default AI provider | `Local Deterministic Engine` (`local_rule`); external AI disabled by default (`ai_enabled = False`). | Zero external data leaves Odoo until an AI Administrator enables it and explicitly ticks opt-in. |
| Quote file types & limit | CSV (stdlib), XLSX (`openpyxl` read-only), PDF (`pypdf` / `PyPDF2`); default max size 10 MB; SHA-256 deduplication; formula-injection sanitization. | All parsing libraries already exist in Odoo 19 Python environments; no extra mandatory PyPI dependencies. |
| Product matching | Conservative suggestions (`match_state = 'suggested'`) with evidence & confidence score. Never auto-confirmed or silently merged. | Directly satisfies spec Section 4 & Flow B. |
| Currency rate policy | Configurable (`today`, `analysis_date`, `quote_date`); defaults to `today` and logs exact rate + date in immutable comparison snapshots. | Ensures auditable, deterministic cross-currency normalization. |
| Draft RFQ creation | Explicit user-confirmed wizard (`confirm_draft_only` checkbox required) creating/updating `draft` RFQs only. | Never auto-sends emails, never confirms/approves POs, never validates receipts, never posts bills/payments. |
| Role isolation | 3 separate `res.groups.privilege` groups: `Procurement AI` (User < Manager), `Procurement AI Audit` (Auditor / Read-only), and `Procurement AI Governance` (AI Administrator). | AI Administrator gets NO automatic access to purchasing records; Auditor is strictly read-only. |
| Optional `document_idp_ai` hook | Checked safely at runtime (`if 'document.idp.ai' in self.env`); works fully standalone without it. | Spec Section 8 requirement. |

## Known Limitations / Future Roadmap (TODOs)

- [ ] Add Odoo web/tour JavaScript test (`HttpCase`) covering end-to-end UI navigation if browser test tooling is enabled in CI.
- [ ] Add performance benchmark script for very large multi-hundred-line quotes and queue throughput (`queue_job` optional adapter for async extraction).
- [ ] Add Odoo 20.0 compatibility pass once target Odoo 20.0 build is deployed.
- [ ] Add real product screenshots to `static/description/` before Odoo Apps Store submission.
