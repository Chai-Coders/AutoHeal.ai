"""
Import backend/aegis_agent.py without the LLM stack installed.

The agent imports langgraph, langchain and python-dotenv at module level. Tests
never call a model, so those packages are replaced by light stubs. This needs no
API key.
"""
import importlib
import os
import sys
from unittest import mock

BACKEND = os.path.join(os.path.dirname(__file__), "..", "backend")
_STUBBED = (
    "langgraph", "langgraph.graph", "langchain_google_genai", "langchain_core",
    "langchain_core.prompts", "langchain_core.tools", "dotenv",
)


def import_agent():
    """ Return the aegis_agent module, importing it with stubs the first time. """
    if BACKEND not in sys.path:
        sys.path.insert(0, BACKEND)
    if "aegis_agent" in sys.modules:
        return sys.modules["aegis_agent"]

    stubs = {name: mock.MagicMock() for name in _STUBBED}
    stubs["langchain_core.tools"].tool = lambda fn: fn  # used as a decorator at import time
    with mock.patch.dict(sys.modules, stubs):
        module = importlib.import_module("aegis_agent")
    # patch.dict drops modules added inside it on exit; keep the agent importable
    sys.modules["aegis_agent"] = module
    return module
