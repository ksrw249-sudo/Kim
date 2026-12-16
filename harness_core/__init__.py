"""HARNESS central control engine (H01).

Tracks business units, tasks, evidence, approvals and release gates under the
HARNESS operating rules. Standard library only, no network access.
"""
from .engine import Harness, HarnessError
from .states import STATES, TRANSITIONS

__all__ = ["Harness", "HarnessError", "STATES", "TRANSITIONS"]
__version__ = "0.1.0"
