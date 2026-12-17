"""Shared setup for the 2026-12-17 audit's property-based tests (audit/2026-12-17/README.md).

The engine's modules import each other as top-level packages (`pipeline.*`, `report.*`, `config`), exactly as
geper/conftest.py arranges for geper/tests, so geper/ goes on sys.path first.

Hypothesis runs DERANDOMIZED by default (profile "audit"): the same examples every run, so a failure seen once is seen again
by anyone re-running the command in the report. `HYPOTHESIS_PROFILE=explore` searches with fresh randomness and more
examples. Every input is synthetic: random reference sequences and made-up variants, never patient data.
"""

from __future__ import annotations

import os
import sys
import tempfile

# geper/utils/logger.py opens a rotating file under $GEPER_LOG_DIR (default: ./logs) at first import. Point it at a
# throwaway directory so a test run never leaves a log file (which may hold the sentinel values) inside the repo.
os.environ.setdefault("GEPER_LOG_DIR", tempfile.mkdtemp(prefix="geper-qa-logs-"))

from hypothesis import HealthCheck, settings  # noqa: E402

GEPER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "geper"))
if GEPER_DIR not in sys.path:
    sys.path.insert(0, GEPER_DIR)

settings.register_profile(
    "audit",
    derandomize=True,
    max_examples=300,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
    print_blob=True,
)
settings.register_profile(
    "explore",
    max_examples=3000,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
    print_blob=True,
)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "audit"))
