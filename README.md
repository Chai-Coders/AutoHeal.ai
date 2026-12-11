# AutoHeal.ai — Autonomous API Remediation Middleware

AutoHeal.ai is a self-healing API integration middleware that autonomously detects, diagnoses, and fixes schema drift at runtime. When a third-party API changes its schema overnight, AutoHeal.ai intercepts the HTTP 400 error, uses a LangGraph agent powered by Google Gemini to generate a Python transformation patch, tests it in a sandboxed environment, verifies it via dry-run shadow execution, and opens a GitHub Pull Request.

It also catches **silent drift**: a vendor that changes what a field *means* (a currency, unit or scale) while still returning HTTP 200. A lightweight Tier-1 monitor watches every response (structural fingerprint, two-sided CUSUM, and a cumulative drift budget) and triggers the same agent. A risk-graded gate then decides what may skip the manual "Approve & Open PR" step: only shadow-verified, in-budget **syntactic** fixes from a live model call are eligible, and **semantic fixes are never applied automatically**.

---

## Architecture

```mermaid
flowchart TD
    subgraph Consumer["Consumer application - product_backend.py"]
        A[Checkout request] --> B[call_vendor]
    end

    subgraph Vendor["Vendor API - mock_vendor.py"]
        B -->|"POST /pay"| C{Response}
    end

    C -->|"HTTP 400: syntactic"| G
    C -->|"HTTP 200"| T1

    subgraph Tier1["Tier-1 monitor - tier1_monitor.py"]
        T1["Structural fingerprint + two-sided CUSUM + cumulative budget"]
    end

    T1 -->|"no drift"| OK[Return response to consumer]
    T1 -->|"candidate tagged syntactic or semantic"| G

    subgraph Agent["Remediation agent - aegis_agent.py"]
        G["Node 0: Fetch vendor docs"] --> H["Node 1: LLM diagnose (Gemini 2.5 Flash)"]
        H --> I["Node 2: Sandbox (sandbox.py)"]
        I -->|Success| J["Node 3: Shadow verification (dry run)"]
        I -->|Failed| H
        J -->|"Vendor rejects"| H
    end

    J -->|"Vendor accepts"| R{"Risk gate - risk_gate.py"}

    R -->|"auto_merge: syntactic, verified, in budget, live model"| M["Auto-merge (opt-in) with rollback window"]
    R -->|"confirm: semantic, over budget, fallback patch"| P[Pending human approval]

    subgraph Dashboard["Dashboard - dashboard.html"]
        P --> N["Review diffs, gate reason, budget, then Approve and Open PR"]
    end

    subgraph GitOps["GitOps - gitops.py"]
        N --> O[Branch, patch, pull request]
        M --> Q[Squash merge, rollback deadline recorded]
        Q -.->|"inside the window"| RB[Revert PR]
    end

    subgraph Audit["SQLite audit log - aegis_db.py"]
        S[("incidents: drift type, route, reason, latency")]
        T[("pr_history")]
    end

    G -.-> S
    R -.-> S
    O -.-> T
    Q -.-> T
```

---

## Repository Structure

```
AutoHeal.ai/
├── README.md
├── requirements.txt         # Python dependencies
├── start.sh                 # Convenience script to start the stack
├── .github/workflows/ci.yml # Runs the unit tests on every push and pull request
├── backend/
│   ├── aegis_agent.py       # LangGraph agent: 4-node state machine, drift tag, risk-gate routing, latency split
│   ├── aegis_db.py          # SQLite audit log (incidents, agent_steps, pr_history, policy_log)
│   ├── dashboard.html       # React control plane (diffs, gate decision, budget meter, approvals, rollback)
│   ├── gitops.py            # Pull requests, opt-in auto-merge, bounded rollback
│   ├── latency_report.py    # Prints T_total / T_LLM / T_middleware per incident
│   ├── logic.md             # Agent behavior and workflow notes
│   ├── mock_vendor.py       # Mock vendor: strict schema, dry-run, and a silent semantic-drift mode for tests
│   ├── policy.py            # The active autonomy policy as one auditable dictionary
│   ├── product_backend.py   # Consumer app: sends payments, feeds every 200 to the Tier-1 monitor
│   ├── risk_gate.py         # auto_merge vs confirm decision (semantic is never auto_merge)
│   ├── sandbox.py           # Restricted execution of generated code
│   ├── server.py            # FastAPI dashboard server, SSE stream, policy/state/rollback endpoints
│   ├── test_llm.py          # Quick Gemini API connectivity check
│   ├── tier1_monitor.py     # Structural fingerprint, two-sided CUSUM and cumulative drift budget
│   └── .env.example         # Template for environment settings
├── benchmark/               # Seeded drift-detection benchmark (python -m benchmark.run)
├── harness/                 # Live scenarios with repeated trials (python -m harness.run)
├── tests/                   # Unit tests (no API key needed)
├── images/                  # README screenshots
└── frontend/                # Vite + React mock SaaS used for the demo
    ├── index.html
    ├── package.json
    ├── vite.config.js
    ├── vercel.json
    ├── public/dashboard.html
    └── src/                 # App.jsx, PaymentGateway.jsx, ProductSelection.jsx, main.jsx, index.css
```

---

## Setup Instructions

### Prerequisites

- **Python 3.10+**
- **Git**
- A [Google AI Studio](https://aistudio.google.com/apikey) API key (Gemini), for live runs
- A [GitHub Personal Access Token](https://github.com/settings/tokens) (only for pull-request automation)

The unit tests and the benchmark need **no** API key and no network access.

### 1. Clone and install

```bash
git clone https://github.com/Chai-Coders/AutoHeal.ai.git
cd AutoHeal.ai
```

Create and activate a virtual environment:

```bash
# Windows
python -m venv venv
.\venv\Scripts\activate

# macOS / Linux
python3 -m venv venv
source venv/bin/activate
```

Install dependencies:

```bash
pip install -r requirements.txt
```

### 2. Configure environment

Copy the example env file and fill in your keys:

```bash
cp backend/.env.example backend/.env
```

Edit `backend/.env`:

```env
GEMINI_API_KEY="your-gemini-api-key"
GITHUB_TOKEN="your-github-personal-access-token"
GITHUB_REPO_NAME="your-username/your-target-repo"
```

| Variable | Default | Purpose |
|----------|---------|---------|
| `GEMINI_API_KEY` | - (required for live runs) | Powers the LLM diagnosis and code generation |
| `GITHUB_TOKEN` | - | Enables the "Approve & Open PR" GitOps feature |
| `GITHUB_REPO_NAME` | - | Target repository for automated pull requests |
| `AUTOHEAL_AUTO_MERGE` | off | Set to `1` to let the gate auto-merge eligible syntactic fixes. Any other value keeps it off. Never applies to semantic drift |
| `AUTOHEAL_ROLLBACK_WINDOW_S` | `3600` | Seconds after an auto-merge during which a rollback PR can be opened |
| `AUTOHEAL_DEMO_FALLBACK` | off | Set to `1` to use a canned patch when the Gemini key is rejected (401). Such a patch is flagged and never auto-merged, and is never used for semantic drift. Off means a bad key fails loudly |
| `TIER1_FIELD` | `amount_charged` | Numeric response field the CUSUM watches (dotted path allowed) |
| `TIER1_K` | `5` | CUSUM allowance |
| `TIER1_H` | `50` | CUSUM decision threshold |
| `TIER1_MU0` | `100` | Reference level for the CUSUM and the fixed baseline for the cumulative budget |
| `TIER1_BUDGET` | `TIER1_H` | Cumulative drift budget |
| `TIER1_FIELDS` | - | Multi-field mode: comma-separated numeric field paths, or `auto` for every numeric field. One CUSUM and one budget per field. `TIER1_K`, `TIER1_H` and `TIER1_BUDGET` then apply to every field, so use it for fields of similar scale |
| `TIER1_EXCLUDE` | - | Paths to skip in `auto` mode (for example timestamps) |
| `TIER1_TRACK_TYPES` | off | Set to `1` to also flag a field whose JSON type changes |
| `AUTOHEAL_DB_PATH` | `backend/aegis_audit.db` | Location of the SQLite audit log |
| `AUTOHEAL_VENDOR_ADMIN` | off | Set to `1` to enable the mock vendor's `/admin/config` (test harness only) |
| `AUTOHEAL_STREAM_PACE` | `1` | Multiplier on the demo delays in the dashboard stream (`0` removes them) |

The active settings are served at `GET /api/policy` and a snapshot is stored with every gate decision.

### 3. Run the system

You need **two terminals** running simultaneously:

**Terminal 1 — Mock Vendor API** (port 8000):
```bash
python backend/mock_vendor.py
```

**Terminal 2 — Dashboard Server** (port 8001):
```bash
cd backend
python server.py
```

### 4. Open the dashboard

Navigate to **http://127.0.0.1:8001/** in your browser.

---

## MVP Demo

The following sequence of images demonstrates AutoHeal.ai in action, from detecting an API failure in a mock SaaS application to autonomously generating and proposing a fix.

### 1. The Consumer Application (Mock SaaS)

The user interacts with our mock SaaS dashboard, preparing to make a payment.
![mock saas dashboard](/images/f1.png)

When the user navigates to the payment gateway, everything appears normal.
![mock saas payment gateway](/images/f2.png)

However, when the user attempts to process the payment, a sudden HTTP 400 Schema Drift Error occurs. This happens because the vendor API schema has changed unexpectedly without our knowledge.
![mock saas payment gateway ERROR](/images/f3.png)

### 2. AutoHeal.ai Interception and Diagnosis

Behind the scenes, AutoHeal.ai intercepts this failure. Here is the dashboard server before the error occurs, monitoring the system:
![dashboard server before api error](/images/b1.png)

Once the HTTP 400 error is caught, the LangGraph agent powered by LLM immediately steps in to diagnose the drift. It fetches the new vendor OpenAPI documentation and analyzes the differences.
![dashboard server while llm detects and diagnosing the error](/images/b2.png)

### 3. Autonomous Patch Generation and Review

AutoHeal.ai successfully identifies the schema mismatch. It generates a detailed report outlining the exact difference between the old and new schemas, streaming the findings to the dashboard for maintainer review.
![dashboard server after llm finding the error and reporting the difference in schema and waiting for maintainer approval](/images/b3.png)

Alongside the schema diff, it also provides the required code changes (`transform_payload` function) to heal the integration. The system halts and waits for the maintainer to verify the dry-run results and approve the code changes.
![dashboard server after llm finding the error and reporting the difference in code, waiting for maintainer to open github for PR approval](/images/b4.png)

### 4. GitOps Workflow: PR Creation

The maintainer reviews the changes in the dashboard and clicks "Approve & Open PR". AutoHeal.ai automatically creates a new branch and pushes a Pull Request to the GitHub repository containing the fix.
![github webpage waiting for maintainer approval](/images/b5.png)

### 5. Seamless Recovery

With the PR merged and the new code deployed, the consumer application successfully processes the payment. The integration is healed with zero downtime for the end user!
![mock saas payment success](/images/f4.png)

---

## Governance Panel

The dashboard shows what the risk gate decided and why, next to the live telemetry.

| Element | What it shows |
|---------|---------------|
| **Drift badge** | `syntactic` (field structure changed, vendor returned HTTP 400) or `semantic` (meaning of an unchanged field changed, vendor returned HTTP 200) |
| **Gate decision** | Route (`auto merge` or `confirm`) and the reason. Semantic drift is always `confirm` |
| **Cumulative drift budget** | Non-resetting meter against the confirmed baseline. When exceeded, every new candidate needs human review until a person clicks **Confirm baseline** |
| **Pending approval** | Fixes held for a human, including every semantic fix |
| **Rollback window** | Auto-merged PRs with a countdown. **Roll back** opens a revert PR and is refused once the window closes |

Syntactic drift, auto-merge route:

![Syntactic run](images/dashboard-syntactic.png)

Semantic drift (vendor silently re-scales an amount 100x), held for approval with the budget exceeded:

![Semantic run](images/dashboard-semantic.png)

> The screenshots were taken against a local mock vendor with a stubbed model, and the PR #22 row in the rollback panel is a local sample row, not a real merge.

---

## How It Works

### Step-by-step flow

1. **Checkout** — the consumer sends a payment to the vendor through `call_vendor`.
2. **Two ways in** — an **HTTP 400** goes straight to the agent as *syntactic* drift. An **HTTP 200** body is first inspected by the Tier-1 monitor, which compares its field names with the last response (structural fingerprint), runs a two-sided CUSUM on a numeric field, and accumulates a non-resetting budget against a confirmed baseline. A candidate is tagged *syntactic* or *semantic* and sent to the agent.
3. **LangGraph agent** — a 4-node state machine runs autonomously (no node changes; the drift tag is carried through):
   - **Node 0 (Tool):** Fetches vendor OpenAPI documentation
   - **Node 1 (LLM):** Gemini 2.5 Flash (temperature 0) diagnoses the drift and generates a `transform_payload()` function. Semantic drift uses a separate prompt that identifies the scale factor and keeps the structure
   - **Node 2 (Sandbox):** Checks and executes the generated code in a restricted scope
   - **Node 3 (Verify):** Replays the healed payload to the vendor via dry-run (`X-Dry-Run: true` + `Idempotency-Key`)
4. **Risk gate** — after verification the gate returns `auto_merge` only when the drift is syntactic, shadow verification passed, the cumulative budget is not exceeded, and the patch came from a live model call. Everything else is `confirm`, and a `confirm` fix is never replayed against the live vendor.
5. **Dashboard** — updates in real time over Server-Sent Events: schema and code diffs, the drift badge, the gate route and reason, the budget meter, the approval queue and the rollback countdown.
6. **Pull request** — **Approve & Open PR** creates a branch and opens a PR. With `AUTOHEAL_AUTO_MERGE=1`, eligible fixes are merged automatically and can be rolled back inside the rollback window.

### Key features

| Feature | Description |
|---------|-------------|
| **Tier-1 monitor** | O(1) per response, no model call: field-set fingerprint plus two-sided CUSUM (`backend/tier1_monitor.py`) |
| **Cumulative drift budget** | Non-resetting guard against slow incremental drift; only a human `Confirm baseline` clears it |
| **Multi-field payloads** | Opt-in: one CUSUM and one budget per numeric field, mixed-type payloads, optional type-change detection. Structure and value drift in the same response become one incident, classed `semantic` (the stricter class) so it is never auto-merged. Per-field limits (`k`, `h`) must suit each field's scale; more fields means more false alarms, see `benchmark/results/multifield.md` |
| **Risk-graded gate** | `auto_merge` vs `confirm`, fails closed, semantic is never `auto_merge` (`backend/risk_gate.py`) |
| **Bounded rollback** | Auto-merged PRs record a deadline; a revert PR can be opened only inside the window |
| **Structured LLM Output** | Pydantic-enforced response: `reasoning`, `old_schema`, `new_schema`, `old_code`, `new_code` |
| **Shadow Verification** | Dry-run replay with idempotency headers — zero side effects. It proves the payload shape is accepted, not that a value's meaning is right, which is why semantic fixes always need a human |
| **Stack Trace Introspection** | Dynamically identifies the source file that initiated the API call via `traceback.extract_stack()` |
| **SQLite Audit Log** | Every incident, agent step and PR is logged, with drift type, gate route and reason, latency split and the policy in force |
| **Latency split** | `T_total`, `T_LLM` and `T_middleware` per incident (`python backend/latency_report.py`) |
| **Auto-Retry with Backoff** | Exponential backoff on Gemini 429 rate limits (up to 3 attempts) |
| **Split-Pane Diff Dashboard** | Side-by-side schema and code comparison with syntax highlighting |
| **Restricted Code Execution** | Generated code is checked (AST) and run with an import allowlist (`uuid`, `json`, `math`, `re`, `decimal`, `datetime`, `hashlib`), restricted builtins and module proxies (`backend/sandbox.py`) |

> **Security note:** the code sandbox is **not** an OS-level sandbox. Generated code runs inside the host Python process, so it cannot be forcibly stopped (an infinite loop or huge allocation will hang the process) and a flaw in the checks would give it full access. Treat generated code as untrusted and keep a human in the loop: semantic fixes and anything that fails the risk gate are never merged automatically.

---

## Reproduce the Results

Everything below runs from a fresh clone after `pip install -r requirements.txt`.

### 1. Unit tests (no API key)

```bash
python -m unittest discover -s tests -t . -v
```

Covers the monitor, budget, gate, sandbox, GitOps (against a fake GitHub client), the dashboard endpoints and the harness plumbing. The same command runs in CI on every push and pull request.

### 2. Detection benchmark (no API key, standard library only)

```bash
python -m benchmark.run                 # seed 42; writes benchmark/results/
python -m benchmark.run --seed 7        # another seed
python -m benchmark.tune                # shows how the CUSUM parameters were chosen
```

A seeded generator produces 3,000 events with 12 syntactic and 12 semantic drift events at random non-overlapping steps, plus a 20-step adversarial ramp. Four configurations are compared: **B1** (static structural check), **B2** (structural check plus a windowed z-score), **Base** (B1's detection surface with the full agent loop and manual approval) and **Full** (the real Tier-1 monitor and the real risk gate).

| File | Content |
|------|---------|
| `table3.md` / `.csv` | Per-class precision, recall and F1 for each configuration |
| `table4.md` / `.csv` | Mean detection delay, projected cost (op-units), agent invocations, mean F1, adversarial detection step, auto-merge eligibility |
| `sensitivity.md` / `.csv` | B2 window size, a free parameter of that baseline |
| `multifield.md` / `.csv` | Payloads with several numeric fields: the default single-field monitor against the multi-field monitor (drift in one field, in two fields, and with a structural rename in the same event) |
| `multiseed.md` / `.csv` | Mean, sd, min and max of the full system over seeds 1..N (`--seeds N`, default 20) |

Results vary from seed to seed, especially semantic precision, so quote the `multiseed` table rather than a single run. The CUSUM parameters are tuned on separate seeds (`1000..1009`), never on the reporting seed.

### 3. Live scenarios (repeated trials)

```bash
python -m harness.run --scenarios adversarial --trials 10   # no API key
python -m harness.run --stub-llm --trials 3                 # plumbing check, no API key
python -m harness.run --trials 10                           # all scenarios, needs GEMINI_API_KEY
```

Runs the syntactic scenario, the semantic scenario at 100x, 2x and 1.1x, and the adversarial incremental drift at +1.5, +3 and +6 per request, each N times against a local mock vendor. It writes one JSON file per trial plus `summary.md` to `harness/runs/<timestamp>/`: latency spread (`T_total`, `T_LLM`, `T_middleware`), success rate, gate route, and measured detection steps next to the closed form `S_n = delta * n(n+1)/2 - k*n`.

The harness never touches GitHub and never merges anything. `--stub-llm` replaces the model with canned patches, so its timings are not a measurement.

### 4. Latency per incident

```bash
python backend/latency_report.py --last 10
```

---

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/` | Serves the dashboard UI |
| `GET` | `/api/checkout-stream?scenario=syntactic\|semantic` | SSE stream of a real remediation run (events include `gate` and `pending_approval`) |
| `POST` | `/api/approve-pr` | Creates a GitHub branch and opens a PR with the generated patch |
| `POST` | `/api/rollback/{pr}` | Opens a revert PR for an auto-merged PR; `409` once the rollback window has closed |
| `GET` | `/api/events` | Live SSE feed of the caller's tenant events (other tenants' events are never delivered) |
| `GET` | `/api/policy` | The active autonomy policy |
| `GET` | `/api/state` | Budget meter, pending-approval queue and rollback candidates |
| `POST` | `/api/confirm-baseline` | Human action: accept current vendor behaviour and clear the cumulative budget |
| `GET` | `/api/incidents` | Lists recent incidents from the audit log |
| `GET` | `/api/incidents/{id}` | Full detail for a single incident (steps + PR history) |

---

## Multi-Tenant Use

When one deployment serves several consumer applications or vendor relationships, data is scoped per tenant so one tenant's schema diffs, incidents and budget are never shown to another's dashboard.

- A request belongs to the tenant named in the `X-Tenant-ID` header, or the `?tenant=` query parameter (for `EventSource`, which cannot set headers). With neither, it is the `default` tenant, so a single-tenant setup needs no change. Ids are 1 to 64 letters, digits, `-` or `_`.
- Scoped per tenant: incidents and their detail, the pending-approval queue, rollback candidates and `POST /api/rollback/{pr}`, the Tier-1 monitor and cumulative budget (including `Confirm baseline`), the "latest incident" used by `/api/approve-pr`, and the live event feed. Another tenant's incident or PR answers `404` / `409`, exactly as an unknown one would.
- The dashboard and the demo payment page accept `?tenant=<id>` and use a tenant-specific broadcast channel, so two tenants' tabs in one browser do not hear each other.

> **This is scoping, not authentication.** The tenant id is taken from the request. Put the server behind a gateway that authenticates callers and sets `X-Tenant-ID`, otherwise anyone can claim any tenant id. GitHub credentials (`GITHUB_TOKEN`, `GITHUB_REPO_NAME`) and the policy settings are still shared by all tenants.

---

## Tech Stack

- **Agent Framework:** [LangGraph](https://github.com/langchain-ai/langgraph) (state machine orchestration)
- **LLM:** [Google Gemini 2.5 Flash](https://ai.google.dev/) via LangChain
- **Backend:** [FastAPI](https://fastapi.tiangolo.com/) + Uvicorn
- **Frontend:** React 18 (CDN) + Tailwind CSS + Prism.js (syntax highlighting)
- **Database:** SQLite (local audit log)
- **GitOps:** [PyGithub](https://pygithub.readthedocs.io/) for branch/PR creation

---

## License

MIT
