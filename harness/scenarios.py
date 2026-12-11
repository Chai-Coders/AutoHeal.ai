"""
The scenarios. Each function runs one trial and returns a JSON-serialisable dict.

    syntactic    legacy payload -> HTTP 400 -> agent (Test 1)
    semantic     silent re-scale on HTTP 200 -> Tier-1 monitor -> agent (Test 2)
    adversarial  +delta per request, no agent: cumulative budget vs closed form (Test 3)
"""
import time

import httpx

import product_backend
from tier1_monitor import Tier1Monitor, closed_form_detection_step

MU0 = 100.0
K = 5.0
BUDGET = 50.0
TRUE_AMOUNT = 99.0
LEGACY_PAYLOAD = {"user_id": 12345, "amount": 99.0}
NESTED = {"transaction": {"total_amount": TRUE_AMOUNT, "user_uuid": "00000000-0000-0000-0000-000000000000"}}


class RecordingAgent:
    """ Wraps the real (or stub) agent and records every invocation. """

    def __init__(self, agent):
        self._agent = agent
        self.calls = []

    def heal_and_retry(self, payload, error_msg, target_url, drift_type="syntactic", observation=None):
        call = {"drift_type": drift_type, "error": error_msg}
        self.calls.append(call)
        started = time.perf_counter()
        try:
            result = self._agent.heal_and_retry(
                payload, error_msg, target_url, drift_type=drift_type, observation=observation)
            call["result"] = result
            return result
        finally:
            call["wall_s"] = time.perf_counter() - started


def _latest_incident() -> dict:
    import aegis_db
    rows = aegis_db.get_all_incidents(limit=1)
    return rows[0] if rows else {}


def _latency_fields(incident: dict) -> dict:
    t_total, t_llm = incident.get("t_total_s"), incident.get("t_llm_s")
    return {
        "t_total_s": t_total,
        "t_llm_s": t_llm,
        "t_middleware_s": (max(0.0, t_total - (t_llm or 0.0)) if t_total is not None else None),
        "route": incident.get("route"),
        "route_reason": incident.get("route_reason"),
        "llm_is_fallback": bool(incident.get("llm_is_fallback")),
        "incident_status": incident.get("status"),
    }


def expected_semantic_detection(scale: float) -> bool:
    """ Would the first response (amount * scale) alarm a CUSUM with mu0, k and threshold h = BUDGET? """
    return abs(TRUE_AMOUNT * scale - MU0) - K > BUDGET


def run_syntactic(vendor, agent) -> dict:
    vendor.reset()
    rec = RecordingAgent(agent)
    monitor = Tier1Monitor(mu0=MU0, k=K, h=BUDGET)
    started = time.perf_counter()
    result = product_backend.call_vendor(dict(LEGACY_PAYLOAD), target_url=vendor.pay_url, monitor=monitor, agent=rec)
    wall = time.perf_counter() - started
    incident = _latest_incident()
    success = (
        len(rec.calls) == 1 and rec.calls[0]["drift_type"] == "syntactic"
        and isinstance(result, dict) and result.get("status") == "success"
        and incident.get("route") == "auto_merge"
    )
    return {"scenario": "syntactic", "success": bool(success), "wall_s": wall,
            "agent_invocations": len(rec.calls),
            "result_status": result.get("status") if isinstance(result, dict) else None,
            **_latency_fields(incident)}


def run_semantic(vendor, agent, scale: float = 100.0) -> dict:
    vendor.reset()
    vendor.configure(scale=scale)
    rec = RecordingAgent(agent)
    monitor = Tier1Monitor(mu0=MU0, k=K, h=BUDGET)
    started = time.perf_counter()
    body = product_backend.call_vendor(
        {"transaction": dict(NESTED["transaction"])}, target_url=vendor.pay_url, monitor=monitor, agent=rec)
    wall = time.perf_counter() - started
    detected = len(rec.calls) > 0
    expected = expected_semantic_detection(scale)
    incident = _latest_incident() if detected else {}
    result = rec.calls[0].get("result") if detected else None
    held = isinstance(result, dict) and result.get("status") == "pending_human_approval"
    success = (detected == expected) and (not detected or (held and incident.get("route") == "confirm"))
    return {"scenario": "semantic", "scale": scale, "success": bool(success), "wall_s": wall,
            "detected": detected, "expected_detected": expected,
            "amount_charged": body.get("amount_charged") if isinstance(body, dict) else None,
            "held_for_approval": bool(held), "agent_invocations": len(rec.calls), **_latency_fields(incident)}


def run_adversarial(vendor, delta: float, requests: int = 20) -> dict:
    """ +delta per request for `requests` calls; no agent. Records the live cumulative-budget trajectory. """
    vendor.reset()
    vendor.configure(increment=delta)
    monitor = Tier1Monitor(mu0=MU0, k=K, h=BUDGET)
    payload = {"transaction": {"total_amount": MU0, "user_uuid": "00000000-0000-0000-0000-000000000000"}}
    trajectory, first_budget, first_local = [], None, None
    for n in range(1, requests + 1):
        resp = httpx.post(vendor.pay_url, json=payload, timeout=10)
        resp.raise_for_status()
        candidate = monitor.observe(resp.json())
        trajectory.append(round(monitor.b_pos, 6))
        if monitor.budget_exceeded and first_budget is None:
            first_budget = n
        if candidate is not None and candidate.source == "cusum" and first_local is None:
            first_local = n
    predicted = closed_form_detection_step(delta, K, BUDGET)
    return {"scenario": "adversarial", "delta": delta, "requests": requests,
            "trajectory": trajectory, "detected_step": first_budget, "local_cusum_step": first_local,
            "closed_form_step": predicted, "matches_closed_form": first_budget == predicted,
            "overhead_ms_per_request": monitor.overhead_ms(),
            "pipeline_halt_logged": first_budget is not None,
            "route": "confirm" if first_budget is not None else None,
            "success": first_budget is not None}
