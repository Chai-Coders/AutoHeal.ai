"""
Tier-1 drift monitor.

Runs on every vendor response (not only failed ones). Two O(1)-per-event checks,
no model call:

1. Structural fingerprint: the set of flattened field paths. A change raises a
   "syntactic" candidate.
2. Two-sided CUSUM on one numeric field. An alarm raises a "semantic" candidate.

Algorithm (per event, CUSUM branch):
    S+ = max(0, S+ + x - target - k)
    S- = min(0, S- + x - target + k)
    alarm if S+ > h or -S- > h  -> target := x, S+ = S- = 0
    otherwise                    -> target := 0.995 * target + 0.005 * x
"""
import os
import threading
from dataclasses import dataclass, field
from typing import Any, Optional

DEFAULT_FIELD = "amount_charged"
DEFAULT_K = 5.0
DEFAULT_H = 50.0
DEFAULT_MU0 = 100.0
RECENTRE_DECAY = 0.995


@dataclass(frozen=True)
class Candidate:
    """ A drift candidate raised by the monitor. """
    drift_type: str          # "syntactic" | "semantic"
    source: str              # "fingerprint" | "cusum"
    statistic: float         # CUSUM statistic that crossed h (0.0 for fingerprint changes)
    step: int                # 1-based index of the event that raised it
    detail: dict = field(default_factory=dict)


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
    ):
        """
        mu0 is the initial CUSUM reference level. If None, the first numeric
        observation is used as the reference instead.
        """
        self.field_path = field_path
        self.k = float(k)
        self.h = float(h)
        self.mu0 = mu0
        self._lock = threading.Lock()
        self.reset()

    @classmethod
    def from_env(cls) -> "Tier1Monitor":
        """ Build from TIER1_FIELD, TIER1_K, TIER1_H, TIER1_MU0 (all optional). """
        mu0 = os.environ.get("TIER1_MU0")
        return cls(
            field_path=os.environ.get("TIER1_FIELD", DEFAULT_FIELD),
            k=float(os.environ.get("TIER1_K", DEFAULT_K)),
            h=float(os.environ.get("TIER1_H", DEFAULT_H)),
            mu0=float(mu0) if mu0 not in (None, "") else DEFAULT_MU0,
        )

    def reset(self):
        """ Forget all state (fingerprint, reference level, CUSUM sums, step counter). """
        self.step = 0
        self.base_fields: Optional[frozenset] = None
        self.target: Optional[float] = None if self.mu0 is None else float(self.mu0)
        self.s_pos = 0.0
        self.s_neg = 0.0

    def observe(self, response: dict) -> Optional[Candidate]:
        """ Inspect one vendor response body. Returns a Candidate or None. """
        with self._lock:
            self.step += 1
            fields = flatten_fields(response)

            if self.base_fields is None:
                self.base_fields = fields
            elif fields != self.base_fields:
                detail = {
                    "added": sorted(fields - self.base_fields),
                    "removed": sorted(self.base_fields - fields),
                }
                self.base_fields = fields
                return Candidate("syntactic", "fingerprint", 0.0, self.step, detail)

            x = _extract_number(response, self.field_path)
            if x is None:
                return None
            return self._cusum(x)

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
            return Candidate("semantic", "cusum", statistic, self.step, detail)

        self.target = RECENTRE_DECAY * self.target + (1 - RECENTRE_DECAY) * x
        return None
