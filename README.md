# odoo-agentic-ai-apps

A collection of intelligent, AI-powered Odoo applications featuring agentic AI workflows, automation, smart business operations, and seamless ERP integration. Built as modular, scalable, and independently installable Odoo applications.

| Module | Odoo | Summary |
|---|---|---|
| [`mrp_intelligence_agent`](mrp_intelligence_agent) | 20.0 | Manufacturing readiness, shortage, replenishment and capacity intelligence with governed, optional AI explanations |

---

## MRP Intelligence Agent (`mrp_intelligence_agent`)

A planning assistant for Odoo Manufacturing. A **deterministic engine** reads your real Odoo data (manufacturing orders, BoMs, stock, routes, rules, vendors, work centers and calendars) and tells planners which orders are ready, what is short, what can be done about it, and where capacity is overloaded. An **external AI provider is optional** and only adds a natural-language explanation of those facts.

### Features

- **MO readiness**: draft, confirmed and in-progress orders are checked per company, warehouse and horizon (up to 200 orders per run, most urgent first). Each order is *Ready*, *At Risk* or *Blocked*. An order without a BoM or components is *At Risk*, never *Ready*.
- **Component shortages**: multi-level kit (phantom) BoMs are flattened without double counting, and units of measure are converted. Shortages are classified as *Confirmed*, *Forecast Deficit*, *Late Supply* (the next receipt arrives after the need date) or *Safety Stock Risk* (below the reordering-rule minimum).
- **Route-grounded replenishment**: rules are resolved the way Odoo's procurement does (product and category routes first, then warehouse routes, multi-step receptions followed to the real source). Only options Odoo can execute are proposed:
  - **Buy** when a vendor exists. If the vendor is the part's subcontractor, the explanation says the RFQ becomes a subcontracting order.
  - **Manufacture** when a normal BoM exists.
  - **Inter-warehouse Transfer**, showing the source warehouse and its free quantity.

  Anything else becomes **Manual Review**, stating why (e.g. "Buy rule applies but no vendor is configured").
- **MTO / MTS context** comes from the component moves and the routes on the product.
- **Draft RFQ / draft MO** on an explicit click, never confirmed, protected against duplicates.
- **Work-center capacity** compares the planned work-order time (which Odoo already adjusts for efficiency and parallel capacity) with the resource calendar hours, leaves included. Planned load includes waiting (*blocked*-state) and overdue open work orders, and in-progress orders count only their remaining time. The overload threshold is configurable.
- **What-if scenarios** simulate other quantities, dates, priorities or work centers as a read-only snapshot. Live records are never modified.
- **Operational alerts** cover shortages, late supply, overdue MOs, work-center overload and missing master data. Each alert has a severity, an assignee, a link to the source record and a follow-up activity.
- **Daily production briefing** is a scheduled action, off by default. It creates one briefing per company per day and is safe to run twice.
- **Re-runs keep planner work**: reviewed, drafted, rated or dismissed recommendations and handled alerts (with their activities) are preserved and refreshed with the new facts.

### Governed, optional AI

- **Providers**: Local Deterministic Engine (default, nothing leaves Odoo), OpenAI-compatible endpoints (including local models such as Ollama on `http://localhost`), Anthropic and Google Gemini.
- **Before any data is sent**:
  - The global switch *Enable External AI Explanations* must be on.
  - An AI Administrator must tick the opt-in after reading the Data Sharing Notice.
  - Endpoints must be HTTPS (localhost excepted).
- **Credentials** stay server-side: a secret environment variable (preferred) or a key field readable only by AI Administrators.
- **What is sent**: structured planning facts only (MO references, product names, quantities, dates, route context, work-center load). Never keys, partners or payment data.
- **Output safety**: model output is validated as JSON and filtered for prompt injection and script tags.
- **Failures**: timeouts, rate limits and outages are retried within limits, then fall back to the deterministic summary. The analysis always completes.
- **Tool layer**: an allowlist of read-only and simulation tools. Confirming MOs, finishing work orders, validating transfers, reserving stock, editing BoMs/routings and posting bills or payments are forbidden.

### Security

| Role (privilege) | Can |
|---|---|
| **User** (*MRP Intelligence*) | Run and re-run analyses, review shortages and alerts, run scenarios, prepare drafts (with standard Purchase/Manufacturing rights) |
| **Manager** (*MRP Intelligence*) | Everything a User can, plus deleting analyses, reading providers and audit logs. Changing the settings page also needs Odoo's *Administration: Settings* right |
| **AI Administrator** (*MRP Intelligence AI Governance*) | Configure providers, credentials, opt-in and retention; read audit logs. Grants no manufacturing access by itself; can be combined with User or Manager |

- **Isolation**: multi-company restrictions apply to every model. In Odoo 20 they are rows with an empty group in `security/ir.access.csv`, which replaced record rules.
- **Audit logs**: immutable and deletable only by the retention job. Refused attempts are written in an independent transaction so they are kept even though the action fails.

### Installation

1. Add this repository to the Odoo `addons_path`.
2. Apps → *MRP Intelligence Agent* → **Activate**. Manufacturing, Inventory and Purchase are installed if missing.

Requires Odoo **20.0** (Community or Enterprise). Python dependency: `requests` (already required by Odoo).

### Configuration

1. **Settings → Users**: give planners *MRP Intelligence: User* and leads *Manager*. Give *MRP Intelligence AI Governance: AI Administrator* to whoever manages AI.
2. **Settings → MRP Intelligence** (needs *Administration: Settings*): set the planning horizon and overload threshold, choose the default AI provider, or untick *Enable External AI Explanations* to block every external call.
3. *(Optional)* **MRP Intelligence → AI Governance → AI Providers**: create a provider, set the credentials, tick the opt-in and click **Test Connection**. *Model Identifier* is pre-filled for the chosen type (OpenAI-compatible `gpt-4o-mini`, Anthropic `claude-opus-5-5`, Gemini `gemini-2.0-flash`); change it to any model your account offers.
4. *(Optional)* Activate the **MRP Intelligence: Daily Production Briefing** scheduled action (developer mode → Settings → Technical → Scheduled Actions).

### Usage

- **Run Analysis**: Manufacturing → Planning → *Run Intelligence Analysis*, MRP Intelligence → Planning Intelligence → *Run Analysis*, or select orders in the Manufacturing Orders list → *Action → Run Intelligence Analysis*.
- **Analyze Readiness**: from any open manufacturing order. The *AI Analyses* smart button lists the analyses made for that order.
- **Recommendations**: *Approve* → *Prepare Draft RFQ / Draft MO*, *Dismiss*, *Useful / Not Useful*.
- **Operational Alerts**: *Start Work*, *Resolve*, *Dismiss*, *Open Source Record*, *Schedule Activity*.
- **What-If Scenarios**: *Run Simulation*, *Mark Applied Manually*.

### Testing

The module has no automated test suite yet (there is no `tests/` folder). It was checked manually on Odoo 20: readiness, shortages, phantom kits, unit conversion, route-grounded recommendations, drafts, scenarios, alerts, re-runs, the tool allowlist, security roles, multi-company isolation and AI provider failures, with external providers mocked so no paid API was called.

### Uninstalling

Removes the module's models, menus, scheduled actions and settings. RFQs and manufacturing orders it prepared remain as normal Odoo documents.

### Author & License

Developed and maintained by **Rishit Bhatt**. Licensed under OPL-1 (see the module manifest).
