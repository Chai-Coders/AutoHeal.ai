"""
False alarms on a stationary stream (no drift at all): Algorithm 1 as written against a
variant that keeps the CUSUM reference at the true mean after an alarm.

    python -m benchmark.bias            # 100 seeds
    python -m benchmark.bias --seeds 20

Algorithm 1 sets the reference to the single sample that alarmed (tau <- x) and re-centres
it only by a 0.995 decay, so the reference stays off by one noisy sample for hundreds of
events and the CUSUM keeps alarming. Holding the reference at the true mean is not
something a deployment can do; it is the baseline the theory assumes.
"""
import argparse
import random
import statistics

from tier1_monitor import Tier1Monitor

from . import generator

N_EVENTS = 3000
PARAMS = ((0.5, 5.0), (1.0, 6.0))      # (k, h) in noise standard deviations


def stationary_alarms(k_sigma: float, h_sigma: float, hold_reference: bool, seed: int, n: int = N_EVENTS) -> int:
    sigma = generator.SIGMA
    rng = random.Random(seed)
    monitor = Tier1Monitor(field_path="a", k=k_sigma * sigma, h=h_sigma * sigma, mu0=generator.MU0)
    alarms = 0
    for _ in range(n):
        candidate = monitor.observe({"a": rng.gauss(generator.MU0, sigma)})
        if candidate is not None and candidate.source == "cusum":
            alarms += 1
            if hold_reference:
                monitor._states["a"].target = generator.MU0      # diagnostic only: not available in a deployment
    return alarms


def compare(seeds: int) -> list:
    rows = [["k / sigma", "h / sigma", "Algorithm 1 (reference set to the alarming sample)",
             "Reference held at the true mean"]]
    for k, h in PARAMS:
        literal = statistics.fmean(stationary_alarms(k, h, False, s) for s in range(seeds))
        held = statistics.fmean(stationary_alarms(k, h, True, s) for s in range(seeds))
        rows.append([f"{k:g}", f"{h:g}", f"{literal:.1f}", f"{held:.1f}"])
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description="False alarms on a stationary stream.")
    parser.add_argument("--seeds", type=int, default=100)
    args = parser.parse_args(argv)
    rows = compare(args.seeds)
    print(f"Mean false alarms per {N_EVENTS} stationary events over {args.seeds} seeds\n")
    print("| " + " | ".join(rows[0]) + " |")
    print("|" + "|".join("---" for _ in rows[0]) + "|")
    for row in rows[1:]:
        print("| " + " | ".join(row) + " |")


if __name__ == "__main__":
    main()
