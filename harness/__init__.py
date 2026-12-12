"""
Live test harness: repeated trials of the drift scenarios against the real stack.

    python -m harness.run --trials 10                  # all scenarios (needs GEMINI_API_KEY)
    python -m harness.run --scenarios adversarial      # no API key needed
    python -m harness.run --trials 10 --pause 7        # real model; --pause stays under a rate limit
    python -m harness.run --stub-llm --trials 3        # plumbing check, no API key (not a real measurement)
    python -m harness.report --results <run>/results.json   # regenerate docs/live-results.md

Everything runs against a local mock vendor. GitHub is never touched and nothing is merged.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
