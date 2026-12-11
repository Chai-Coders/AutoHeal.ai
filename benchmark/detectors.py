"""
The four configurations compared in the benchmark. Each detector consumes the event
stream and returns a list of Flag(step, cls, ...).

  B1    static structural validation: fires only when the field-name set changes.
  B2    structural check + windowed z-score on the amount (4 sigma, persistence-smoothed).
  Base  the deployed base pipeline: same detection surface as B1 (only a field-set
        mismatch, i.e. the vendor's HTTP 400); every flag runs the full agent loop and
        needs manual approval.
  Full  structural fingerprint + CUSUM + cumulative budget (the real Tier1Monitor) with
        the real risk gate deciding auto-merge eligibility.

Simplification, stated explicitly: when the full system flags a semantic candidate, a
human reviews it and confirms the true new baseline (the monitor's confirm_baseline).
The oracle supplies that baseline from the generator's ground truth.
"""
import math
import statistics
from collections import deque
from dataclasses import dataclass

from tier1_monitor import Tier1Monitor

from . import generator

Z_THRESHOLD = 4.0
Z_PERSISTENCE = 3          # consecutive exceedances needed to flag
DEFAULT_B2_WINDOW = 20


@dataclass(frozen=True)
class Flag:
    step: int
    cls: str                 # "syntactic" | "semantic"
    source: str = ""
    budget_exceeded: bool = False
    fields: tuple = ()       # numeric fields reported as drifting (multi-field monitor)
    components: tuple = ()   # ("syntactic", "semantic") for a combined incident


def _fields(event: dict) -> frozenset:
    return frozenset(event)


def run_b1(events: list) -> list:
    """ Static structural validation: a flag whenever the field-name set differs from the last one seen. """
    flags, base = [], None
    for step, event in enumerate(events, start=1):
        fields = _fields(event)
        if base is not None and fields != base:
            flags.append(Flag(step, "syntactic", "fingerprint"))
        base = fields
    return flags


run_base = run_b1   # the base configuration shares B1's detection surface


def run_b2(events: list, window: int = DEFAULT_B2_WINDOW) -> list:
    """ B1's structural check plus a windowed z-score on the amount (persistence-smoothed). """
    flags, base = [], None
    recent = deque(maxlen=window)
    streak = 0
    for step, event in enumerate(events, start=1):
        fields = _fields(event)
        if base is not None and fields != base:
            flags.append(Flag(step, "syntactic", "fingerprint"))
        base = fields

        x = event["amount"]
        if len(recent) == window:
            mean = statistics.fmean(recent)
            sd = statistics.pstdev(recent) or 1e-9
            if abs(x - mean) / sd > Z_THRESHOLD:
                streak += 1
                if streak >= Z_PERSISTENCE:
                    flags.append(Flag(step, "semantic", "zscore"))
                    streak = 0
            else:
                streak = 0
        recent.append(x)
    return flags


# CUSUM parameters in units of the noise sd, chosen by benchmark/tune.py on separate seeds.
K_SIGMA = 1.0
H_SIGMA = 6.0


def make_monitor(k_sigma: float = K_SIGMA, h_sigma: float = H_SIGMA) -> Tier1Monitor:
    # budget defaults to h; mu0 is the true baseline
    return Tier1Monitor(field_path="amount", k=k_sigma * generator.SIGMA, h=h_sigma * generator.SIGMA,
                        mu0=generator.MU0)


def run_full(events: list, levels: list = None) -> list:
    """
    Real Tier1Monitor over the stream. If `levels` (true level per step) is given, every
    semantic candidate is followed by a simulated human confirming the true new baseline.
    """
    monitor = make_monitor()
    flags = []
    for step, event in enumerate(events, start=1):
        candidate = monitor.observe(event)
        if candidate is None:
            continue
        flags.append(Flag(step, candidate.drift_type, candidate.source, candidate.budget_exceeded))
        if candidate.drift_type == "semantic" and levels is not None:
            monitor.confirm_baseline(mu0=levels[step - 1])
    return flags


def first_flag_step(flags: list):
    return flags[0].step if flags else None


def relative_step(flags: list, warmup: int = generator.ADVERSARIAL_WARMUP):
    """ First flagged step counted from the start of the adversarial ramp (1 = first ramp request), or None. """
    ramp = [f.step - warmup for f in flags if f.step > warmup]
    return ramp[0] if ramp else None


def adversarial_flag_steps(events: list, warmup: int = generator.ADVERSARIAL_WARMUP) -> dict:
    """ First flagged step for B2 and Full on an adversarial sequence. """
    return {"B2": relative_step(run_b2(events), warmup), "Full": relative_step(run_full(events), warmup)}
