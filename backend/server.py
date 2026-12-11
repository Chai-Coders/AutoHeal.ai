"""
Dashboard server and SSE telemetry stream.
"""
import os
import json
import asyncio
import sys
import traceback
from fastapi import FastAPI
from fastapi.responses import StreamingResponse, HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from dotenv import load_dotenv

from aegis_agent import build_aegis_graph
import aegis_db
import gitops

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


@app.get("/api/checkout-stream")
async def checkout_stream():
    """ Stream execution steps to the frontend via SSE. """
    async def event_generator():

        yield f"data: {json.dumps({'step': 'system', 'msg': '[Product Backend] User clicked Checkout. Initiating payment to Vendor API...'})}\n\n"
        await asyncio.sleep(1)

        old_cart_payload = {"user_id": 12345, "amount": 99.00}
        target_url = "http://127.0.0.1:8000/pay"
        error_details = (
            "Schema Validation Failed: 'amount' and 'user_id' at the root level "
            "are deprecated. You must pass a nested 'transaction' object containing "
            "'total_amount' and 'user_uuid'."
        )

        # fetch caller file path
        source_file = "backend/product_backend.py"


        incident_id = aegis_db.create_incident(target_url, old_cart_payload, error_details, source_file)


        yield f"data: {json.dumps({'step': 'error', 'msg': '[HTTP 400] Vendor schema drift detected.', 'payload': old_cart_payload})}\n\n"
        await asyncio.sleep(1.5)

        yield f"data: {json.dumps({'step': 'aegis_init', 'msg': '[AutoHeal.ai] Intercepted crash. Delegating to LangGraph Agent...'})}\n\n"

        # initialize the state machine
        graph = build_aegis_graph()
        initial_state = {
            "original_payload": old_cart_payload,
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
        }

        # stream active nodes
        for event in graph.stream(initial_state):
            for node_name, state_update in event.items():
                if node_name == "fetch_docs":
                    yield f"data: {json.dumps({'step': 'node_tool', 'msg': '[Node 0: Tool] Fetching vendor OpenAPI documentation...'})}\n\n"

                elif node_name == "diagnose":
                    yield f"data: {json.dumps({'step': 'node_llm', 'msg': '[Node 1: LLM] Diagnosing drift and generating patch...', 'code': state_update.get('new_code'), 'old_schema': state_update.get('old_schema'), 'new_schema': state_update.get('new_schema'), 'old_code': state_update.get('old_code'), 'new_code': state_update.get('new_code'), 'source_file': source_file})}\n\n"

                elif node_name == "sandbox":
                    healed = state_update.get('healed_payload')
                    err = state_update.get('current_error')
                    if healed:
                        yield f"data: {json.dumps({'step': 'node_sandbox', 'msg': '[Node 2: Sandbox] AI code executed successfully in restricted scope.', 'healed_payload': healed})}\n\n"
                    else:
                        yield f"data: {json.dumps({'step': 'node_sandbox_error', 'msg': f'[Node 2: Sandbox] Execution failed: {err}'})}\n\n"

                elif node_name == "verify":
                    status = state_update.get('verification_status')
                    if status == 'success':
                        yield f"data: {json.dumps({'step': 'node_verify_success', 'msg': '[Node 3: Verification] Vendor accepted healed payload via dry-run! Zero downtime.'})}\n\n"
                    else:
                        yield f"data: {json.dumps({'step': 'node_verify_fail', 'msg': '[Node 3: Verification] Vendor rejected payload. Looping back to LLM...'})}\n\n"

            await asyncio.sleep(0.8)

        yield f"data: {json.dumps({'step': 'done', 'msg': '[AutoHeal.ai] Remediation complete.'})}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")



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