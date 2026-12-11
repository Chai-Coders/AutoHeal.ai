"""
Seeded generator for the drift benchmark.

Stream: N events of one vendor payload {user ref, amount, ts}.
  amount = level + N(0, SIGMA); level starts at MU0.
  syntactic event: the user-identifier field is renamed (user_id -> user_id_v1 -> ...),
                   and stays renamed. The numeric field is untouched.
  semantic event:  the amount level shifts by +/-(2.5 .. 4.0) sigma, persistently,
                   modelling a unit or scale change. Names and types are untouched.
Events are scheduled one per slot at random positions, so they never overlap and are
always more than the matching tolerance apart.

The adversarial sequence is separate: a freshly baselined contract, then a fixed
increment of delta per request for 20 requests.
"""
import random
from dataclasses import dataclass, field

N_EVENTS = 3000
N_SYNTACTIC = 12
N_SEMANTIC = 12
MU0 = 100.0
SIGMA = 10.0                  # noise sd; k = 0.5 sigma and h = 5 sigma give the live k=5, h=50
SEMANTIC_OFFSET_SIGMA = (2.5, 4.0)
FIRST_EVENT_STEP = 100        # leave a quiet warm-up at the start
LAST_MARGIN = 50              # and a quiet tail at the end
MAX_LEVEL_SIGMA = 6.0         # keep the level within +/-6 sigma of MU0

ADVERSARIAL_STEPS = 20
ADVERSARIAL_WARMUP = 30
ADVERSARIAL_DELTA_SIGMA = 3.0  # per-request increment, just under a 4-sigma local threshold


@dataclass(frozen=True)
class TrueEvent:
    step: int          # 1-based index of the first affected event
    cls: str           # "syntactic" | "semantic"
    fields: tuple = ()      # multi-field streams: the numeric fields that drift
    kind: str = ""          # multi-field streams: "single" | "multi" | "mixed"


@dataclass
class Stream:
    events: list = field(default_factory=list)       # one dict per step (index = step - 1)
    truth: list = field(default_factory=list)        # list[TrueEvent]
    levels: list = field(default_factory=list)       # true amount level at each step


def schedule(rng: random.Random, n_events=N_EVENTS, n_syn=N_SYNTACTIC, n_sem=N_SEMANTIC) -> list:
    """ Non-overlapping random steps with random class assignment: [(step, cls), ...] sorted by step. """
    total = n_syn + n_sem
    if total == 0:
        return []
    span = n_events - FIRST_EVENT_STEP - LAST_MARGIN
    slot = span // total
    margin = max(1, slot // 6)
    steps = [FIRST_EVENT_STEP + i * slot + rng.randint(margin, slot - margin) for i in range(total)]
    classes = ["syntactic"] * n_syn + ["semantic"] * n_sem
    rng.shuffle(classes)
    return sorted(zip(steps, classes))


def generate_stream(seed: int, n_events=N_EVENTS, n_syn=N_SYNTACTIC, n_sem=N_SEMANTIC) -> Stream:
    rng = random.Random(seed)
    plan = dict(schedule(rng, n_events, n_syn, n_sem))
    stream = Stream()
    level, renames = MU0, 0
    for step in range(1, n_events + 1):
        cls = plan.get(step)
        if cls == "syntactic":
            renames += 1
        elif cls == "semantic":
            magnitude = rng.uniform(*SEMANTIC_OFFSET_SIGMA) * SIGMA
            sign = rng.choice((-1, 1))
            if abs(level + sign * magnitude - MU0) > MAX_LEVEL_SIGMA * SIGMA:
                sign = -sign
            level += sign * magnitude
        if cls:
            stream.truth.append(TrueEvent(step, cls))
        id_field = "user_id" if renames == 0 else f"user_id_v{renames}"
        stream.events.append({
            id_field: rng.randint(1, 10**6),
            "amount": round(rng.gauss(level, SIGMA), 4),
            "ts": step,
        })
        stream.levels.append(level)
    return stream


def generate_adversarial(seed: int, delta_sigma=ADVERSARIAL_DELTA_SIGMA, steps=ADVERSARIAL_STEPS,
                         warmup=ADVERSARIAL_WARMUP) -> list:
    """ Warm-up at MU0, then amount rises by delta_sigma * SIGMA per request for `steps` requests. """
    rng = random.Random(seed + 1_000_003)
    events = []
    for i in range(warmup + steps):
        n = max(0, i - warmup + 1)          # 0 during warm-up, 1..steps during the ramp
        events.append({
            "user_id": rng.randint(1, 10**6),
            "amount": round(rng.gauss(MU0 + n * delta_sigma * SIGMA, SIGMA), 4),
            "ts": i + 1,
        })
    return events
