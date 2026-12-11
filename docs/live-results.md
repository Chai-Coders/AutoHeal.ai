# Live-system validation results

Measured against a local mock vendor with the real Tier-1 monitor (no model call), 10 trials per rate, on the development machine.

    python -m harness.run --scenarios adversarial --trials 10

## Table 8. Adversarial incremental drift against the closed form

The vendor adds a fixed `delta` to the reported amount on every request for 20 requests. Reference level `mu0 = 100`, allowance `k = 5`, budget `50`. "Measured step" is the first request at which the cumulative budget is exceeded.

| delta / request | N | Measured step | Closed-form step | All match | Local CUSUM first alarm | Overhead (ms/request) |
|---|---|---|---|---|---|---|
| 1.5 | 10 | 12 | 12 | yes | 12 | 0.0167 +/- 0.0008 (min 0.0158, max 0.0181) |
| 3.0 | 10 | 7 | 8 | NO | 7 | 0.0177 +/- 0.0006 (min 0.0164, max 0.0183) |
| 6.0 | 10 | 5 | 5 | yes | 5 | 0.0187 +/- 0.0007 (min 0.0179, max 0.0204) |

Reading the table:

- For `delta = 6` the recorded trajectory equals `3n^2 - 2n` exactly for `n = 1..20` (`S_5 = 65`, `S_20 = 1160`) and the budget trips at step 5.
- For `delta = 3` the measured step (7) is one earlier than the closed form (8). The monitor accumulates `max(0, .)`: the first term is `3 - 5 = -2`, which is clipped to 0, so `S_7 = 51 > 50`. The closed form has no clipping (`S_7 = 49`). The difference is a modelling difference, not rounding.
- On this ramp the local CUSUM alarms on the same step as the budget, so the budget is not the only mechanism that catches it. The budget's distinct role begins after the local CUSUM has alarmed and reset: it keeps accumulating against the confirmed baseline, so a drift introduced in small steps cannot hide behind the reset. A single 20-step ramp does not exercise that case.
- The overhead column is the monitor's own mean time per observed response, in milliseconds.

## Not measured here

The model-backed scenarios need a Gemini key and are not part of this file:

| Scenario | Command | Status |
|----------|---------|--------|
| Syntactic drift (HTTP 400, agent, auto-merge route) | `python -m harness.run --scenarios syntactic --trials 10` | Needs `GEMINI_API_KEY`; run only with the stub model so far (plumbing check, not a measurement) |
| Semantic drift at 100x, 2x and 1.1x | `python -m harness.run --scenarios semantic --trials 10` | Same |

The stub run verifies that the whole path works end to end (real mock vendor, real monitor, real LangGraph agent, stub model): the syntactic scenario routes to `auto_merge`, the semantic scenarios route to `confirm` and are held for approval, and a 1.1x shift is below the detection boundary (`|99 * 1.1 - 100| - 5 = 3.9 < 50`) and is correctly not flagged.
