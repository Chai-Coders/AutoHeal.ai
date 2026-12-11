"""
Dashboard server and SSE telemetry stream.
"""
import os
import json
import asyncio
import sys
import time
import traceback
import uuid
import httpx
from fastapi import FastAPI
from fastapi.responses import StreamingResponse, HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from dotenv import load_dotenv

from aegis_agent import apply_gate, build_aegis_graph, record_latency
import aegis_db
import gitops
import policy
import product_backend

load_dotenv()

# Avoid unicode encode errors on Windows
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.get("/")
def serve_dashboard():
    """Serves the React frontend dashboard."""
    with open("dashboard.html", "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


PACE = float(os.getenv("AUTOHEAL_STREAM_PACE", "1"))   # multiplier on the demo delays; 0 disables them


def _event(step: str, msg: str, **extra) -> str:
    return f"data: {json.dumps({'step': step, 'msg': msg, **extra}, default=str)}\n\n"


@app.get("/api/checkout-stream")
async def checkout_stream(scenario: str = "syntactic"):
    """
    Stream a real remediation run to the frontend via SSE.

    scenario=syntactic: send the legacy payload to the vendor; an HTTP 400 starts the agent.
    scenario=semantic:  send a valid payload; the Tier-1 monitor inspects the HTTP 200 body
                        and starts the agent only if it flags drift.
    Nothing is replayed live: a payment is never charged from this stream.
    """
    async def event_generator():
        target_url = product_backend.TARGET_URL
        source_file = "backend/product_backend.py"
        monitor = product_backend.get_monitor()

        yield _event("system", "[Product Backend] User clicked Checkout. Initiating payment to Vendor API...")
        await asyncio.sleep(1 * PACE)

        if scenario == "semantic":
            payload = {"transaction": {
                "total_amount": 99.00,
                "user_uuid": str(uuid.uuid5(uuid.NAMESPACE_DNS, "12345")),
            }}
        else:
            payload = {"user_id": 12345, "amount": 99.00}

        try:
            response = await asyncio.to_thread(httpx.post, target_url, json=payload)
        except httpx.HTTPError as e:
            yield _event("error", f"[Product Backend] Vendor unreachable: {e}")
            yield _event("done", "[AutoHeal.ai] Stopped: no vendor response.")
            return

        drift_type, observation, error_details = None, None, None
        if response.status_code == 400:
            try:
                error_details = response.json().get("detail", response.text)
            except ValueError:
                error_details = response.text
            drift_type = "syntactic"
            observation = {"budget_exceeded": monitor.budget_exceeded}
            yield _event("error", "[HTTP 400] Vendor schema drift detected.", payload=payload)
        elif response.status_code == 200:
            try:
                body = response.json()
            except ValueError:
                body = None
            candidate = monitor.observe(body) if isinstance(body, dict) else None
            if candidate is None:
                yield _event("no_drift", "[Tier-1] Vendor responded HTTP 200. No drift detected.", response=body)
                yield _event("done", "[AutoHeal.ai] Remediation not needed.")
                return
            drift_type = candidate.drift_type
            error_details = product_backend.describe_candidate(candidate)
            observation = {"response": body, "candidate": candidate, "budget_exceeded": candidate.budget_exceeded}
            yield _event("error", f"[Tier-1] {drift_type.capitalize()} drift candidate on an HTTP 200 response.",
                         payload=payload, drift_type=drift_type)
        else:
            yield _event("error", f"[HTTP {response.status_code}] Unhandled vendor error.")
            yield _event("done", "[AutoHeal.ai] Stopped: not a drift condition.")
            return

        incident_id = aegis_db.create_incident(
            target_url, payload, error_details, source_file, drift_type=drift_type)
        await asyncio.sleep(1.5 * PACE)

        yield _event("aegis_init", "[AutoHeal.ai] Delegating to LangGraph Agent...", drift_type=drift_type)

        started = time.perf_counter()
        paced = 0.0   # demo pacing sleeps, excluded from the latency figures
        graph = build_aegis_graph()
        initial_state = {
            "original_payload": payload,
            "current_error": error_details,
            "target_url": target_url,
            "retry_count": 0,
            "max_retries": 2,
            "generated_code": None,
            "healed_payload": None,
            "verification_status": "pending",
            "old_schema": None,
            "new_schema": None,
            "old_code": None,
            "new_code": None,
            "source_file": source_file,
            "vendor_docs": None,
            "incident_id": incident_id,
            "drift_type": drift_type,
            "observation": observation,
            "llm_is_fallback": False,
            "t_llm": 0.0,
        }
        final_state = dict(initial_state)

        # stream active nodes
        for event in graph.stream(initial_state):
            for node_name, state_update in event.items():
                final_state.update(state_update)
                if node_name == "fetch_docs":
                    yield _event("node_tool", "[Node 0: Tool] Fetching vendor OpenAPI documentation...")

                elif node_name == "diagnose":
                    yield _event(
                        "node_llm", "[Node 1: LLM] Diagnosing drift and generating patch...",
                        code=state_update.get("new_code"), old_schema=state_update.get("old_schema"),
                        new_schema=state_update.get("new_schema"), old_code=state_update.get("old_code"),
                        new_code=state_update.get("new_code"), source_file=source_file,
                    )

                elif node_name == "sandbox":
                    healed = state_update.get("healed_payload")
                    err = state_update.get("current_error")
                    if healed:
                        yield _event("node_sandbox", "[Node 2: Sandbox] Generated code executed in restricted scope.",
                                     healed_payload=healed)
                    else:
                        yield _event("node_sandbox_error", f"[Node 2: Sandbox] Execution failed: {err}")

                elif node_name == "verify":
                    if state_update.get("verification_status") == "success":
                        yield _event("node_verify_success",
                                     "[Node 3: Verification] Vendor accepted healed payload via dry-run!")
                    else:
                        yield _event("node_verify_fail",
                                     "[Node 3: Verification] Vendor rejected payload. Looping back to LLM...")

            await asyncio.sleep(0.8 * PACE)
            paced += 0.8 * PACE

        latency = record_latency(incident_id, started + paced, final_state)

        if final_state.get("verification_status") == "success":
            decision = apply_gate(incident_id, drift_type, observation, final_state)
            yield _event(
                "gate", f"[Risk Gate] {decision.route}: {decision.reason}",
                route=decision.route, reason=decision.reason, drift_type=drift_type,
                budget_exceeded=bool((observation or {}).get("budget_exceeded", False)),
            )
            if decision.route != "auto_merge":
                yield _event("pending_approval",
                             "[AutoHeal.ai] Held for human approval. The payment was not replayed.")
        else:
            aegis_db.update_incident_status(incident_id, "failed")

        yield _event("done", "[AutoHeal.ai] Remediation complete.", latency=latency)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/api/state")
async def get_state():
    """ Dashboard state: budget meter, pending-approval queue and rollback candidates. """
    now = time.time()
    rollback = []
    for pr in aegis_db.get_rollback_candidates():
        deadline = pr.get("rollback_deadline")
        rollback.append({
            "pr_number": pr["pr_number"], "pr_url": pr["pr_url"], "incident_id": pr["incident_id"],
            "rollback_deadline": deadline,
            "seconds_left": max(0.0, deadline - now) if deadline else 0.0,
        })
    return JSONResponse({
        "now": now,
        "budget": product_backend.get_monitor().snapshot(),
        "pending": aegis_db.get_pending_approvals(),
        "rollback": rollback,
    })


@app.post("/api/confirm-baseline")
async def confirm_baseline():
    """ Human action: accept the current vendor behaviour and clear the cumulative drift budget. """
    monitor = product_backend.get_monitor()
    monitor.confirm_baseline()
    return JSONResponse(monitor.snapshot())


@app.get("/api/policy")
async def get_policy():
    """ The active autonomy policy (Tier-1 parameters, gate rules, GitOps settings). """
    return JSONResponse(policy.current_policy())



class PRRequest(BaseModel):
    code: str
    source_file: str = "integrations/stripe_integration.py"


@app.post("/api/approve-pr")
async def approve_and_create_pr(request: PRRequest):
    """ Push the patch to a new branch and open a PR (a human clicked approve). """
    # find latest incident
    incidents = aegis_db.get_all_incidents(limit=1)
    incident = incidents[0] if incidents else {}

    try:
        result = gitops.GitOps().open_fix_pr(
            request.source_file,
            request.code,
            incident_id=incident.get("id"),
            route=incident.get("route") or "confirm",
            reason=incident.get("route_reason") or "",
            drift_type=incident.get("drift_type") or "syntactic",
            approved=True,
        )
    except gitops.GitOpsError as e:
        print(f"GitHub Error: {e}")
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)

    return {"status": "success", "pr_url": result.pr_url, "pr_status": result.status}


@app.post("/api/rollback/{pr_number}")
async def rollback_pr(pr_number: int):
    """ Open a revert PR for an auto-merged PR, only inside the rollback window. """
    try:
        result = gitops.GitOps().rollback(pr_number)
    except gitops.RollbackRefused as e:
        return JSONResponse({"status": "refused", "message": str(e)}, status_code=409)
    except gitops.GitOpsError as e:
        print(f"GitHub Error: {e}")
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)
    return {"status": "success", "pr_url": result.pr_url, "pr_status": result.status}



@app.get("/api/incidents")
async def list_incidents():
    """ Fetch recent incidents. """
    incidents = aegis_db.get_all_incidents(limit=50)
    return JSONResponse(incidents)


@app.get("/api/incidents/{incident_id}")
async def get_incident(incident_id: int):
    """ Fetch detailed incident history. """
    detail = aegis_db.get_incident_detail(incident_id)
    if not detail:
        return JSONResponse({"error": "Incident not found"}, status_code=404)
    return JSONResponse(detail)


if __name__ == "__main__":
    import uvicorn
    print("Starting AutoHeal.ai Dashboard Server on port 8001...")
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8001)))