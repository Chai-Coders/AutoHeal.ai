"""Matching, precision/recall/F1, detection delay and the op-unit cost model."""
from dataclasses import dataclass

TOLERANCE = 5   # a flag matches a true event of the same class if it lands within [step, step + TOLERANCE]

# illustrative op-units
COST_STRUCTURAL = 0.2
COST_STATISTICAL = 0.5
COST_AGENT_LOOP = 40.0
COST_MANUAL_FIX = 15.0
COST_QUARANTINE = 10.0

CLASSES = ("syntactic", "semantic")


@dataclass
class ClassScore:
    tp: int
    fp: int
    fn: int
    delays: list

    @property
    def precision(self):
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else 0.0

    @property
    def recall(self):
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else 0.0

    @property
    def f1(self):
        p, r = self.precision, self.recall
        return 2 * p * r / (p + r) if p + r else 0.0


def match(flags: list, truth: list, cls: str, tolerance: int = TOLERANCE):
    """ Greedy one-to-one matching of flags to true events of one class. Returns (matched pairs, FP, FN). """
    events = sorted(t.step for t in truth if t.cls == cls)
    mine = sorted((f for f in flags if f.cls == cls), key=lambda f: f.step)
    used, pairs = set(), []
    for step in events:
        for i, flag in enumerate(mine):
            if i not in used and step <= flag.step <= step + tolerance:
                used.add(i)
                pairs.append((step, flag))
                break
    return pairs, len(mine) - len(used), len(events) - len(pairs)


def score(flags: list, truth: list, cls: str, tolerance: int = TOLERANCE) -> ClassScore:
    pairs, fp, fn = match(flags, truth, cls, tolerance)
    return ClassScore(len(pairs), fp, fn, [flag.step - step for step, flag in pairs])


def mean_f1(flags: list, truth: list) -> float:
    return sum(score(flags, truth, c).f1 for c in CLASSES) / len(CLASSES)


def mean_delay(flags: list, truth: list) -> float:
    delays = [d for c in CLASSES for d in score(flags, truth, c).delays]
    return sum(delays) / len(delays) if delays else 0.0


def cost(config: str, n_events: int, n_flags: int) -> float:
    """ Projected op-unit cost of a configuration for a stream with n_flags fired events. """
    structural = COST_STRUCTURAL * n_events
    if config == "B1":
        return structural + COST_MANUAL_FIX * n_flags
    if config == "B2":
        return structural + COST_STATISTICAL * n_events + COST_QUARANTINE * n_flags
    if config == "Base":
        return structural + COST_AGENT_LOOP * n_flags
    if config == "Full":
        return structural + COST_STATISTICAL * n_events + COST_AGENT_LOOP * n_flags
    raise ValueError(f"unknown configuration {config!r}")
