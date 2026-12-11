import sys
import threading

import httpx

from tier1_monitor import Candidate, Tier1Monitor

# Avoid unicode encode errors on Windows
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

TARGET_URL = "http://127.0.0.1:8000/pay"

DEFAULT_TENANT = "default"
_monitor = None          # the default tenant's monitor
_monitors: dict = {}     # other tenants
_monitors_lock = threading.Lock()


def get_monitor(tenant: str = DEFAULT_TENANT) -> Tier1Monitor:
    """ The tenant's Tier-1 monitor, built from TIER1_* env vars on first use. Tenants never share state. """
    global _monitor
    with _monitors_lock:
        if tenant == DEFAULT_TENANT:
            if _monitor is None:
                _monitor = Tier1Monitor.from_env()
            return _monitor
        if tenant not in _monitors:
            _monitors[tenant] = Tier1Monitor.from_env()
        return _monitors[tenant]


def _get_agent(agent):
    if agent is not None:
        return agent
    import aegis_agent  # imported lazily: it needs the LLM stack
    return aegis_agent


def describe_candidate(candidate: Candidate) -> str:
    """ Human-readable description of a Tier-1 candidate, passed to the agent as the error text. """
    detail = candidate.detail
    if candidate.drift_type == "syntactic":
        return (
            "Response structure changed (HTTP 200). "
            f"Added fields: {detail.get('added', [])}. "
            f"Removed fields: {detail.get('removed', [])}."
        )
    fields = detail.get("fields") or []
    combined = "syntactic" in detail.get("components", [])
    if len(fields) <= 1 and not combined:
        return (
            "Semantic drift suspected (HTTP 200, schema unchanged). "
            f"Detector: {candidate.source}, statistic {candidate.statistic:.1f}. "
            f"Observed value {detail.get('value')} against reference "
            f"{detail.get('reference', detail.get('baseline'))}."
        )
    text = ("Semantic drift and a structural change in the same HTTP 200 response. "
            if combined else "Semantic drift suspected in several fields (HTTP 200, schema unchanged). ")
    text += f"Detector: {candidate.source}. "
    text += "Drifting fields: " + "; ".join(
        f"{f['path']} observed {f['value']} against reference {f.get('reference', f.get('baseline'))}"
        for f in fields
    ) + ". "
    if combined:
        text += f"Added fields: {detail.get('added', [])}. Removed fields: {detail.get('removed', [])}."
    return text.strip()


def _heal(agent, payload, error_msg, target_url, drift_type, observation=None):
    return _get_agent(agent).heal_and_retry(
        payload, error_msg, target_url, drift_type=drift_type, observation=observation
    )


def call_vendor(payload: dict, target_url: str = TARGET_URL, monitor: Tier1Monitor = None, agent=None,
                tenant: str = DEFAULT_TENANT):
    """
    Send a payload to the vendor.

    - HTTP 400: delegate to the remediation agent (drift_type="syntactic") and
      return its result, as before.
    - HTTP 200: pass the body to the Tier-1 monitor. A candidate invokes the agent
      tagged with its drift class; the consumer still gets the vendor's body back.

    tenant selects the monitor and the audit-log namespace.
    """
    monitor = monitor or get_monitor(tenant)
    tenant_info = {} if tenant == DEFAULT_TENANT else {"tenant": tenant}
    try:
        response = httpx.post(target_url, json=payload)
        response.raise_for_status()
    except httpx.HTTPStatusError as e:
        if e.response.status_code != 400:
            print(f"[Product Backend] Fatal error {e.response.status_code}")
            raise
        error_details = e.response.json().get('detail', e.response.text)
        print("\n[Product Backend] CAUGHT 400 ERROR from Vendor!")
        print(f"Error Message: {error_details}")
        print("\n[Product Backend] Delegating payload and error to Aegis Remediation Agent...")
        try:
            healed = _heal(
                agent, payload, error_details, target_url, "syntactic",
                observation={"budget_exceeded": monitor.budget_exceeded, **tenant_info},
            )
            print(f"[Product Backend] Order placed successfully after self-healing: {healed}")
            return healed
        except Exception as healing_err:
            print(f"[Product Backend] Aegis Remediation failed: {healing_err}")
            return {"status": "failed", "reason": str(healing_err)}

    try:
        body = response.json()
    except ValueError:
        return response.text
    if not isinstance(body, dict):
        return body

    candidate = monitor.observe(body)
    if candidate is not None:
        print(f"[Product Backend] Tier-1 {candidate.drift_type} drift candidate at step {candidate.step}.")
        try:
            _heal(
                agent, payload, describe_candidate(candidate), target_url,
                candidate.drift_type,
                observation={
                    "response": body,
                    "candidate": candidate,
                    "budget_exceeded": candidate.budget_exceeded,
                    **tenant_info,
                },
            )
        except Exception as healing_err:
            print(f"[Product Backend] Aegis Remediation failed: {healing_err}")
    return body


def checkout():
    """ Process checkout by sending an order to the backend. """
    print("\n[Product Backend] User clicked Checkout. Initiating payment...")

    # legacy cart payload format
    old_cart_payload = {
        "user_id": 12345,
        "amount": 99.00
    }

    result = call_vendor(old_cart_payload)
    print("[Product Backend] Checkout finished.")
    return result


if __name__ == "__main__":

    checkout()
