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

Multi-field mode (opt-in): pass fields=[...] or fields="auto" to run one CUSUM and one
budget per numeric field path. k, h, mu0 and budget may then be dicts keyed by path
("*" is the default entry). Non-numeric values (strings, booleans, nulls, lists) never
reach the CUSUM; track_types=True also raises a syntactic candidate when a field changes
type. If a response changes structure AND a numeric field drifts in the same event, one
combined candidate is returned: drift_type "semantic" (the stricter class), with the
structural diff and every drifting field in detail. The default single-field mode is
unchanged.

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


def _type_name(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if value is None:
        return "null"
    if isinstance(value, dict):
        return "object"
    return "array"


def _scan(obj: Any, prefix: str, typed: bool, paths: set, numbers: dict, in_list: bool = False):
    """ One pass: collect field paths (or "path:type" when typed) and numeric leaves outside lists. """
    if isinstance(obj, dict):
        for key, value in obj.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            paths.add(f"{path}:{_type_name(value)}" if typed else path)
            if not in_list and isinstance(value, (int, float)) and not isinstance(value, bool):
                numbers[path] = float(value)
            _scan(value, path, typed, paths, numbers, in_list)
    elif isinstance(obj, list):
        for item in obj:
            _scan(item, f"{prefix}[]", typed, paths, numbers, True)


def _spec(value: Any, path: str, default: Any = None) -> Any:
    """ A setting that may be a scalar or a dict keyed by field path ("*" = default entry). """
    if isinstance(value, dict):
        return value.get(path, value.get("*", default))
    return value


@dataclass
class _FieldState:
    """ CUSUM and cumulative-budget state of one numeric field. """
    path: str
    k: float
    h: float
    budget: float
    target: Optional[float]
    baseline: Optional[float]
    s_pos: float = 0.0
    s_neg: float = 0.0
    b_pos: float = 0.0
    b_neg: float = 0.0
    exceeded: bool = False
    announced: bool = False

    def clear_budget(self):
        self.b_pos = 0.0
        self.b_neg = 0.0
        self.exceeded = False
        self.announced = False

    @property
    def budget_statistic(self) -> float:
        return max(self.b_pos, -self.b_neg)


class Tier1Monitor:
    def __init__(
        self,
        field_path: str = DEFAULT_FIELD,
        k: Any = DEFAULT_K,
        h: Any = DEFAULT_H,
        mu0: Any = DEFAULT_MU0,
        budget: Any = None,
        fields: Any = None,
        track_types: bool = False,
        joint: Optional[bool] = None,
        exclude: tuple = (),
    ):
        """
        Single-field mode (default): watch field_path. mu0 is the initial CUSUM reference
        level and the fixed baseline for the cumulative budget; if None the first numeric
        observation is used. budget defaults to h.

        Multi-field mode: fields is a list of dotted paths, or "auto" to watch every numeric
        field outside lists (minus `exclude`, a tuple of paths). k, h, mu0 and budget may be
        dicts keyed by path. In "auto" mode a scalar mu0 is ignored: each field starts from
        its first observation unless mu0 has an entry for it.

        track_types: also flag a field whose JSON type changes (number, string, ...).
        joint: run the per-field CUSUM on events that also change structure and return one
        combined candidate. Defaults to True in multi-field mode, False in single-field mode
        (Algorithm 1 skips the CUSUM on a structural-change event).
        """
        self.field_path = field_path
        self._k_spec, self._h_spec, self._mu0_spec, self._budget_spec = k, h, mu0, budget
        self.k = k if isinstance(k, dict) else float(k)
        self.h = h if isinstance(h, dict) else float(h)
        self.mu0 = mu0
        if budget is None:
            self.budget = self.h                      # defaults to h (a dict when h is a dict)
        else:
            self.budget = budget if isinstance(budget, dict) else float(budget)
        self.fields = fields
        self.track_types = track_types
        self.joint = (fields is not None) if joint is None else joint
        self.exclude = tuple(exclude)
        self._lock = threading.Lock()
        self.reset()

    @classmethod
    def from_env(cls) -> "Tier1Monitor":
        """
        Build from TIER1_FIELD, TIER1_K, TIER1_H, TIER1_MU0, TIER1_BUDGET (all optional).

        Multi-field mode: TIER1_FIELDS is a comma-separated list of paths, or "auto" for every
        numeric field; TIER1_EXCLUDE lists paths to skip; TIER1_TRACK_TYPES=1 also flags type
        changes. K, H and BUDGET then apply to every field, so they only suit fields of a
        similar scale (use the constructor with dicts for per-field values). With a field list
        and no TIER1_MU0, each field starts from its first observation.
        """
        mu0 = os.environ.get("TIER1_MU0")
        budget = os.environ.get("TIER1_BUDGET")
        listed = os.environ.get("TIER1_FIELDS", "").strip()
        fields = None
        if listed:
            fields = "auto" if listed.lower() == "auto" else [f.strip() for f in listed.split(",") if f.strip()]
        default_mu0 = None if fields is not None else DEFAULT_MU0
        return cls(
            field_path=os.environ.get("TIER1_FIELD", DEFAULT_FIELD),
            k=float(os.environ.get("TIER1_K", DEFAULT_K)),
            h=float(os.environ.get("TIER1_H", DEFAULT_H)),
            mu0=float(mu0) if mu0 not in (None, "") else default_mu0,
            budget=float(budget) if budget not in (None, "") else None,
            fields=fields,
            track_types=os.environ.get("TIER1_TRACK_TYPES", "") == "1",
            exclude=tuple(f.strip() for f in os.environ.get("TIER1_EXCLUDE", "").split(",") if f.strip()),
        )

    # ---- per-field state -------------------------------------------------

    def _make_state(self, path: str) -> _FieldState:
        auto = self.fields == "auto"
        mu0 = _spec(self._mu0_spec, path) if not (auto and not isinstance(self._mu0_spec, dict)) else None
        h = float(_spec(self._h_spec, path, DEFAULT_H))
        budget = _spec(self._budget_spec, path)
        return _FieldState(
            path=path,
            k=float(_spec(self._k_spec, path, DEFAULT_K)),
            h=h,
            budget=h if budget is None else float(budget),
            target=None if mu0 is None else float(mu0),
            baseline=None if mu0 is None else float(mu0),
        )

    def _tracked_paths(self) -> list:
        if self.fields is None:
            return [self.field_path]
        if self.fields == "auto":
            return []
        return list(self.fields)

    def reset(self):
        """ Forget all state (fingerprint, reference levels, CUSUM sums, budgets, step counter). """
        self.step = 0
        self.observe_count = 0
        self.observe_total_s = 0.0
        self.last_observe_s = 0.0
        self.base_fields: Optional[frozenset] = None
        self._states: dict = {path: self._make_state(path) for path in self._tracked_paths()}

    def _primary(self) -> Optional[_FieldState]:
        return next(iter(self._states.values()), None)

    # Single-field attributes, kept for compatibility: they describe the first tracked field.
    s_pos = property(lambda self: self._primary().s_pos if self._primary() else 0.0)
    s_neg = property(lambda self: self._primary().s_neg if self._primary() else 0.0)
    b_pos = property(lambda self: self._primary().b_pos if self._primary() else 0.0)
    b_neg = property(lambda self: self._primary().b_neg if self._primary() else 0.0)
    target = property(lambda self: self._primary().target if self._primary() else None)
    baseline = property(lambda self: self._primary().baseline if self._primary() else None)

    @property
    def budget_exceeded(self) -> bool:
        """ True if the cumulative budget of ANY tracked field is exceeded. """
        return any(state.exceeded for state in self._states.values())

    def confirm_baseline(self, mu0: Any = None):
        """
        Clear every cumulative budget. Human action only: nothing in the monitor calls
        this automatically. mu0 may be a number (new fixed baseline for every tracked
        field), a dict of path -> number, or None to keep the existing baselines.
        The local CUSUM references are left alone.
        """
        with self._lock:
            for path, state in self._states.items():
                value = _spec(mu0, path) if isinstance(mu0, dict) else mu0
                if value is not None:
                    state.baseline = float(value)
                state.clear_budget()

    # ---- reporting -------------------------------------------------------

    def snapshot(self) -> dict:
        """ Current budget state, for the dashboard's budget meter. The headline numbers are the field closest to its limit. """
        fields = {
            path: {"statistic": st.budget_statistic, "budget": st.budget, "exceeded": st.exceeded,
                   "baseline": st.baseline}
            for path, st in self._states.items()
        }
        lead = max(self._states.values(), key=lambda st: st.budget_statistic / st.budget, default=None)
        default_budget = self.budget if not isinstance(self.budget, dict) else DEFAULT_H
        return {
            "statistic": lead.budget_statistic if lead else 0.0,
            "budget": lead.budget if lead else default_budget,
            "exceeded": self.budget_exceeded,
            "baseline": lead.baseline if lead else None,
            "observed": self.observe_count,
            "overhead_ms": self.overhead_ms(),
            "fields": fields,
        }

    def overhead_ms(self) -> float:
        """ Mean time spent in observe() per response, in milliseconds (the per-request monitoring cost). """
        return 1000.0 * self.observe_total_s / self.observe_count if self.observe_count else 0.0

    # ---- observation -----------------------------------------------------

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

    def _numbers(self, response: dict, scanned: dict) -> dict:
        """ Numeric values of the tracked fields in this response. """
        if self.fields == "auto":
            return {p: x for p, x in scanned.items()
                    if not any(p == e or p.startswith(e + ".") for e in self.exclude)}
        found = {}
        for path in self._states:
            x = _extract_number(response, path)
            if x is not None:
                found[path] = x
        return found

    def _observe(self, response: dict) -> Optional[Candidate]:
        with self._lock:
            self.step += 1
            paths, scanned = set(), {}
            _scan(response, "", self.track_types, paths, scanned)
            fingerprint = frozenset(paths)
            numbers = self._numbers(response, scanned)

            # cumulative budget: every tracked numeric field, on every event
            tripped = []   # (state, statistic) for budgets that exceeded their limit on this event
            for path, x in numbers.items():
                state = self._states.get(path) or self._states.setdefault(path, self._make_state(path))
                statistic = self._budget(state, x)
                if statistic is not None:
                    tripped.append((state, statistic, x))

            structural = None
            if self.base_fields is None:
                self.base_fields = fingerprint
            elif fingerprint != self.base_fields:
                structural = {"added": sorted(fingerprint - self.base_fields),
                              "removed": sorted(self.base_fields - fingerprint)}
                self.base_fields = fingerprint

            if structural is not None and not self.joint:
                for state, _, _ in tripped:
                    state.announced = True
                return Candidate("syntactic", "fingerprint", 0.0, self.step, structural, self.budget_exceeded)

            alarms = [a for a in (self._cusum(self._states[p], x) for p, x in numbers.items()) if a]
            alarmed = {a["path"] for a in alarms}
            tripped_info = {st.path: (stat, x) for st, stat, x in tripped}
            for st, _, _ in tripped:
                st.announced = True
            for alarm in alarms:
                if alarm["path"] in tripped_info:
                    alarm["budget_statistic"] = tripped_info[alarm["path"]][0]

            budget_only = [
                {"path": st.path, "value": x, "baseline": st.baseline, "statistic": stat, "budget_statistic": stat}
                for st, stat, x in tripped if st.path not in alarmed
            ]
            parts = alarms + budget_only

            if not parts:
                if structural is not None:
                    return Candidate("syntactic", "fingerprint", 0.0, self.step, structural, self.budget_exceeded)
                return None
            return self._compose(structural, alarms, budget_only, parts)

    def _compose(self, structural, alarms, budget_only, parts) -> Candidate:
        lead = max(parts, key=lambda a: abs(a["statistic"]))
        if alarms:
            detail = {"value": lead["value"], "reference": lead.get("reference"), "direction": lead.get("direction")}
            if "budget_statistic" in lead:
                detail["budget_statistic"] = lead["budget_statistic"]
            source = "cusum"
        else:
            detail = {"value": lead["value"], "baseline": lead["baseline"]}
            source = "budget"
        detail["field"] = lead["path"]
        detail["fields"] = parts
        detail["components"] = (["syntactic"] if structural is not None else []) + ["semantic"]
        if structural is not None:
            detail.update(structural)
            source = f"fingerprint+{source}"
        exceeded = True if source.endswith("budget") else self.budget_exceeded
        return Candidate("semantic", source, lead["statistic"], self.step, detail, exceeded)

    def _budget(self, state: _FieldState, x: float) -> Optional[float]:
        """
        Accumulate one field's non-resetting budget. Returns the statistic on the step
        where it is first exceeded, otherwise None.
        """
        if state.baseline is None:
            state.baseline = x
        state.b_pos = max(0.0, state.b_pos + x - state.baseline - state.k)
        state.b_neg = min(0.0, state.b_neg + x - state.baseline + state.k)
        if state.b_pos > state.budget or -state.b_neg > state.budget:
            state.exceeded = True
            if not state.announced:
                return state.b_pos if state.b_pos > state.budget else state.b_neg
        return None

    def _cusum(self, state: _FieldState, x: float) -> Optional[dict]:
        if state.target is None:
            state.target = x

        state.s_pos = max(0.0, state.s_pos + x - state.target - state.k)
        state.s_neg = min(0.0, state.s_neg + x - state.target + state.k)

        if state.s_pos > state.h or -state.s_neg > state.h:
            up = state.s_pos > state.h
            alarm = {
                "path": state.path, "value": x, "reference": state.target,
                "direction": "up" if up else "down",
                "statistic": state.s_pos if up else state.s_neg,
            }
            state.target = x
            state.s_pos = 0.0
            state.s_neg = 0.0
            return alarm

        state.target = RECENTRE_DECAY * state.target + (1 - RECENTRE_DECAY) * x
        return None
