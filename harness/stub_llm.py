"""
A stand-in for the Gemini call, so the harness plumbing can be checked without an API key.
Not a measurement of the real model: it returns canned patches.
"""
import json
import re

SYNTACTIC_CODE = (
    "def transform_payload(data):\n"
    "    import uuid\n"
    "    user_id = str(data.get('user_id', ''))\n"
    "    return {'transaction': {'user_uuid': str(uuid.uuid5(uuid.NAMESPACE_DNS, user_id)),"
    " 'total_amount': float(data.get('amount', 0.0))}}\n"
)


OLD_FLAT = {"user_id": "int", "amount": "float"}
NEW_NESTED = {"transaction": {"user_uuid": "uuid", "total_amount": "float"}}
OLD_FORMAT_CODE = (
    "def format_payload(data):\n"
    "    return {'user_id': data.get('user_id'), 'amount': data.get('amount')}\n"
)
SEMANTIC_OLD_CODE = (
    "def format_payload(data):\n"
    "    return data  # sends total_amount as is\n"
)


def _semantic_code(factor: float) -> str:
    return (
        "def transform_payload(data):\n"
        f"    data['transaction']['total_amount'] = data['transaction']['total_amount'] / {factor!r}\n"
        "    return data\n"
    )


def _factor(text: str) -> float:
    """ Scale factor = amount_charged / total_amount, read from the prompt text. """
    charged = re.search(r'"amount_charged":\s*([0-9.]+)', text)
    sent = re.search(r"'total_amount':\s*([0-9.]+)", text)
    if charged and sent and float(sent.group(1)):
        return float(charged.group(1)) / float(sent.group(1))
    return 1.0


def install(agent):
    """ Replace the agent's model with the stub (call before building the graph). """
    from langchain_core.runnables import RunnableLambda

    def respond(prompt_value):
        text = prompt_value.to_string() if hasattr(prompt_value, "to_string") else str(prompt_value)
        semantic = "OBSERVATION:" in text
        if semantic:
            factor = _factor(text)
            return agent.AgentPatchResponse(
                reasoning=f"stub: amount_charged is {factor:g}x the amount sent; divide by {factor:g}.",
                old_schema=json.dumps(NEW_NESTED, indent=2), new_schema=json.dumps(NEW_NESTED, indent=2),
                old_code=SEMANTIC_OLD_CODE, new_code=_semantic_code(factor))
        return agent.AgentPatchResponse(
            reasoning="stub: canned patch for the flat to nested schema change",
            old_schema=json.dumps(OLD_FLAT, indent=2), new_schema=json.dumps(NEW_NESTED, indent=2),
            old_code=OLD_FORMAT_CODE, new_code=SYNTACTIC_CODE)

    original_init = agent.AegisLangGraph.__init__

    def init(self):
        self.llm = None
        self.structured_llm = RunnableLambda(respond)

    init.__original__ = original_init
    agent.AegisLangGraph.__init__ = init
