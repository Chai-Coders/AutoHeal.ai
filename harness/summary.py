"""Aggregate raw trial dicts into the summary tables."""
import statistics
from collections import Counter


def _spread(values, digits=3):
    values = [v for v in values if v is not None]
    if not values:
        return "n/a"
    if len(values) == 1:
        return f"{values[0]:.{digits}f}"
    return (f"{statistics.fmean(values):.{digits}f} +/- {statistics.pstdev(values):.{digits}f} "
            f"(min {min(values):.{digits}f}, max {max(values):.{digits}f})")


def _rate(trials):
    return f"{sum(1 for t in trials if t['success'])}/{len(trials)}"


def _routes(trials):
    counts = Counter(t.get("route") or "none" for t in trials)
    return ", ".join(f"{route} x{n}" for route, n in sorted(counts.items()))


def md_table(rows):
    out = ["| " + " | ".join(rows[0]) + " |", "|" + "|".join("---" for _ in rows[0]) + "|"]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows[1:]]
    return "\n".join(out)


def latency_table(results: dict) -> str:
    rows = [["Scenario", "N", "Success", "T_total (s)", "T_LLM (s)", "T_middleware (s)", "Gate route"]]
    for name, trials in results.items():
        if name == "adversarial" or name.startswith("adversarial"):
            continue
        rows.append([name, len(trials), _rate(trials), _spread([t.get("t_total_s") for t in trials]),
                     _spread([t.get("t_llm_s") for t in trials]),
                     _spread([t.get("t_middleware_s") for t in trials]), _routes(trials)])
    return md_table(rows)


def adversarial_table(results: dict) -> str:
    rows = [["delta / request", "N", "Measured step", "Closed-form step", "All match", "Local CUSUM first alarm",
             "Overhead (ms/request)"]]
    for name, trials in results.items():
        if not name.startswith("adversarial"):
            continue
        measured = sorted({t["detected_step"] for t in trials}, key=lambda v: (v is None, v))
        local = sorted({t["local_cusum_step"] for t in trials}, key=lambda v: (v is None, v))
        rows.append([
            trials[0]["delta"], len(trials), ", ".join(str(m) for m in measured),
            trials[0]["closed_form_step"], "yes" if all(t["matches_closed_form"] for t in trials) else "NO",
            ", ".join(str(m) for m in local),
            _spread([t["overhead_ms_per_request"] for t in trials], digits=4),
        ])
    return md_table(rows)


def semantic_table(results: dict) -> str:
    rows = [["Scale", "N", "Detected", "Expected", "Success", "Held for approval", "T_total (s)"]]
    for name, trials in results.items():
        if not name.startswith("semantic"):
            continue
        rows.append([trials[0]["scale"], len(trials), f"{sum(t['detected'] for t in trials)}/{len(trials)}",
                     "yes" if trials[0]["expected_detected"] else "no", _rate(trials),
                     f"{sum(t['held_for_approval'] for t in trials)}/{len(trials)}",
                     _spread([t.get("t_total_s") for t in trials])])
    return md_table(rows)


def build_summary(results: dict, trials: int, stub_llm: bool) -> str:
    parts = ["# Live harness summary", ""]
    if stub_llm:
        parts += ["> **Stub LLM:** the agent's model calls were replaced by a stub. Timings and success rates "
                  "below check the plumbing only and are not a measurement of the live model.", ""]
    parts += [f"Trials per scenario: {trials}", ""]
    if any(not n.startswith("adversarial") for n in results):
        parts += ["## Latency and gate route", "", latency_table(results), ""]
    if any(n.startswith("semantic") for n in results):
        parts += ["## Semantic drift by magnitude", "", semantic_table(results), ""]
    if any(n.startswith("adversarial") for n in results):
        parts += ["## Adversarial incremental drift vs closed form", "", adversarial_table(results), ""]
    return "\n".join(parts)
