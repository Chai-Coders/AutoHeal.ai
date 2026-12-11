"""
Auto-remediation LangGraph agent.
"""
import os
import copy
import httpx
import sys
import json
import traceback
import time
from uuid import uuid4
from typing import TypedDict, Optional
from pydantic import BaseModel, Field


from langgraph.graph import StateGraph, END
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.tools import tool
from dotenv import load_dotenv

import aegis_db
import policy
import risk_gate
import sandbox

# Avoid unicode encode errors on Windows
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

load_dotenv()


@tool
def fetch_vendor_documentation(api_name: str) -> str:
    """ Fetch OpenAPI schema for a vendor API. """
    docs = {
        "stripe": json.dumps({
            "openapi": "3.0.0",
            "paths": {
                "/pay": {
                    "post": {
                        "requestBody": {
                            "required": True,
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["transaction"],
                                        "properties": {
                                            "transaction": {
                                                "type": "object",
                                                "required": ["total_amount", "user_uuid"],
                                                "properties": {
                                                    "total_amount": {"type": "number"},
                                                    "user_uuid": {"type": "string", "format": "uuid"}
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }, indent=2)
    }
    return docs.get(api_name.lower(), f"No documentation found for '{api_name}'.")



def introspect_caller_file() -> str:
    """ Introspect the call stack to find the original caller file. """
    stack = traceback.extract_stack()
    for frame in reversed(stack):
        fname = frame.filename.replace("\\", "/")
        # skip internal module files
        if any(skip in fname for skip in ["aegis_agent", "langgraph", "langchain", "server.py", "uvicorn", "fastapi", "starlette"]):
            continue
        if fname.endswith(".py"):

            parts = fname.split("/")
            if "backend" in parts:
                idx = parts.index("backend")
                return "/".join(parts[idx:])
            return os.path.basename(fname)
    return "integrations/stripe_integration.py"



class AgentState(TypedDict):
    original_payload: dict
    current_error: str
    target_url: str
    retry_count: int
    max_retries: int
    generated_code: Optional[str]
    healed_payload: Optional[dict]
    verification_status: str       # "pending", "success", "failed"
    # v2 additions
    old_schema: Optional[str]
    new_schema: Optional[str]
    old_code: Optional[str]
    new_code: Optional[str]
    source_file: Optional[str]
    vendor_docs: Optional[str]
    incident_id: Optional[int]
    # Tier-1 additions: the drift class is carried from the first node to the last
    drift_type: str                # "syntactic" | "semantic"
    observation: Optional[dict]    # the 200 response that triggered a Tier-1 candidate, if any
    llm_is_fallback: bool          # True if any patch came from the demo fallback, not a live model
    t_llm: float                   # seconds spent inside LLM calls



class AgentPatchResponse(BaseModel):
    reasoning: str = Field(description="Step-by-step logic explaining the schema drift and how the patch resolves it.")
    old_schema: str = Field(description="JSON representation of the original failed payload structure, e.g. {\"user_id\": \"int\", \"amount\": \"float\"}")
    new_schema: str = Field(description="JSON representation of the corrected payload structure required by the vendor.")
    old_code: str = Field(description="A Python function named 'format_payload(data)' representing the deprecated integration code that produced the old payload.")
    new_code: str = Field(description="A Python function named 'transform_payload(data)' that converts the old payload to the new required schema. No markdown, just raw executable Python code.")



SYNTACTIC_SYSTEM_PROMPT = (
    "You are an autonomous API remediation agent (Project Aegis). "
    "Analyze the failed payload and vendor error to produce a complete patch. "
    "You must return: reasoning, old_schema (JSON of old structure), new_schema (JSON of new structure), "
    "old_code (a Python function `format_payload(data)` that represents the deprecated code), "
    "and new_code (a Python function `transform_payload(data)` that maps old to new). "
    "For user_uuid: generate a deterministic UUID from user_id using uuid.uuid5. "
    "For total_amount: map from amount. Nest everything under a 'transaction' key."
)

SEMANTIC_SYSTEM_PROMPT = (
    "You are an autonomous API remediation agent (Project Aegis). "
    "The vendor still returns HTTP 200 and the same well-typed schema, but the MEANING of an "
    "unchanged field appears to have changed (for example a currency, unit or scale change). "
    "Compare the observed value with the expected reference level and identify the scale or "
    "unit factor between them. Do not change the structure: keep every key, type and nesting exactly "
    "as it is. You must return: reasoning (state the factor you identified), old_schema (JSON of the "
    "payload structure), new_schema (the same structure, unchanged), "
    "old_code (a Python function `format_payload(data)` that represents the current code), "
    "and new_code (a Python function `transform_payload(data)` that returns the payload with only the "
    "affected numeric field corrected by the inverse of that factor, for example dividing by 100)."
)


def build_prompt_messages(drift_type: str) -> list:
    """ Chat messages (role, template) for the given drift class. """
    if drift_type == "semantic":
        return [
            ("system", SEMANTIC_SYSTEM_PROMPT),
            ("human",
             "PAYLOAD SENT: {payload}\n"
             "OBSERVATION: {error}\n"
             "VENDOR RESPONSE: {observation}"
             "{vendor_docs}"),
        ]
    return [
        ("system", SYNTACTIC_SYSTEM_PROMPT),
        ("human",
         "FAILED PAYLOAD: {payload}\n"
         "VENDOR ERROR: {error}"
         "{vendor_docs}"),
    ]


LLM_MODEL = "gemini-2.5-flash"
LLM_TEMPERATURE = 0   # zero-temperature decoding


class AegisLangGraph:
    def __init__(self):
        self.llm = ChatGoogleGenerativeAI(
            model=LLM_MODEL,
            temperature=LLM_TEMPERATURE,
            api_key=os.getenv("GEMINI_API_KEY")
        )
        self.structured_llm = self.llm.with_structured_output(AgentPatchResponse)

    def node_fetch_docs(self, state: AgentState) -> AgentState:
        """ Fetch vendor docs. """
        print("[Node: Tool] Fetching vendor documentation...")
        docs = fetch_vendor_documentation.invoke("stripe")
        print(f"[Node: Tool] Retrieved OpenAPI snippet ({len(docs)} chars)")

        if state.get("incident_id"):
            aegis_db.log_agent_step(
                incident_id=state["incident_id"],
                step_name="fetch_docs",
                attempt=state["retry_count"] + 1,
                reasoning="Fetched vendor OpenAPI documentation for schema reference."
            )
        return {"vendor_docs": docs}

    def node_diagnose_and_generate(self, state: AgentState) -> AgentState:
        """ Diagnose schema drift and generate a patch. """
        attempt = state['retry_count'] + 1
        print(f"\n[Node: LLM] Diagnosing drift (Attempt {attempt})...")

        vendor_context = ""
        if state.get("vendor_docs"):
            vendor_context = f"\nVENDOR OPENAPI DOCUMENTATION:\n{state['vendor_docs']}"

        prompt = ChatPromptTemplate.from_messages(build_prompt_messages(state.get("drift_type")))

        chain = prompt | self.structured_llm
        
        # handle rate limit backoff
        max_api_retries = 3
        backoff_seconds = 2
        result = None
        used_fallback = False
        t_llm = state.get("t_llm") or 0.0
        observation = (state.get("observation") or {}).get("response")
        for api_attempt in range(max_api_retries):
            t_call = time.perf_counter()
            try:
                result = chain.invoke({
                    "payload": state["original_payload"],
                    "error": state["current_error"],
                    "observation": json.dumps(observation, default=str),
                    "vendor_docs": vendor_context
                })
                t_llm += time.perf_counter() - t_call
                break
            except Exception as e:
                t_llm += time.perf_counter() - t_call
                err_str = str(e)
                if "401" in err_str or "UNAUTHENTICATED" in err_str:
                    if not policy.demo_fallback_enabled() or state.get("drift_type") == "semantic":
                        raise RuntimeError(
                            "LLM API key rejected (401). The demo fallback patch is disabled "
                            "(set AUTOHEAL_DEMO_FALLBACK=1 to enable it; it is never used for semantic drift)."
                        ) from e
                    print(f"[Node: LLM] API Key Rejected ({err_str}). Using the DEMO FALLBACK patch (AUTOHEAL_DEMO_FALLBACK=1)...")
                    # Demo fallback: canned patch for the reference schema change. Never auto-merged.
                    used_fallback = True
                    result = AgentPatchResponse(
                        reasoning="The vendor API updated its schema to require a nested 'transaction' object. The 'user_id' field was replaced with a deterministic 'user_uuid', and 'amount' was renamed to 'total_amount'.",
                        old_schema='{"user_id": "string", "amount": "number"}',
                        new_schema='{"transaction": {"user_uuid": "uuid", "total_amount": "number"}}',
                        old_code="def format_payload(data):\n    return {\n        'user_id': data.get('user_id'),\n        'amount': data.get('amount')\n    }",
                        new_code="def transform_payload(data):\n    import uuid\n    user_id = str(data.get('user_id', ''))\n    return {\n        'transaction': {\n            'user_uuid': str(uuid.uuid5(uuid.NAMESPACE_DNS, user_id)),\n            'total_amount': float(data.get('amount', 0.0))\n        }\n    }"
                    )
                    break
                is_rate_limit = "429" in err_str or "ResourceExhausted" in err_str or "quota" in err_str.lower() or "limit" in err_str.lower()
                if is_rate_limit and api_attempt < max_api_retries - 1:
                    print(f"[Node: LLM] Gemini rate limit hit (429). Retrying in {backoff_seconds}s...")
                    time.sleep(backoff_seconds)
                    backoff_seconds *= 2
                else:
                    if api_attempt == max_api_retries - 1:
                        raise e
                    print(f"[Node: LLM] API call failed on attempt {api_attempt + 1}: {e}")

        print(f"[Node: LLM] Reasoning: {result.reasoning}")
        if used_fallback and state.get("incident_id"):
            aegis_db.flag_fallback(state["incident_id"])

        if state.get("incident_id"):
            aegis_db.log_agent_step(
                incident_id=state["incident_id"],
                step_name="diagnose",
                attempt=attempt,
                reasoning=("[DEMO FALLBACK] " if used_fallback else "") + result.reasoning,
                old_schema=json.loads(result.old_schema) if result.old_schema else None,
                new_schema=json.loads(result.new_schema) if result.new_schema else None,
                old_code=result.old_code,
                new_code=result.new_code
            )

        return {
            "generated_code": result.new_code,
            "old_schema": result.old_schema,
            "new_schema": result.new_schema,
            "old_code": result.old_code,
            "new_code": result.new_code,
            "t_llm": t_llm,
            "llm_is_fallback": bool(state.get("llm_is_fallback")) or used_fallback,
        }

    def node_sandbox_execution(self, state: AgentState) -> AgentState:
        """ Execute generated code safely. """
        print("[Node: Sandbox] Executing generated code in restricted scope...")
        try:
            healed = sandbox.run_transform(state["generated_code"], state["original_payload"])
            print(f"[Node: Sandbox] Payload transformed: {healed}")

            if state.get("incident_id"):
                aegis_db.log_agent_step(
                    incident_id=state["incident_id"],
                    step_name="sandbox",
                    attempt=state["retry_count"] + 1,
                    healed_payload=healed,
                    verification="execution_success"
                )

            return {"healed_payload": healed, "current_error": None}
        except Exception as e:
            print(f"[Node: Sandbox] Execution crashed: {e}")

            if state.get("incident_id"):
                aegis_db.log_agent_step(
                    incident_id=state["incident_id"],
                    step_name="sandbox",
                    attempt=state["retry_count"] + 1,
                    verification="execution_failed",
                    error_detail=str(e)
                )

            return {"current_error": f"Sandbox Code Execution Error: {str(e)}", "healed_payload": None}

    def node_shadow_verification(self, state: AgentState) -> AgentState:
        """ Shadow verify the fix via dry-run. """
        print(f"[Node: Verification] Replaying DRY-RUN shadow request to {state['target_url']}...")
        dry_run_headers = {
            "X-Dry-Run": "true",
            "Idempotency-Key": f"aegis-shadow-{uuid4().hex[:8]}"
        }
        try:
            res = httpx.post(state["target_url"], json=state["healed_payload"], headers=dry_run_headers)
            res.raise_for_status()
            print("[Node: Verification] Vendor accepted the healed payload (dry-run)!")

            if state.get("incident_id"):
                aegis_db.log_agent_step(
                    incident_id=state["incident_id"],
                    step_name="verify",
                    attempt=state["retry_count"] + 1,
                    healed_payload=state["healed_payload"],
                    verification="dry_run_success"
                )
                aegis_db.update_incident_status(state["incident_id"], "healed")

            return {"verification_status": "success", "healed_payload": state["healed_payload"]}
        except Exception as e:
            if isinstance(e, httpx.HTTPStatusError):
                try:
                    new_error = e.response.json().get('detail', e.response.text)
                except Exception:
                    new_error = e.response.text
            else:
                new_error = f"Connection/Request Error: {str(e)}"
            print(f"[Node: Verification] Vendor rejected payload or request failed: {new_error}")

            if state.get("incident_id"):
                aegis_db.log_agent_step(
                    incident_id=state["incident_id"],
                    step_name="verify",
                    attempt=state["retry_count"] + 1,
                    verification="dry_run_failed",
                    error_detail=new_error
                )

            return {"verification_status": "failed", "current_error": new_error}



def should_verify_or_retry(state: AgentState) -> str:
    if state["current_error"] is not None:
        if state["retry_count"] < state["max_retries"]:
            state["retry_count"] += 1
            print(f"[Graph] Sandbox/validation error detected: '{state['current_error']}'. Sleeping 1.5s before retrying...")
            time.sleep(1.5)
            return "retry_generation"
        return "end"
    return "verify_shadow_run"


def check_verification_status(state: AgentState) -> str:
    if state["verification_status"] == "success":
        return "end"
    if state["retry_count"] < state["max_retries"]:
        state["retry_count"] += 1
        print("[Graph] Verification failed. Sleeping 1.5s before retrying...")
        time.sleep(1.5)
        return "retry_generation"
    return "end"



def build_aegis_graph():
    aegis = AegisLangGraph()
    workflow = StateGraph(AgentState)

    workflow.add_node("fetch_docs", aegis.node_fetch_docs)
    workflow.add_node("diagnose", aegis.node_diagnose_and_generate)
    workflow.add_node("sandbox", aegis.node_sandbox_execution)
    workflow.add_node("verify", aegis.node_shadow_verification)

    workflow.set_entry_point("fetch_docs")
    workflow.add_edge("fetch_docs", "diagnose")
    workflow.add_edge("diagnose", "sandbox")

    workflow.add_conditional_edges(
        "sandbox",
        should_verify_or_retry,
        {
            "verify_shadow_run": "verify",
            "retry_generation": "diagnose",
            "end": END
        }
    )
    workflow.add_conditional_edges(
        "verify",
        check_verification_status,
        {
            "retry_generation": "diagnose",
            "end": END
        }
    )

    return workflow.compile()



def record_latency(incident_id: Optional[int], started: float, final_state: dict) -> dict:
    """
    Log end-to-end remediation time split into LLM time and everything else.
    started is a time.perf_counter() value taken when remediation began.
    """
    t_total = time.perf_counter() - started
    t_llm = float(final_state.get("t_llm") or 0.0)
    latency = {"t_total_s": t_total, "t_llm_s": t_llm, "t_middleware_s": max(0.0, t_total - t_llm)}
    if incident_id:
        aegis_db.log_latency(incident_id, t_total, t_llm)
    print(
        f"[Aegis Latency] Incident #{incident_id}: T_total={t_total:.3f}s "
        f"T_LLM={t_llm:.3f}s T_middleware={latency['t_middleware_s']:.3f}s"
    )
    return latency


def apply_gate(incident_id: Optional[int], drift_type: str, observation: Optional[dict], final_state: dict):
    """
    Consult the risk gate after shadow verification and record the decision
    (route, reason and the policy it ran under) in the audit log.
    """
    decision = risk_gate.decide(
        drift_type,
        shadow_verified=final_state.get("verification_status") == "success",
        budget_exceeded=bool((observation or {}).get("budget_exceeded", False)),
        llm_is_fallback=bool(final_state.get("llm_is_fallback")),
    )
    if incident_id:
        aegis_db.log_route(incident_id, decision.route, decision.reason, drift_type)
        aegis_db.log_policy(policy.current_policy(), incident_id)
    print(f"[Aegis Gate] Incident #{incident_id}: {decision.route} ({decision.reason})")
    return decision


def heal_and_retry(
    failed_payload: dict,
    error_msg: str,
    target_url: str,
    drift_type: str = "syntactic",
    observation: Optional[dict] = None,
) -> dict:
    """
    Start the autonomous remediation workflow.

    drift_type is the Tier-1 drift class ("syntactic" or "semantic"). After shadow
    verification the risk gate decides the route. Only auto_merge replays the
    payment live; confirm returns pending_human_approval. A semantic fix is never
    auto_merge. observation may carry the triggering response and
    budget_exceeded.
    """
    started = time.perf_counter()
    source_file = introspect_caller_file()
    incident_id = aegis_db.create_incident(
        target_url, failed_payload, error_msg, source_file, drift_type=drift_type,
        tenant=(observation or {}).get("tenant", aegis_db.DEFAULT_TENANT),
    )

    graph = build_aegis_graph()

    initial_state = {
        "original_payload": failed_payload,
        "current_error": error_msg,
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

    print(f"\n[Aegis Graph] Starting Autonomous Agentic Workflow (Incident #{incident_id})...")

    final_state = graph.invoke(initial_state)
    record_latency(incident_id, started, final_state)

    if final_state["verification_status"] == "success":
        # Node 3 passed: consult the risk gate
        decision = apply_gate(incident_id, drift_type, observation, final_state)

        if decision.route != risk_gate.AUTO_MERGE:
            # Never replay the payment live without an auto_merge decision.
            return {
                "status": "pending_human_approval",
                "drift_type": drift_type,
                "route": decision.route,
                "reason": decision.reason,
                "incident_id": incident_id,
                "healed_payload": final_state["healed_payload"],
            }
        retry_response = httpx.post(target_url, json=final_state["healed_payload"])
        return retry_response.json()
    else:
        aegis_db.update_incident_status(incident_id, "failed")
        raise Exception(f"Agent exhausted retries. Last error: {final_state['current_error']}")
