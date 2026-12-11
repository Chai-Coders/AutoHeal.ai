"""
Tier-1 drift monitor.

Runs on every vendor response (not only failed ones). Two O(1)-per-event checks,
no model call:

1. Structural fingerprint: the set of flattened field paths. A change raises a
   "syntactic" candidate.
2. Two-sided CUSUM on one numeric field. An alarm raises a "semantic" candidate.

A separate, non-resetting cumulative budget guards against slow incremental drift
that a resetting CUSUM can be walked away from. It uses the same statistic, but
against a fixed, human-confirmed baseline (mu0) and is never reset by an alarm.
Only confirm_baseline() clears it.

Algorithm (per event, CUSUM branch):
    S+ = max(0, S+ + x - target - k)
    S- = min(0, S- + x - target + k)
    alarm if S+ > h or -S- > h  -> target := x, S+ = S- = 0
    otherwise                    -> target := 0.995 * target + 0.005 * x
"""
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

DEFAULT_FIELD = "amount_charged"
DEFAULT_K = 5.0
DEFAULT_H = 50.0
DEFAULT_MU0 = 100.0
RECENTRE_DECAY = 0.995
MAX_CLOSED_FORM_STEPS = 100_000


@dataclass(frozen=True)
class Candidate:
    """ A drift candidate raised by the monitor. """
    drift_type: str          # "syntactic" | "semantic"
    source: str              # "fingerprint" | "cusum" | "budget"
    statistic: float         # statistic that crossed its threshold (0.0 for fingerprint changes)
    step: int                # 1-based index of the event that raised it
    detail: dict = field(default_factory=dict)
    budget_exceeded: bool = False   # cumulative budget has been exceeded (stays True until confirm_baseline)


def closed_form_detection_step(delta: float, k: float, budget: float) -> Optional[int]:
    """
    Predicted detection step for a drift of +delta per request: the smallest n with
        S_n = delta * n * (n + 1) / 2 - k * n  >  budget.
    Returns None if the budget is never exceeded (delta <= 0).

    This is the unclipped sum. The live statistic clips at zero (max(0, .)), so it
    can trip earlier than this when the first terms are negative (e.g. delta=3, k=5).
    """
    if delta <= 0:
        return None
    for n in range(1, MAX_CLOSED_FORM_STEPS + 1):
        if delta * n * (n + 1) / 2 - k * n > budget:
            return n
    return None


def flatten_fields(obj: Any, prefix: str = "") -> frozenset:
    """ Flattened field paths of a JSON object ("a", "a.b", ...). List items share the path "x[]". """
    paths = set()
    if isinstance(obj, dict):
        for key, value in obj.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            paths.add(path)
            paths |= flatten_fields(value, path)
    elif isinstance(obj, list):
        for item in obj:
            paths |= flatten_fields(item, f"{prefix}[]")
    return frozenset(paths)


def _extract_number(response: dict, path: str) -> Optional[float]:
    """ Numeric value at a dotted path, or None if absent / not a number. """
    node = response
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    if isinstance(node, bool) or not isinstance(node, (int, float)):
        return None
    return float(node)


class Tier1Monitor:
    def __init__(
        self,
        field_path: str = DEFAULT_FIELD,
        k: float = DEFAULT_K,
        h: float = DEFAULT_H,
        mu0: Optional[float] = DEFAULT_MU0,
        budget: Optional[float] = None,
    ):
        """
        mu0 is the initial CUSUM reference level and the fixed baseline for the
        cumulative budget. If None, the first numeric observation is used instead.
        budget is the cumulative drift limit; it defaults to h.
        """
        self.field_path = field_path
        self.k = float(k)
        self.h = float(h)
        self.mu0 = mu0
        self.budget = float(h if budget is None else budget)
        self._lock = threading.Lock()
        self.reset()

    @classmethod
    def from_env(cls) -> "Tier1Monitor":
        """ Build from TIER1_FIELD, TIER1_K, TIER1_H, TIER1_MU0, TIER1_BUDGET (all optional). """
        mu0 = os.environ.get("TIER1_MU0")
        budget = os.environ.get("TIER1_BUDGET")
        return cls(
            field_path=os.environ.get("TIER1_FIELD", DEFAULT_FIELD),
            k=float(os.environ.get("TIER1_K", DEFAULT_K)),
            h=float(os.environ.get("TIER1_H", DEFAULT_H)),
            mu0=float(mu0) if mu0 not in (None, "") else DEFAULT_MU0,
            budget=float(budget) if budget not in (None, "") else None,
        )

    def reset(self):
        """ Forget all state (fingerprint, reference level, CUSUM sums, step counter). """
        self.step = 0
        self.observe_count = 0
        self.observe_total_s = 0.0
        self.last_observe_s = 0.0
        self.base_fields: Optional[frozenset] = None
        self.target: Optional[float] = None if self.mu0 is None else float(self.mu0)
        self.s_pos = 0.0
        self.s_neg = 0.0
        self.baseline: Optional[float] = None if self.mu0 is None else float(self.mu0)
        self._clear_budget()

    def _clear_budget(self):
        self.b_pos = 0.0
        self.b_neg = 0.0
        self.budget_exceeded = False
        self._budget_announced = False

    def confirm_baseline(self, mu0: Optional[float] = None):
        """
        Clear the cumulative budget. Human action only: nothing in the monitor
        calls this automatically. If mu0 is given it becomes the new fixed
        baseline; otherwise the existing baseline is kept.
        """
        with self._lock:
            if mu0 is not None:
                self.baseline = float(mu0)
            self._clear_budget()

    def observe(self, response: dict) -> Optional[Candidate]:
        """ Inspect one vendor response body. Returns a Candidate or None. Its own cost is recorded. """
        started = time.perf_counter()
        try:
            return self._observe(response)
        finally:
            elapsed = time.perf_counter() - started
            self.last_observe_s = elapsed
            self.observe_total_s += elapsed
            self.observe_count += 1

    def snapshot(self) -> dict:
        """ Current budget state, for the dashboard's budget meter. """
        return {
            "statistic": max(self.b_pos, -self.b_neg),
            "budget": self.budget,
            "exceeded": self.budget_exceeded,
            "baseline": self.baseline,
            "observed": self.observe_count,
            "overhead_ms": self.overhead_ms(),
        }

    def overhead_ms(self) -> float:
        """ Mean time spent in observe() per response, in milliseconds (the per-request monitoring cost). """
        return 1000.0 * self.observe_total_s / self.observe_count if self.observe_count else 0.0

    def _observe(self, response: dict) -> Optional[Candidate]:
        with self._lock:
            self.step += 1
            fields = flatten_fields(response)
            x = _extract_number(response, self.field_path)
            budget_stat = self._budget(x) if x is not None else None

            if self.base_fields is None:
                self.base_fields = fields
            elif fields != self.base_fields:
                detail = {
                    "added": sorted(fields - self.base_fields),
                    "removed": sorted(self.base_fields - fields),
                }
                self.base_fields = fields
                if budget_stat is not None:
                    self._budget_announced = True
                return Candidate(
                    "syntactic", "fingerprint", 0.0, self.step, detail, self.budget_exceeded
                )

            if x is None:
                return None
            candidate = self._cusum(x)
            if candidate is not None:
                if budget_stat is not None:
                    candidate.detail["budget_statistic"] = budget_stat
                    self._budget_announced = True
                return candidate
            if budget_stat is not None:
                self._budget_announced = True
                detail = {"value": x, "baseline": self.baseline}
                return Candidate(
                    "semantic", "budget", budget_stat, self.step, detail, True
                )
            return None

    def _budget(self, x: float) -> Optional[float]:
        """
        Accumulate the non-resetting budget. Returns the statistic on the step
        where the budget is first exceeded, otherwise None.
        """
        if self.baseline is None:
            self.baseline = x
        self.b_pos = max(0.0, self.b_pos + x - self.baseline - self.k)
        self.b_neg = min(0.0, self.b_neg + x - self.baseline + self.k)
        if self.b_pos > self.budget or -self.b_neg > self.budget:
            self.budget_exceeded = True
            if not self._budget_announced:
                return self.b_pos if self.b_pos > self.budget else self.b_neg
        return None

    def _cusum(self, x: float) -> Optional[Candidate]:
        if self.target is None:
            self.target = x

        self.s_pos = max(0.0, self.s_pos + x - self.target - self.k)
        self.s_neg = min(0.0, self.s_neg + x - self.target + self.k)

        if self.s_pos > self.h or -self.s_neg > self.h:
            up = self.s_pos > self.h
            statistic = self.s_pos if up else self.s_neg
            detail = {"value": x, "reference": self.target, "direction": "up" if up else "down"}
            self.target = x
            self.s_pos = 0.0
            self.s_neg = 0.0
            return Candidate(
                "semantic", "cusum", statistic, self.step, detail, self.budget_exceeded
            )

        self.target = RECENTRE_DECAY * self.target + (1 - RECENTRE_DECAY) * x
        return None
