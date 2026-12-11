"""
Reproducible drift-detection benchmark.

    python -m benchmark.run --seed 42

Standard library only. The Tier-1 monitor and the risk gate are the real ones from
backend/, so the benchmark exercises the same code as the deployed system.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
