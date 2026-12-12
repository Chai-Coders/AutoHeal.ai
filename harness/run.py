"""
Run the live scenarios N times and write raw JSON plus a summary table.

    python -m harness.run --trials 10
    python -m harness.run --scenarios adversarial --trials 10
    python -m harness.run --stub-llm --trials 3

Output goes to harness/runs/<timestamp>/ : one JSON file per trial, results.json and summary.md.
"""
import argparse
import json
import os
import sys
import tempfile
import time

from .scenarios import run_adversarial, run_semantic, run_syntactic
from .summary import build_summary
from .vendor import VendorServer

ALL_SCENARIOS = ("syntactic", "semantic", "adversarial")
SEMANTIC_SCALES = (100.0, 2.0, 1.1)       # 100x is unambiguous; 2x and 1.1x probe the detection boundary
ADVERSARIAL_DELTAS = (1.5, 3.0, 6.0)


def load_agent(stub_llm: bool):
    import aegis_agent
    if stub_llm:
        from . import stub_llm as stub
        stub.install(aegis_agent)
    return aegis_agent


def execute(scenarios, trials, agent, vendor, on_trial=None, pause_s: float = 0.0, sleep=time.sleep) -> dict:
    """
    Run every scenario `trials` times. Returns {label: [trial dicts]}.

    pause_s waits after every trial that called the model, to stay under API rate limits (a 429 retry
    would otherwise show up as middleware time and distort the latency split).
    """
    results = {}

    def record(label, make):
        results[label] = []
        for i in range(trials):
            trial = make()
            trial["trial"] = i + 1
            results[label].append(trial)
            if on_trial:
                on_trial(label, trial)
            if pause_s and trial.get("agent_invocations", 0) > 0:
                sleep(pause_s)

    if "syntactic" in scenarios:
        record("syntactic", lambda: run_syntactic(vendor, agent))
    if "semantic" in scenarios:
        for scale in SEMANTIC_SCALES:
            record(f"semantic x{scale:g}", lambda s=scale: run_semantic(vendor, agent, s))
    if "adversarial" in scenarios:
        for delta in ADVERSARIAL_DELTAS:
            record(f"adversarial +{delta:g}", lambda d=delta: run_adversarial(vendor, d))
    return results


def write_outputs(results: dict, out_dir: str, trials: int, stub_llm: bool) -> str:
    os.makedirs(out_dir, exist_ok=True)
    for label, trial_list in results.items():
        slug = label.replace(" ", "_").replace("+", "plus").replace("/", "_")
        for trial in trial_list:
            with open(os.path.join(out_dir, f"{slug}_{trial['trial']:02d}.json"), "w", encoding="utf-8") as f:
                json.dump(trial, f, indent=2, default=str)
    with open(os.path.join(out_dir, "results.json"), "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, default=str)
    summary = build_summary(results, trials, stub_llm)
    with open(os.path.join(out_dir, "summary.md"), "w", encoding="utf-8") as f:
        f.write(summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run the live drift scenarios repeatedly.")
    parser.add_argument("--trials", type=int, default=10, help="trials per scenario (default 10)")
    parser.add_argument("--scenarios", default=",".join(ALL_SCENARIOS),
                        help="comma-separated: syntactic, semantic, adversarial")
    parser.add_argument("--stub-llm", action="store_true", help="use a stub instead of the live model (plumbing check)")
    parser.add_argument("--pause", type=float, default=0.0,
                        help="seconds to wait after each model-backed trial (use about 7 on a 10 requests/minute key)")
    parser.add_argument("--out", default=None, help="output directory (default harness/runs/<timestamp>)")
    args = parser.parse_args(argv)

    scenarios = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    unknown = set(scenarios) - set(ALL_SCENARIOS)
    if unknown:
        parser.error(f"unknown scenarios: {', '.join(sorted(unknown))}")
    needs_llm = bool({"syntactic", "semantic"} & set(scenarios))
    if needs_llm and not args.stub_llm and not os.getenv("GEMINI_API_KEY"):
        parser.error("GEMINI_API_KEY is not set. Set it, use --stub-llm for a plumbing check, "
                     "or run --scenarios adversarial (needs no key).")

    out_dir = args.out or os.path.join(os.path.dirname(__file__), "runs", time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(out_dir, exist_ok=True)

    # a throwaway audit DB, so harness runs never touch the real one; the demo fallback stays off
    os.environ["AUTOHEAL_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="harness-db-"), "audit.db")
    os.environ.pop("AUTOHEAL_DEMO_FALLBACK", None)

    agent = load_agent(args.stub_llm) if needs_llm else None
    with VendorServer() as vendor:
        results = execute(
            scenarios, args.trials, agent, vendor, pause_s=args.pause,
            on_trial=lambda label, t: print(f"[{label}] trial {t['trial']}: success={t['success']}", file=sys.stderr),
        )
    summary = write_outputs(results, out_dir, args.trials, args.stub_llm)
    print(summary)
    print(f"\nRaw JSON and summary written to {out_dir}")


if __name__ == "__main__":
    main()
