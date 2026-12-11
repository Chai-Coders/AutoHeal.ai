"""
Multi-field scenarios: a payload with several numeric fields of different scales plus
string, boolean and null fields.

Each drift event is one of:
    single       one numeric field shifts by 2.5 to 4.0 of its own sd (persistently)
    multi        two numeric fields shift in the same event
    mixed        a structural rename and a 2.5 to 4.0 sd shift in the same event
    mixed_large  a structural rename and a 10 to 14 sd jump (e.g. a unit change) in the same event

A shift of a few sd contributes less than the CUSUM threshold in a single event, so a
subtle "mixed" drift is seen as two incidents (structure first, value a few events later);
only a large jump can be reported as one combined incident.

The default single-field monitor (watching `amount` only) is compared with the
multi-field monitor (one CUSUM and one budget per numeric field). As in the main
benchmark, a human reviews every semantic candidate and confirms the true new baselines.
"""
import random
import statistics

from tier1_monitor import Tier1Monitor

from . import detectors, generator, metrics
from .detectors import Flag
from .generator import TrueEvent

N_EVENTS = 3000
FIELDS = {"amount": (100.0, 10.0), "fee": (5.0, 0.5), "qty": (20.0, 2.0)}    # mean, sd
N_SINGLE, N_MULTI, N_MIXED, N_MIXED_LARGE = 6, 4, 3, 3
LARGE_JUMP_SD = (10.0, 14.0)
MAX_LEVEL_SD = 6.0
MAX_LEVEL_SD_LARGE = 16.0


def generate(seed: int):
    """ Returns (events, truth, levels) where levels[i] is {field: true mean} at step i+1. """
    rng = random.Random(seed + 7_000_003)
    plan = dict(generator.schedule(rng, N_EVENTS, N_SINGLE + N_MULTI + N_MIXED + N_MIXED_LARGE, 0))
    kinds = (["single"] * N_SINGLE + ["multi"] * N_MULTI + ["mixed"] * N_MIXED
             + ["mixed_large"] * N_MIXED_LARGE)
    rng.shuffle(kinds)
    steps = sorted(plan)
    kind_at = dict(zip(steps, kinds))

    level = {f: m for f, (m, _) in FIELDS.items()}
    events, truth, levels, renames = [], [], [], 0
    for step in range(1, N_EVENTS + 1):
        kind = kind_at.get(step)
        if kind:
            count = 2 if kind == "multi" else 1
            drifting = tuple(sorted(rng.sample(list(FIELDS), count)))
            large = kind == "mixed_large"
            for field in drifting:
                mean, sd = FIELDS[field]
                size = LARGE_JUMP_SD if large else generator.SEMANTIC_OFFSET_SIGMA
                jump = rng.uniform(*size) * sd * rng.choice((-1, 1))
                limit = (MAX_LEVEL_SD_LARGE if large else MAX_LEVEL_SD) * sd
                if abs(level[field] + jump - mean) > limit:
                    jump = -jump
                level[field] += jump
            if kind in ("mixed", "mixed_large"):
                renames += 1
            truth.append(TrueEvent(step, "semantic", drifting, kind))
        id_field = "user_id" if renames == 0 else f"user_id_v{renames}"
        event = {id_field: rng.randint(1, 10**6)}
        for field, (_, sd) in FIELDS.items():
            event[field] = round(rng.gauss(level[field], sd), 4)
        event.update({"status": "ok", "paid": True, "note": None, "ts": step})
        events.append(event)
        levels.append(dict(level))
    return events, truth, levels


def _params():
    k = {f: detectors.K_SIGMA * sd for f, (_, sd) in FIELDS.items()}
    h = {f: detectors.H_SIGMA * sd for f, (_, sd) in FIELDS.items()}
    mu0 = {f: m for f, (m, _) in FIELDS.items()}
    return k, h, mu0


def single_field_monitor() -> Tier1Monitor:
    """ The default deployment: one numeric field (`amount`). """
    k, h, mu0 = _params()
    return Tier1Monitor(field_path="amount", k=k["amount"], h=h["amount"], mu0=mu0["amount"])


def multi_field_monitor() -> Tier1Monitor:
    k, h, mu0 = _params()
    return Tier1Monitor(fields=list(FIELDS), k=k, h=h, mu0=mu0)


def run(monitor: Tier1Monitor, events: list, levels: list) -> list:
    flags = []
    for step, event in enumerate(events, start=1):
        c = monitor.observe(event)
        if c is None:
            continue
        fields = tuple(sorted(f["path"] for f in c.detail.get("fields", [])))
        flags.append(Flag(step, c.drift_type, c.source, c.budget_exceeded, fields,
                          tuple(c.detail.get("components", ()))))
        if c.drift_type == "semantic":
            monitor.confirm_baseline(mu0=levels[step - 1])      # the reviewing human confirms the true baselines
    return flags


def evaluate(flags: list, truth: list) -> dict:
    """ Semantic recall per event kind, precision, field coverage and the combined-incident rate. """
    sem = sorted((f for f in flags if f.cls == "semantic"), key=lambda f: f.step)
    used, matched = set(), {}
    for event in sorted(truth, key=lambda t: t.step):
        for i, flag in enumerate(sem):
            if i not in used and event.step <= flag.step <= event.step + metrics.TOLERANCE:
                used.add(i)
                matched[event] = flag
                break

    def recall(kind):
        events = [t for t in truth if t.kind == kind]
        return sum(t in matched for t in events) / len(events) if events else 0.0

    covered = [len(set(t.fields) & set(f.fields)) / len(t.fields) for t, f in matched.items() if f.fields]
    def combined_rate(kind):
        events = [t for t in truth if t.kind == kind]
        return (sum(t in matched and "syntactic" in matched[t].components for t in events) / len(events)
                if events else 0.0)

    syn_flags = sum(f.cls == "syntactic" for f in flags)
    return {
        "recall_single": recall("single"), "recall_multi": recall("multi"), "recall_mixed": recall("mixed"),
        "recall_mixed_large": recall("mixed_large"),
        "recall_all": len(matched) / len(truth),
        "precision": len(matched) / len(sem) if sem else 0.0,
        "false_positives": len(sem) - len(matched),
        "field_coverage": statistics.fmean(covered) if covered else 0.0,
        "mixed_as_one_incident": combined_rate("mixed"),
        "mixed_large_as_one_incident": combined_rate("mixed_large"),
        "separate_syntactic_flags": syn_flags,
        "agent_invocations": len(flags),
    }


def compare(seed: int) -> dict:
    events, truth, levels = generate(seed)
    return {
        "single": evaluate(run(single_field_monitor(), events, levels), truth),
        "multi": evaluate(run(multi_field_monitor(), events, levels), truth),
    }


ROWS = (
    ("Semantic recall: one field drifts", "recall_single", 2),
    ("Semantic recall: two fields drift together", "recall_multi", 2),
    ("Semantic recall: rename + 2.5-4 sd shift in one event", "recall_mixed", 2),
    ("Semantic recall: rename + 10-14 sd jump in one event", "recall_mixed_large", 2),
    ("Semantic recall: all drift events", "recall_all", 2),
    ("Semantic precision", "precision", 2),
    ("False semantic flags", "false_positives", 0),
    ("Drifting fields correctly named", "field_coverage", 2),
    ("Rename + shift reported as one incident", "mixed_as_one_incident", 2),
    ("Rename + large jump reported as one incident", "mixed_large_as_one_incident", 2),
    ("Separate syntactic flags", "separate_syntactic_flags", 0),
    ("Agent invocations", "agent_invocations", 0),
)


def table(seed: int, spread_seeds=()) -> list:
    one = compare(seed)
    spread = [compare(s) for s in spread_seeds]
    header = ["Metric", "Single-field", "Multi-field"]
    if spread:
        header += [f"Single-field, mean of {len(spread)} seeds", f"Multi-field, mean +/- sd of {len(spread)} seeds"]
    rows = [header]
    for label, key, digits in ROWS:
        row = [label, f"{one['single'][key]:.{digits}f}", f"{one['multi'][key]:.{digits}f}"]
        if spread:
            s = [r["single"][key] for r in spread]
            m = [r["multi"][key] for r in spread]
            row += [f"{statistics.fmean(s):.{digits}f}",
                    f"{statistics.fmean(m):.{digits}f} +/- {statistics.pstdev(m):.{digits}f}"]
        rows.append(row)
    return rows
