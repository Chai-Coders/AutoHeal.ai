"""
Choose the full system's CUSUM parameters.

    python -m benchmark.tune

The parameters (k, h in units of the noise sd) are tuned on separate seeds, never on the
reporting seed, with a declared rule: the highest semantic-class F1 among grid points whose
mean recall is at least MIN_RECALL (recall is favoured, because a missed semantic drift is
worse than an extra agent run that a human reviews anyway).
"""
from tier1_monitor import Tier1Monitor

from . import detectors, generator, metrics

TUNING_SEEDS = tuple(range(1000, 1010))
K_GRID = (0.5, 1.0, 1.5)
H_GRID = (5.0, 6.0, 8.0, 10.0)
MIN_RECALL = 0.95


def evaluate(k_sigma: float, h_sigma: float, seeds=TUNING_SEEDS) -> dict:
    sigma = generator.SIGMA
    totals = {"precision": 0.0, "recall": 0.0, "f1": 0.0, "flags": 0.0}
    for seed in seeds:
        stream = generator.generate_stream(seed)
        monitor = Tier1Monitor(field_path="amount", k=k_sigma * sigma, h=h_sigma * sigma, mu0=generator.MU0)
        flags = []
        for step, event in enumerate(stream.events, start=1):
            candidate = monitor.observe(event)
            if candidate is None:
                continue
            flags.append(detectors.Flag(step, candidate.drift_type, candidate.source, candidate.budget_exceeded))
            if candidate.drift_type == "semantic":
                monitor.confirm_baseline(mu0=stream.levels[step - 1])
        sem = metrics.score(flags, stream.truth, "semantic")
        totals["precision"] += sem.precision
        totals["recall"] += sem.recall
        totals["f1"] += sem.f1
        totals["flags"] += sum(f.cls == "semantic" for f in flags)
    n = len(seeds)
    return {key: value / n for key, value in totals.items()} | {"k": k_sigma, "h": h_sigma}


def grid(seeds=TUNING_SEEDS) -> list:
    return [evaluate(k, h, seeds) for k in K_GRID for h in H_GRID]


def select(rows: list) -> dict:
    eligible = [r for r in rows if r["recall"] >= MIN_RECALL]
    return max(eligible or rows, key=lambda r: r["f1"])


def main():
    rows = grid()
    best = select(rows)
    print(f"Tuning seeds {TUNING_SEEDS[0]}..{TUNING_SEEDS[-1]}, semantic class, mean over seeds")
    print(f"{'k/sigma':>8} {'h/sigma':>8} {'precision':>10} {'recall':>7} {'F1':>6} {'sem flags':>10}")
    for r in rows:
        mark = "  <- selected" if r is best else ""
        print(f"{r['k']:>8} {r['h']:>8} {r['precision']:>10.2f} {r['recall']:>7.2f} {r['f1']:>6.2f} {r['flags']:>10.1f}{mark}")
    print(f"\nSelected: k = {best['k']} sigma, h = {best['h']} sigma (rule: max F1 with recall >= {MIN_RECALL})")


if __name__ == "__main__":
    main()
