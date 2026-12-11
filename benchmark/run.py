"""
Run the benchmark and write the results tables.

    python -m benchmark.run                    # seed 42, results in benchmark/results/
    python -m benchmark.run --seed 7 --out /tmp/bench

Outputs (markdown + CSV):
    table3  per-class precision / recall / F1 for every configuration
    table4  latency, cost and robustness summary
    sensitivity  B2 window size (the window is a free parameter of that baseline)
    multiseed    mean +/- sd over many seeds, so a single seed is not mistaken for the typical case
    multifield   several numeric fields: single-field vs multi-field monitor
"""
import argparse
import csv
import os
import platform
import random
import statistics

import risk_gate

from . import detectors, generator, metrics, multifield

CONFIGS = ("B1", "B2", "Base", "Full")
SHADOW_PASS_PROBABILITY = 0.8


def run_configs(stream, b2_window=detectors.DEFAULT_B2_WINDOW) -> dict:
    flags_b1 = detectors.run_b1(stream.events)
    return {
        "B1": flags_b1,
        "B2": detectors.run_b2(stream.events, b2_window),
        "Base": detectors.run_base(stream.events),
        "Full": detectors.run_full(stream.events, stream.levels),
    }


def auto_merge_eligibility(seed: int, flags: list, truth: list) -> tuple:
    """
    For each true syntactic incident the full system detected, draw the modelled dry-run outcome
    as Bernoulli(0.8) and ask the real risk gate. Returns (eligible, detected).
    """
    rng = random.Random(seed + 2)
    pairs, _, _ = metrics.match(flags, truth, "syntactic")
    eligible = 0
    for _, flag in pairs:
        shadow_ok = rng.random() < SHADOW_PASS_PROBABILITY
        decision = risk_gate.decide("syntactic", shadow_ok, flag.budget_exceeded, False)
        eligible += decision.route == risk_gate.AUTO_MERGE
    return eligible, len(pairs)


def adversarial_cell(config: str, steps: dict) -> str:
    if config == "B1":
        return "n/a"
    if config == "Base":
        return "not exposed (no HTTP 400)"
    step = steps[config]
    return f"step {step}" if step else "not flagged"


def build_tables(seed: int, b2_window=detectors.DEFAULT_B2_WINDOW) -> dict:
    stream = generator.generate_stream(seed)
    flags = run_configs(stream, b2_window)
    adversarial = detectors.adversarial_flag_steps(generator.generate_adversarial(seed))
    n = len(stream.events)

    table3 = [["Configuration", "Syn P", "Syn R", "Syn F1", "Sem P", "Sem R", "Sem F1", "Mean F1", "Flags"]]
    for cfg in CONFIGS:
        syn = metrics.score(flags[cfg], stream.truth, "syntactic")
        sem = metrics.score(flags[cfg], stream.truth, "semantic")
        table3.append([
            cfg, f"{syn.precision:.2f}", f"{syn.recall:.2f}", f"{syn.f1:.2f}",
            f"{sem.precision:.2f}", f"{sem.recall:.2f}", f"{sem.f1:.2f}",
            f"{(syn.f1 + sem.f1) / 2:.2f}", str(len(flags[cfg])),
        ])

    eligible, detected = auto_merge_eligibility(seed, flags["Full"], stream.truth)
    header = ["Metric"] + list(CONFIGS)
    table4 = [header,
              ["Mean detection delay (events)"] + [f"{metrics.mean_delay(flags[c], stream.truth):.2f}" for c in CONFIGS],
              ["Projected compute cost (op-units)"] + [f"{metrics.cost(c, n, len(flags[c])):.0f}" for c in CONFIGS],
              ["Agent invocations", "n/a (no agent)", "n/a (no agent)", str(len(flags["Base"])), str(len(flags["Full"]))],
              ["Mean detection F1 (2 classes)"] + [f"{metrics.mean_f1(flags[c], stream.truth):.2f}" for c in CONFIGS],
              ["Adversarial sequence: step flagged / 20"] + [adversarial_cell(c, adversarial) for c in CONFIGS],
              ["Auto-merge eligible / detected (syntactic)", "n/a", "n/a",
               f"0 / {len(flags['Base'])} (always manual)",
               f"{eligible} / {detected} ({100 * eligible / detected:.0f}%)" if detected else "0 / 0"]]
    return {"table3": table3, "table4": table4, "flags": flags, "stream": stream}


def sensitivity(seed: int, windows=(10, 20, 50)) -> list:
    rows = [["B2 window", "Sem P", "Sem R", "Mean F1", "Adversarial step flagged"]]
    stream = generator.generate_stream(seed)
    adv = generator.generate_adversarial(seed)
    for w in windows:
        flags = detectors.run_b2(stream.events, w)
        sem = metrics.score(flags, stream.truth, "semantic")
        step = detectors.relative_step(detectors.run_b2(adv, w))
        rows.append([str(w), f"{sem.precision:.2f}", f"{sem.recall:.2f}",
                     f"{metrics.mean_f1(flags, stream.truth):.2f}", f"step {step}" if step else "not flagged"])
    return rows




def multiseed(seeds) -> list:
    """ Key metrics of the full system and B2's adversarial behaviour, mean +/- sd over `seeds`. """
    cols = {k: [] for k in ("flags", "sem_p", "sem_r", "f1", "cost", "delay", "auto", "adv_full", "adv_b2")}
    adv_b2_flagged = 0
    for seed in seeds:
        result = build_tables(seed)
        stream, flags = result["stream"], result["flags"]["Full"]
        sem = metrics.score(flags, stream.truth, "semantic")
        eligible, detected = auto_merge_eligibility(seed, flags, stream.truth)
        adv = detectors.adversarial_flag_steps(generator.generate_adversarial(seed))
        cols["flags"].append(len(flags))
        cols["sem_p"].append(sem.precision)
        cols["sem_r"].append(sem.recall)
        cols["f1"].append(metrics.mean_f1(flags, stream.truth))
        cols["cost"].append(metrics.cost("Full", len(stream.events), len(flags)))
        cols["delay"].append(metrics.mean_delay(flags, stream.truth))
        cols["auto"].append(eligible / detected if detected else 0.0)
        if adv["Full"]:
            cols["adv_full"].append(adv["Full"])
        if adv["B2"]:
            adv_b2_flagged += 1

    def fmt(values, digits=2):
        if not values:
            return "n/a"
        return f"{statistics.fmean(values):.{digits}f} +/- {statistics.pstdev(values):.{digits}f}"

    n = len(list(seeds))
    return [
        ["Full system, %d seeds" % n, "mean +/- sd", "min", "max"],
        ["Agent invocations", fmt(cols["flags"], 1), f"{min(cols['flags'])}", f"{max(cols['flags'])}"],
        ["Semantic precision", fmt(cols["sem_p"]), f"{min(cols['sem_p']):.2f}", f"{max(cols['sem_p']):.2f}"],
        ["Semantic recall", fmt(cols["sem_r"]), f"{min(cols['sem_r']):.2f}", f"{max(cols['sem_r']):.2f}"],
        ["Mean detection F1 (2 classes)", fmt(cols["f1"]), f"{min(cols['f1']):.2f}", f"{max(cols['f1']):.2f}"],
        ["Mean detection delay (events)", fmt(cols["delay"]), f"{min(cols['delay']):.2f}", f"{max(cols['delay']):.2f}"],
        ["Projected cost (op-units)", fmt(cols["cost"], 0), f"{min(cols['cost']):.0f}", f"{max(cols['cost']):.0f}"],
        ["Auto-merge eligible fraction", fmt(cols["auto"]), f"{min(cols['auto']):.2f}", f"{max(cols['auto']):.2f}"],
        ["Adversarial step flagged (Full)", fmt(cols["adv_full"], 1),
         f"{min(cols['adv_full'])}" if cols["adv_full"] else "n/a",
         f"{max(cols['adv_full'])}" if cols["adv_full"] else "n/a"],
        ["Seeds where B2 flags the adversarial ramp", f"{adv_b2_flagged} of {n}", "", ""],
    ]


def to_markdown(rows: list) -> str:
    out = ["| " + " | ".join(rows[0]) + " |", "|" + "|".join("---" for _ in rows[0]) + "|"]
    out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(out)


def write_csv(path: str, rows: list):
    with open(path, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(rows)


REPORT_ORDER = (
    ("table3", "Table 3. Per-class detection on the controlled benchmark"),
    ("table4", "Table 4. Latency, cost and robustness summary"),
    ("multiseed", "Table 5. Full system over many seeds"),
    ("sensitivity", "Table 6. B2 window sensitivity"),
    ("multifield", "Table 7. Multi-field payloads"),
)


def build_report(seed: int, seeds: int, tables: dict) -> str:
    """ One markdown document with every table and the provenance needed to regenerate it. """
    command = f"python -m benchmark.run --seed {seed} --seeds {seeds} --report docs/results.md"
    lines = [
        "# Benchmark results", "",
        "Generated by the command below; do not edit by hand.", "",
        f"    {command}", "",
        f"Python {platform.python_version()}. The generator uses Python's `random` module, whose streams are only "
        "guaranteed stable for a given Python version, so a different version can give slightly different numbers. "
        "Quote the multi-seed table (Table 5), not a single run.", "",
        f"Reporting seed: {seed}. CUSUM parameters were tuned on seeds 1000 to 1009, never on the reporting seed "
        "(`python -m benchmark.tune`).", "",
    ]
    for key, caption in REPORT_ORDER:
        if key in tables:
            lines += [f"## {caption}", "", to_markdown(tables[key]), ""]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run the drift-detection benchmark.")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", default=os.path.join(os.path.dirname(__file__), "results"))
    parser.add_argument("--b2-window", type=int, default=detectors.DEFAULT_B2_WINDOW)
    parser.add_argument("--report", default=None, help="also write one consolidated markdown report to this path")
    parser.add_argument("--seeds", type=int, default=20,
                        help="number of seeds (1..N) for the multi-seed summary; 0 skips it")
    args = parser.parse_args(argv)

    result = build_tables(args.seed, args.b2_window)
    sens = sensitivity(args.seed)
    os.makedirs(args.out, exist_ok=True)
    tables = (("table3", "Per-class detection (seed %d)" % args.seed, result["table3"]),
              ("table4", "Latency, cost and robustness summary (seed %d)" % args.seed, result["table4"]),
              ("sensitivity", "B2 window sensitivity (seed %d)" % args.seed, sens))
    spread = range(1, args.seeds + 1) if args.seeds > 0 else ()
    tables += (("multifield", "Multi-field payloads (seed %d)" % args.seed, multifield.table(args.seed, spread)),)
    if args.seeds > 0:
        tables += (("multiseed", "Spread over seeds 1..%d" % args.seeds, multiseed(range(1, args.seeds + 1))),)
    for name, title, rows in tables:
        write_csv(os.path.join(args.out, f"{name}.csv"), rows)
        text = f"### {title}\n\n{to_markdown(rows)}\n"
        with open(os.path.join(args.out, f"{name}.md"), "w", encoding="utf-8") as f:
            f.write(text)
        print(text)
    if args.report:
        os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as f:
            f.write(build_report(args.seed, args.seeds, {name: rows for name, _, rows in tables}))
        print(f"Report written to {args.report}")
    print(f"Written to {args.out}")


if __name__ == "__main__":
    main()
