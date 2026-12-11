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
        code = _semantic_code(_factor(text)) if semantic else SYNTACTIC_CODE
        return agent.AgentPatchResponse(
            reasoning="stub: canned patch", old_schema=json.dumps({}), new_schema=json.dumps({}),
            old_code="def format_payload(data):\n    return data\n", new_code=code)

    original_init = agent.AegisLangGraph.__init__

    def init(self):
        self.llm = None
        self.structured_llm = RunnableLambda(respond)

    init.__original__ = original_init
    agent.AegisLangGraph.__init__ = init
