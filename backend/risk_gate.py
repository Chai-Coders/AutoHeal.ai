"""
Risk-graded gate.

Evaluated right after shadow verification (Node 3). Maps a drift candidate to
one of two routes:

    auto_merge : eligible to skip the manual "Approve & Open PR" step
    confirm    : routed to human approval

auto_merge requires ALL of:
    - the drift is syntactic
    - shadow verification passed
    - the cumulative drift budget has not been exceeded
    - the patch came from a live model call (not a demo fallback)

Semantic drift is never auto_merge, whatever the other inputs are: a passing
dry-run shows the shape was accepted, not that the meaning is correct.

The gate only decides eligibility. Whether a merge actually happens is a
separate opt-in (AUTOHEAL_AUTO_MERGE) handled by the GitOps layer.

Inputs are checked strictly and fail closed: anything that is not exactly the
expected value (including None or an unknown drift type) routes to confirm.
"""
from typing import NamedTuple

AUTO_MERGE = "auto_merge"
CONFIRM = "confirm"

SYNTACTIC = "syntactic"
SEMANTIC = "semantic"


class GateDecision(NamedTuple):
    route: str
    reason: str


def decide(
    drift_type: str,
    shadow_verified: bool,
    budget_exceeded: bool,
    llm_is_fallback: bool,
) -> GateDecision:
    """ Return the route and a human-readable reason (both are written to the audit log). """
    if drift_type == SEMANTIC:
        return GateDecision(CONFIRM, "semantic drift is never auto-applied")
    if drift_type != SYNTACTIC:
        return GateDecision(CONFIRM, f"unknown drift type {drift_type!r}")
    if shadow_verified is not True:
        return GateDecision(CONFIRM, "shadow verification did not pass")
    if budget_exceeded is not False:
        return GateDecision(CONFIRM, "cumulative drift budget exceeded")
    if llm_is_fallback is not False:
        return GateDecision(CONFIRM, "patch was not produced by a live model call")
    return GateDecision(AUTO_MERGE, "syntactic, shadow-verified, within budget, live model patch")
