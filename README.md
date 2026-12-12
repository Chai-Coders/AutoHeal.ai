# AutoHeal.ai

**Statistically-triggered, risk-graded self-healing middleware for silent REST contract drift**

## Abstract

A vendor REST API can break an integration in two ways. It can change the *structure* of a payload, which a strict validator rejects with HTTP 400, or it can change what an unchanged field *means* (a currency, a unit, a scale) and keep returning HTTP 200 with a payload that parses and is quietly wrong. A self-healing integration that is triggered only by errors sees the first kind and is blind to the second.

AutoHeal.ai closes the first kind with a four-node LangGraph agent that fetches the vendor's updated OpenAPI documentation, diagnoses the difference, generates a Python `transform_payload()` patch, executes it in a restricted scope, verifies it with a dry-run shadow request, and opens a GitHub pull request. It closes the second kind with a lightweight **Tier-1 monitor** (a structural fingerprint, a two-sided CUSUM change-point test and a non-resetting cumulative budget) that triggers the same agent from the success path. A **risk-graded autonomy policy** then decides which fixes may skip the manual approval step: only shadow-verified, in-budget *syntactic* fixes produced by a live model call are eligible, and *semantic fixes are never applied automatically*.

This repository contains the system, a seeded drift benchmark, a live test harness and the unit tests, so every number in this document can be regenerated.

## Contents

1. [Contributions](#1-contributions)
2. [Quick start](#2-quick-start)
3. [System architecture](#3-system-architecture)
4. [Two classes of REST contract drift](#4-two-classes-of-rest-contract-drift)
5. [Tier-1 monitor](#5-tier-1-monitor)
6. [Risk-graded autonomy policy](#6-risk-graded-autonomy-policy)
7. [Evaluation](#7-evaluation)
8. [Demonstration and governance panel](#8-demonstration-and-governance-panel)
9. [Discussion: validity, limitations, ethics](#9-discussion-validity-limitations-ethics)
10. [Multi-tenant deployment](#10-multi-tenant-deployment)
11. [Configuration](#11-configuration)
12. [Reproducibility and availability](#12-reproducibility-and-availability)
13. [API reference](#13-api-reference)
14. [Repository structure and technology](#14-repository-structure-and-technology)
15. [References](#15-references)

---

## 1. Contributions

1. **A precise account of the blind spot.** A two-class taxonomy of REST contract drift (Table 1) relative to the one trigger a reactive pipeline has, the HTTP 400.
2. **A Tier-1 monitor** that triggers the agent for semantic drift as well as syntactic drift: O(1) per response, no model call (Section 5).
3. **A risk-graded autonomy policy** that narrows, and never widens, what can bypass human review, with a cumulative budget that forces slow incremental drift back to a person (Section 6).
4. **A reproducible benchmark** with four configurations, per-class precision, recall and F1, detection delay, a cost model, adversarial robustness and auto-merge eligibility, reported with its seed-to-seed spread (Section 7.1).
5. **A live test harness** that runs the scenarios repeatedly against the deployed stack and compares measured detection steps with a closed form (Section 7.3).
6. **Extensions beyond the base design:** multi-field payloads with combined structural and value incidents (Section 7.2), and per-tenant data scoping (Section 10).

---

## 2. Quick start

Requires Python 3.10+. The unit tests and the benchmark need no API key and no network access.

```bash
git clone https://github.com/Chai-Coders/AutoHeal.ai.git
cd AutoHeal.ai
python3 -m venv venv && source venv/bin/activate      # Windows: .\venv\Scripts\activate
pip install -r requirements.txt
cp backend/.env.example backend/.env                  # then set GEMINI_API_KEY (and GITHUB_* for pull requests)
```

Run the stack in two terminals, then open **http://127.0.0.1:8001/**:

```bash
python backend/mock_vendor.py        # terminal 1: mock vendor on port 8000
cd backend && python server.py       # terminal 2: dashboard server on port 8001
```

All settings, with defaults, are listed in [Section 11](#11-configuration).

---

## 3. System architecture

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

| Component | File | Role |
|-----------|------|------|
| Consumer application | `backend/product_backend.py` | Sends payments; feeds every HTTP 200 body to the Tier-1 monitor; an HTTP 400 goes straight to the agent |
| Tier-1 monitor | `backend/tier1_monitor.py` | Structural fingerprint, two-sided CUSUM, cumulative budget |
| Remediation agent | `backend/aegis_agent.py` | Four-node LangGraph state machine; carries the drift tag from the first node to the last |
| Sandbox | `backend/sandbox.py` | AST check, allowlisted imports, restricted builtins, module proxies |
| Risk gate | `backend/risk_gate.py` | `auto_merge` or `confirm`, evaluated after shadow verification |
| GitOps | `backend/gitops.py` | Pull requests, opt-in auto-merge, bounded rollback |
| Audit log | `backend/aegis_db.py` | Incidents, agent steps, PRs, the policy in force; drift type, route, reason and latency per incident |
| Dashboard | `backend/server.py`, `backend/dashboard.html` | SSE stream, gate decision, budget meter, approval queue, rollback |
| Reference vendor | `backend/mock_vendor.py` | Strict schema, dry-run support, and a silent semantic-drift mode for tests |

**Agent workflow.** Node 0 (tool) fetches the vendor's OpenAPI documentation. Node 1 (LLM) calls Gemini 2.5 Flash at temperature 0 with a Pydantic-enforced structured output (`reasoning`, `old_schema`, `new_schema`, `old_code`, `new_code`); semantic drift uses a separate prompt that identifies the scale factor and keeps the structure. Node 2 (sandbox) executes the generated code in a restricted scope. Node 3 (verify) replays the healed payload to the vendor with `X-Dry-Run: true` and an `Idempotency-Key`, looping back to Node 1 if the dry run is rejected. The state machine itself is unchanged by the Tier-1 extension; only a tag is carried through it.

---

## 4. Two classes of REST contract drift

The taxonomy is restricted to what a plain REST/JSON vendor integration can exhibit.

**Table 1. Two classes of REST contract drift, relative to the HTTP-400 trigger.**

| Class | What changes | Example | Vendor response | Reaches the agent? |
|-------|--------------|---------|-----------------|--------------------|
| Syntactic | Field structure (name, type, nesting) | `{user_id, amount}` becomes `{transaction: {total_amount, user_uuid}}` | HTTP 400 (strict validation rejects it) | Yes, this is the base trigger |
| Semantic | Meaning of an unchanged field (currency, unit, scale) | `amount` is silently re-scaled, same key and type | HTTP 200 (still well-typed JSON) | Only with the Tier-1 monitor |

A semantic drift never raises an error, so a design triggered only by exceptions cannot see it. That is a property of the trigger, not of the diagnosis: a model shown a semantic mismatch can identify it. The Tier-1 monitor closes the gap without changing the agent.

---

## 5. Tier-1 monitor

The monitor runs beside the consumer on every response, in the time it takes to inspect one already-received body.

**Structural fingerprint.** The set of flattened field paths (`a`, `a.b`, `l[].c`). A change raises a *syntactic* candidate. Optional type tracking also flags a field whose JSON type changes.

**Two-sided CUSUM** [3] on one numeric field (default `amount_charged`), with allowance $k$, threshold $h$ and a slowly re-centred reference $\tau$:

$$S_t^{+}=\max\bigl(0,\;S_{t-1}^{+}+x_t-\tau-k\bigr),\qquad S_t^{-}=\min\bigl(0,\;S_{t-1}^{-}+x_t-\tau+k\bigr)$$

An alarm (a *semantic* candidate) is raised when $S_t^{+}>h$ or $-S_t^{-}>h$; the monitor then sets $\tau\leftarrow x_t$ and clears both sums. Otherwise $\tau\leftarrow 0.995\,\tau+0.005\,x_t$.

```text
Algorithm 1: Tier-1 candidate detection (per response e_i)
  if fields(e_i) != base_fields:   raise syntactic;  base_fields <- fields(e_i)
  else:
      S+ <- max(0, S+ + x - tau - k);   S- <- min(0, S- + x - tau + k)
      if S+ > h or -S- > h:  raise semantic;  tau <- x;  S+ <- 0;  S- <- 0
      else:                  tau <- 0.995*tau + 0.005*x
```

**Cumulative drift budget.** A resetting CUSUM can be walked away from ground truth by many sub-threshold nudges, because each alarm re-centres the reference. The budget applies the same statistic against a *fixed, human-confirmed baseline* $\mu_0$ and is never reset by an alarm; only a person's **Confirm baseline** clears it. Once it is exceeded, every new candidate is forced to human review. For a drift of $+\delta$ per request the unclipped sum is

$$S_n=\delta\,\frac{n(n+1)}{2}-k\,n,$$

and the predicted detection step is the smallest $n$ with $S_n>H$. The implemented statistic clips at zero, so it can trip one step earlier than this closed form when the first terms are negative (Table 8).

**Multi-field mode (opt-in).** One CUSUM and one budget per numeric field path; strings, booleans, nulls and list items never reach the CUSUM. A response that changes structure *and* drifts in value in the same event is returned as one combined candidate, classed *semantic* (the stricter class), carrying the structural diff and every drifting field.

**Known property of Algorithm 1.** Resetting $\tau\leftarrow x_t$ on an alarm leaves the reference off by one noisy sample, and the 0.995 decay is too slow to correct it, so the CUSUM keeps alarming after a real shift. On a stationary stream with no drift at all, $k=0.5\sigma$, $h=5\sigma$ raised 38.2 false alarms per 3,000 events on average (100 seeds), against 5.9 when the reference is held at the true mean, about six times as many. The tuned $k=1\sigma$, $h=6\sigma$ raised none on stationary noise. The monitor follows Algorithm 1 as written; the benchmark reports what it produces. Reproduce with `python -m benchmark.bias`.

---

## 6. Risk-graded autonomy policy

The autonomy function $A(\Delta C)\to\{\texttt{auto\_merge},\texttt{confirm}\}$ is evaluated immediately after Node 3, and it only ever narrows what bypasses review.

**Table 2. Gate conditions.**

| Condition | Required for `auto_merge` |
|-----------|---------------------------|
| Drift class | syntactic |
| Shadow verification (dry run) | passed |
| Cumulative budget | not exceeded |
| Patch origin | a live model call (not the demo fallback) |

Anything else is `confirm`, with the first failing condition as the reason. The gate fails closed: an unknown drift type, or any input that is not exactly the expected value, routes to `confirm`. A `confirm` fix is never replayed against the live vendor.

**Why semantic drift is never auto-applied.** A successful dry run shows that the transformed payload's *shape* was accepted, not that its *value* is right: a wrong-but-plausible unit conversion passes the same check as a correct one, because the vendor's validator never checks meaning. Shadow verification is therefore a sound autonomy signal for syntactic drift, where the vendor's schema validation is ground truth, and an insufficient one for semantic drift. This is a design constraint, not a threshold, and it is not configurable.

**Bounded blast radius.** Auto-merge is opt-in (`AUTOHEAL_AUTO_MERGE=1`, default off). A merged PR records a rollback deadline (`AUTOHEAL_ROLLBACK_WINDOW_S`, default 3600 s); a revert PR can be opened only inside that window.

**Auditability.** Every incident stores its drift type, gate route and reason, latency split and the policy in force (`GET /api/policy`). The demo fallback patch is off by default; when enabled it is flagged and never auto-merged.

---

## 7. Evaluation

### 7.1 Controlled benchmark

`python -m benchmark.run` generates a 3,000-event stream of one vendor payload `{user id, amount, ts}` with 12 syntactic events (a persistent rename of the identifier field) and 12 semantic events (a persistent level shift of 2.5 to 4.0 noise standard deviations) at random non-overlapping steps, plus a held-out 20-step adversarial ramp of +3σ per request on a freshly baselined contract. Everything is seeded.

Four configurations are compared:

**Table 9. Configurations.**

| Dimension | B1: static validation [1] | B2: profiling + quarantine [2] | Base | Full |
|-----------|--------------------------|--------------------------------|------|------|
| Detects syntactic (HTTP 400) drift | Yes | Yes | Yes | Yes |
| Detects semantic (HTTP 200) drift | No | Partial (windowed z-score) | No | Yes (CUSUM) |
| Autonomous diagnosis and patch | No | No | Yes | Yes |
| Dry-run shadow verification | No | No | Yes | Yes |
| Human approval before merge | n/a | n/a | Always | Risk-graded |
| Adversarial incremental-drift bound | No | No | No | Yes (budget) |

B2 is a structural check plus a windowed z-score (4σ, three consecutive exceedances, window 20). Base has B1's detection surface with the full agent loop and manual approval on every fired event. Full is the real Tier-1 monitor and the real risk gate. Metrics: event-level precision, recall and F1 per class with a 5-event tolerance, mean detection delay, an illustrative cost in op-units (structural check 0.2, statistical check 0.5, agent loop 40, manual fix 15, quarantine 10; relative weights, not measured hardware cost), and auto-merge eligibility with the shadow-verification outcome modelled as Bernoulli(0.8).

**Table 3. Per-class detection (seed 42).**

| Configuration | Syn P | Syn R | Syn F1 | Sem P | Sem R | Sem F1 | Mean F1 | Flags |
|---|---|---|---|---|---|---|---|---|
| B1 | 1.00 | 1.00 | 1.00 | 0.00 | 0.00 | 0.00 | 0.50 | 12 |
| B2 | 1.00 | 1.00 | 1.00 | 0.00 | 0.00 | 0.00 | 0.50 | 12 |
| Base | 1.00 | 1.00 | 1.00 | 0.00 | 0.00 | 0.00 | 0.50 | 12 |
| Full | 1.00 | 1.00 | 1.00 | 0.57 | 1.00 | 0.73 | 0.86 | 33 |

**Table 4. Latency, cost and robustness summary (seed 42).**

| Metric | B1 | B2 | Base | Full |
|---|---|---|---|---|
| Mean detection delay (events) | 0.00 | 0.00 | 0.00 | 0.92 |
| Projected compute cost (op-units) | 780 | 2220 | 1080 | 3420 |
| Agent invocations | n/a (no agent) | n/a (no agent) | 12 | 33 |
| Mean detection F1 (2 classes) | 0.50 | 0.50 | 0.50 | 0.86 |
| Adversarial sequence: step flagged / 20 | n/a | not flagged | not exposed (no HTTP 400) | step 2 |
| Auto-merge eligible / detected (syntactic) | n/a | n/a | 0 / 12 (always manual) | 10 / 12 (83%) |

**Table 5. The full system over seeds 1 to 20.**

| Full system, 20 seeds | mean +/- sd | min | max |
|---|---|---|---|
| Agent invocations | 33.3 +/- 5.7 | 26 | 47 |
| Semantic precision | 0.60 +/- 0.16 | 0.34 | 0.86 |
| Semantic recall | 0.99 +/- 0.03 | 0.92 | 1.00 |
| Mean detection F1 (2 classes) | 0.87 +/- 0.06 | 0.76 | 0.96 |
| Mean detection delay (events) | 1.09 +/- 0.14 | 0.83 | 1.38 |
| Projected cost (op-units) | 3432 +/- 229 | 3140 | 3980 |
| Auto-merge eligible fraction | 0.84 +/- 0.12 | 0.58 | 1.00 |
| Adversarial step flagged (Full) | 2.3 +/- 0.5 | 2 | 3 |
| Seeds where B2 flags the adversarial ramp | 12 of 20 |  |  |

What the results show:

- B1, B2 and Base detect every syntactic event and, by construction, no semantic event: mean F1 0.50. The full system raises it to 0.86 at seed 42 (0.87 ± 0.06 over 20 seeds) at about 3.2 times the projected cost of Base (3420 against 1080 op-units), because a continuous check runs on every response and the agent is invoked for semantic candidates too.
- The precision of the semantic class is the weak point: 0.57 at seed 42 and **0.34 to 0.86 across seeds**, at recall of about 1.00. The operating point is deliberately recall-favouring, because a missed semantic drift is worse than an extra agent run that a person reviews anyway. A single seed is one point; quote Table 5.
- The 20-step ramp is flagged by the full system at step 2 or 3. B2's windowed z-score flags it in 12 of the 20 seeds, so "B2 never flags it" does not hold in general.
- Auto-merge eligibility is 0.84 ± 0.12 of detected syntactic incidents. It depends on the modelled 0.8 verification pass rate, not on a measured model pass rate.

**Table 6. B2 window size is a free parameter of that baseline (seed 42).**

| B2 window | Sem P | Sem R | Mean F1 | Adversarial step flagged |
|---|---|---|---|---|
| 10 | 0.00 | 0.00 | 0.50 | not flagged |
| 20 | 0.00 | 0.00 | 0.50 | not flagged |
| 50 | 0.00 | 0.00 | 0.50 | not flagged |

The CUSUM parameters ($k=1\sigma$, $h=6\sigma$) are chosen by `python -m benchmark.tune` on seeds 1000 to 1009 with a stated rule (highest semantic F1 among grid points with recall at least 0.95), never on the reporting seed.

### 7.2 Multi-field payloads

A payload with three numeric fields of different scales plus string, boolean and null fields. Events: one field drifts, two fields drift together, a rename with a 2.5 to 4 sd shift in the same event, and a rename with a 10 to 14 sd jump in the same event. The default single-field monitor (watching `amount` only) is compared with the multi-field monitor.

**Table 7. Multi-field payloads (seed 42, and the mean over 20 seeds).**

| Metric | Single-field | Multi-field | Single-field, mean of 20 seeds | Multi-field, mean +/- sd of 20 seeds |
|---|---|---|---|---|
| Semantic recall: one field drifts | 0.00 | 1.00 | 0.34 | 0.98 +/- 0.05 |
| Semantic recall: two fields drift together | 1.00 | 1.00 | 0.69 | 1.00 +/- 0.00 |
| Semantic recall: rename + 2.5-4 sd shift in one event | 0.33 | 1.00 | 0.27 | 1.00 +/- 0.00 |
| Semantic recall: rename + 10-14 sd jump in one event | 0.33 | 1.00 | 0.43 | 1.00 +/- 0.00 |
| Semantic recall: all drift events | 0.38 | 1.00 | 0.43 | 0.99 +/- 0.02 |
| Semantic precision | 0.50 | 0.36 | 0.56 | 0.47 +/- 0.09 |
| False semantic flags | 6 | 28 | 7 | 19 +/- 6 |
| Drifting fields correctly named | 0.67 | 0.91 | 0.79 | 0.90 +/- 0.02 |
| Rename + shift reported as one incident | 0.00 | 0.00 | 0.00 | 0.00 +/- 0.00 |
| Rename + large jump reported as one incident | 0.00 | 1.00 | 0.00 | 1.00 +/- 0.00 |
| Separate syntactic flags | 6 | 3 | 6 | 3 +/- 0 |
| Agent invocations | 18 | 47 | 20 | 38 +/- 6 |

- A single-field monitor misses most drift in fields it does not watch (recall 0.38 at seed 42); the multi-field monitor finds it (1.00).
- The price is false alarms: three CUSUMs instead of one raise about 19 false semantic flags per run against about 7 (precision 0.47 against 0.56 on average).
- A rename plus a large jump becomes **one** combined incident every time. A rename plus a subtle shift is **two** incidents: one event cannot push the CUSUM over its threshold, so the structure is reported first and the value a few events later. The multi-field monitor's recall is 1.00 in both cases.

### 7.3 Live-system validation

`python -m harness.run` runs each scenario N times against a local mock vendor and writes raw JSON per trial plus a summary: latency spread (`T_total`, `T_LLM`, `T_middleware`), success rate, gate route, and measured detection steps against the closed form. It never touches GitHub and never merges anything. `--pause` waits between model calls to stay under an API rate limit, so a retry delay cannot show up as engine time.

**Slow incremental drift (no model call).**

**Table 8. Adversarial incremental drift: measured step against the closed form (10 trials per rate).**

| delta / request | N | Measured step | Closed-form step | All match | Local CUSUM first alarm | Overhead (ms/request) |
|---|---|---|---|---|---|---|
| 1.5 | 10 | 12 | 12 | yes | 12 | 0.0571 +/- 0.0308 (min 0.0441, max 0.1492) |
| 3.0 | 10 | 7 | 8 | NO | 7 | 0.0500 +/- 0.0031 (min 0.0458, max 0.0558) |
| 6.0 | 10 | 5 | 5 | yes | 5 | 0.0533 +/- 0.0018 (min 0.0497, max 0.0566) |

The `delta = 6` trajectory equals $3n^2-2n$ exactly for $n=1,\dots,20$ and trips at step 5. At `delta = 3` the monitor trips one step before the unclipped closed form, because the first term ($3-5=-2$) is clipped to zero; the difference is a modelling difference, not rounding. The monitor's own cost is far below a model call: under 0.1 ms per response (0.02 to 0.06 ms across runs, depending on machine load).

**The real model, end to end (Gemini 2.5 Flash, temperature 0, 10 trials per scenario).**

**Table 10. Model-backed scenarios: repair time and gate route.**

| Scenario | N | Success | T_total (s) | T_LLM (s) | T_middleware (s) | Gate route |
|---|---|---|---|---|---|---|
| syntactic | 10 | 10/10 | 1.334 +/- 0.096 (min 1.180, max 1.494) | 1.198 +/- 0.090 (min 1.051, max 1.316) | 0.136 +/- 0.015 (min 0.127, max 0.178) | auto_merge x10 |
| semantic x100 | 10 | 10/10 | 1.495 +/- 0.706 (min 1.144, max 3.604) | 1.194 +/- 0.258 (min 1.002, max 1.937) | 0.301 +/- 0.456 (min 0.126, max 1.667) | confirm x10 |
| semantic x2 | 10 | 10/10 | 1.242 +/- 0.063 (min 1.124, max 1.326) | 1.102 +/- 0.060 (min 0.986, max 1.184) | 0.141 +/- 0.009 (min 0.132, max 0.164) | confirm x10 |
| semantic x1.1 | 10 | 10/10 | n/a | n/a | n/a | none x10 |

**Table 11. Semantic drift by magnitude.**

| Scale | N | Detected | Expected | Success | Held for approval | T_total (s) |
|---|---|---|---|---|---|---|
| 100.0 | 10 | 10/10 | yes | 10/10 | 10/10 | 1.495 +/- 0.706 (min 1.144, max 3.604) |
| 2.0 | 10 | 10/10 | yes | 10/10 | 10/10 | 1.242 +/- 0.063 (min 1.124, max 1.326) |
| 1.1 | 10 | 0/10 | no | 10/10 | 0/10 | n/a |

- Every syntactic repair (10 of 10) was verified by the dry run and routed to `auto_merge`. Every detected semantic case (20 of 20, at 100x and 2x) was verified and routed to `confirm`, held for approval and never replayed. A 1.1x shift is below the detection boundary and was correctly not flagged (10 of 10).
- A repair takes 1.2 to 1.5 s on average; the model is about 90% of a syntactic repair and the engine about 0.14 s. One 100x trial took 3.6 s (model 1.9 s, engine 1.7 s) and pulls that mean up.
- This validates the pipeline end to end against a mock vendor. It is a small sample (10 trials per scenario) and says nothing about a real vendor's behaviour.

Full tables and provenance: [`docs/results.md`](docs/results.md) and [`docs/live-results.md`](docs/live-results.md).

---

## 8. Demonstration and governance panel

The following sequence of images demonstrates AutoHeal.ai in action, from detecting an API failure in a mock SaaS application to autonomously generating and proposing a fix.

### 8.1 The Consumer Application (Mock SaaS)

The user interacts with our mock SaaS dashboard, preparing to make a payment.
![mock saas dashboard](/images/f1.png)

When the user navigates to the payment gateway, everything appears normal.
![mock saas payment gateway](/images/f2.png)

However, when the user attempts to process the payment, a sudden HTTP 400 Schema Drift Error occurs. This happens because the vendor API schema has changed unexpectedly without our knowledge.
![mock saas payment gateway ERROR](/images/f3.png)

### 8.2 AutoHeal.ai Interception and Diagnosis

Behind the scenes, AutoHeal.ai intercepts this failure. Here is the dashboard server before the error occurs, monitoring the system:
![dashboard server before api error](/images/b1.png)

Once the HTTP 400 error is caught, the LangGraph agent powered by LLM immediately steps in to diagnose the drift. It fetches the new vendor OpenAPI documentation and analyzes the differences.
![dashboard server while llm detects and diagnosing the error](/images/b2.png)

### 8.3 Autonomous Patch Generation and Review

AutoHeal.ai successfully identifies the schema mismatch. It generates a detailed report outlining the exact difference between the old and new schemas, streaming the findings to the dashboard for maintainer review.
![dashboard server after llm finding the error and reporting the difference in schema and waiting for maintainer approval](/images/b3.png)

Alongside the schema diff, it also provides the required code changes (`transform_payload` function) to heal the integration. The system halts and waits for the maintainer to verify the dry-run results and approve the code changes.
![dashboard server after llm finding the error and reporting the difference in code, waiting for maintainer to open github for PR approval](/images/b4.png)

### 8.4 GitOps Workflow: PR Creation

The maintainer reviews the changes in the dashboard and clicks "Approve & Open PR". AutoHeal.ai automatically creates a new branch and pushes a Pull Request to the GitHub repository containing the fix.
![github webpage waiting for maintainer approval](/images/b5.png)

### 8.5 Seamless Recovery

With the PR merged and the new code deployed, the consumer application successfully processes the payment. The integration recovers without manual intervention.
![mock saas payment success](/images/f4.png)

### 8.6 Governance panel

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

## 9. Discussion: validity, limitations, ethics

### 9.1 Threats to validity

**Internal.**
- The CUSUM parameters are tuned on the same generator family used for evaluation, though on separate seeds.
- In the benchmark a person is modelled as an oracle who confirms the true new baseline after each semantic candidate; a real reviewer would be noisier.
- B2's window size is not specified by the baseline it represents; Table 6 shows the sensitivity.
- Auto-merge eligibility rests on a modelled 0.8 shadow-verification pass rate, and the cost model uses illustrative op-units.
- Algorithm 1's re-centring bias (Section 5) inflates false alarms and is part of the reported results.

**External.**
- The benchmark is one synthetic payload family with a single watched numeric field by default; real vendor payloads have many fields (Section 7.2 is a first step).
- The live runs use one reference vendor and 10 trials per scenario.
- Python's `random` streams are only guaranteed stable for a given Python version, so a different version can give slightly different numbers.

### 9.2 Limitations

- The code sandbox is **not** an OS-level sandbox. Generated code runs inside the host Python process, so it cannot be forcibly stopped (an infinite loop will hang the process) and a flaw in the checks would give it full access.
- Shadow verification proves shape, not meaning, which is why semantic fixes always need a person.
- The cumulative budget needs a person to confirm the baseline; an unattended deployment would stay in forced review once it trips.
- There is no probabilistic bound on the worst-case error of the auto-merge tier.
- Tenant scoping is not authentication (Section 10).

### 9.3 Ethical considerations

The one place where behaviour changes beyond adding a trigger is letting a subset of fixes bypass the manual approval click. The rule that semantic drift is never eligible is therefore a hard invariant, enforced in the gate and again in GitOps, and covered by tests; it is not a tunable default. The same trigger and auto-merge path that close a real blind spot could silently reinterpret financial or location data if that restriction were removed or misconfigured. For that reason auto-merge is opt-in, the gate fails closed, the active policy is served and stored with each decision, and a bounded rollback window limits the damage of a wrong merge.

---

## 10. Multi-tenant deployment

When one deployment serves several consumer applications or vendor relationships, data is scoped per tenant so one tenant's schema diffs, incidents and budget are never shown to another's dashboard.

- A request belongs to the tenant named in the `X-Tenant-ID` header, or the `?tenant=` query parameter (for `EventSource`, which cannot set headers). With neither, it is the `default` tenant, so a single-tenant setup needs no change. Ids are 1 to 64 letters, digits, `-` or `_`.
- Scoped per tenant: incidents and their detail, the pending-approval queue, rollback candidates and `POST /api/rollback/{pr}`, the Tier-1 monitor and cumulative budget (including `Confirm baseline`), the "latest incident" used by `/api/approve-pr`, and the live event feed. Another tenant's incident or PR answers `404` / `409`, exactly as an unknown one would.
- The dashboard and the demo payment page accept `?tenant=<id>` and use a tenant-specific broadcast channel, so two tenants' tabs in one browser do not hear each other.

> **This is scoping, not authentication.** The tenant id is taken from the request. Put the server behind a gateway that authenticates callers and sets `X-Tenant-ID`, otherwise anyone can claim any tenant id. GitHub credentials (`GITHUB_TOKEN`, `GITHUB_REPO_NAME`) and the policy settings are still shared by all tenants.

---

## 11. Configuration

Copy `backend/.env.example` to `backend/.env` and set the values you need.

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
| `PORT` | `8000` for the mock vendor, `8001` for the dashboard server | Listening port of whichever process reads it |

The active settings are served at `GET /api/policy` and a snapshot is stored with every gate decision.

---

## 12. Reproducibility and availability

Everything below runs from a fresh clone after `pip install -r requirements.txt`. The same unit-test command runs in CI on every push and pull request.

| Goal | Command | Needs |
|------|---------|-------|
| Unit tests | `python -m unittest discover -s tests -t . -v` | nothing |
| Benchmark tables | `python -m benchmark.run --report docs/results.md` | nothing (standard library) |
| How the CUSUM parameters were chosen | `python -m benchmark.tune` | nothing |
| Adversarial live scenarios | `python -m harness.run --scenarios adversarial --trials 10` | nothing |
| Plumbing check of the model-backed scenarios | `python -m harness.run --stub-llm --trials 3` | nothing |
| Model-backed live scenarios | `python -m harness.run --trials 10 --pause 7` | `GEMINI_API_KEY` |
| Regenerate the live results file | `python -m harness.report --results <run>/results.json` | a harness run |
| False alarms on a stationary stream (Algorithm 1 bias) | `python -m benchmark.bias` | nothing |
| Latency per incident | `python backend/latency_report.py --last 10` | an audit DB |

The benchmark writes `table3`, `table4`, `multiseed`, `sensitivity` and `multifield` (markdown and CSV) to `benchmark/results/`; `--report` also writes one consolidated file. A test checks that the tables quoted in this README match the generated `docs/` files.

---

## 13. API reference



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

## 14. Repository structure and technology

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

- **Agent framework:** [LangGraph](https://github.com/langchain-ai/langgraph) [9]
- **LLM:** Google Gemini 2.5 Flash [10] via LangChain, temperature 0
- **Backend:** [FastAPI](https://fastapi.tiangolo.com/) with Uvicorn; SQLite audit log; [PyGithub](https://pygithub.readthedocs.io/) for GitOps
- **Frontend:** React 18 (CDN) with Tailwind CSS and Prism.js for the dashboard; Vite and React for the demo application

---

## 15. References

1. OpenAPI Initiative, "OpenAPI Specification v3.1.0," 2021. https://spec.openapis.org/
2. S. Schelter, D. Lange, P. Schmidt, M. Celikel, F. Biessmann and A. Grafberger, "Automating Large-Scale Data Quality Verification," *Proc. VLDB Endow.*, vol. 11, no. 12, pp. 1781-1794, 2018.
3. E. S. Page, "Continuous Inspection Schemes," *Biometrika*, vol. 41, no. 1/2, pp. 100-115, 1954.
4. J. Gama, I. Zliobaite, A. Bifet, M. Pechenizkiy and A. Bouchachia, "A Survey on Concept Drift Adaptation," *ACM Computing Surveys*, vol. 46, no. 4, article 44, 2014.
5. J. O. Kephart and D. M. Chess, "The Vision of Autonomic Computing," *IEEE Computer*, vol. 36, no. 1, pp. 41-50, 2003.
6. D. Weyns, "Software Engineering of Self-Adaptive Systems: An Organized Tour and Future Challenges," *Handbook of Software Engineering*, Springer, 2020.
7. D. Ghosh, R. Sharman, H. R. Rao and S. Upadhyaya, "Self-Healing Systems: Survey and Synthesis," *Decision Support Systems*, vol. 42, no. 4, pp. 2164-2185, 2007.
8. K. Gama and D. Donsez, "A Self-Healing Component Sandbox for Untrustworthy Third Party Code Execution," in *Component-Based Software Engineering (CBSE 2010)*, LNCS vol. 6092, Springer, 2010.
9. LangChain, Inc., "LangGraph: Building Language Agents as Graphs," 2024. https://github.com/langchain-ai/langgraph
10. Google, "Gemini API Documentation," 2024. https://ai.google.dev/

---

## License

MIT
