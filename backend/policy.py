"""
The active autonomy policy, as one auditable dictionary.

Served by /api/policy and stored with each gate decision (aegis_db.log_policy),
so a routing decision can be traced back to the settings it ran under.
"""
import gitops
from tier1_monitor import Tier1Monitor


def current_policy() -> dict:
    monitor = Tier1Monitor.from_env()
    return {
        "tier1": {
            "field": monitor.field_path,
            "k": monitor.k,
            "h": monitor.h,
            "mu0": monitor.mu0,
            "budget": monitor.budget,
        },
        "gate": {
            "auto_merge_requires": [
                "drift_type == syntactic",
                "shadow verification passed",
                "cumulative budget not exceeded",
                "patch from a live model call",
            ],
            "semantic_auto_merge": False,   # hard invariant, not configurable
        },
        "gitops": {
            "auto_merge_enabled": gitops.auto_merge_enabled(),
            "rollback_window_s": gitops.rollback_window_s(),
        },
    }
