"""
FixDesk Phase 3 Autonomous Coding Agent
---------------------------------------
Takes routed developer tickets (frontend_bug, backend_bug, api_issue),
reproduces bugs test-first inside an isolated git worktree on a `fix/*` branch,
verifies fixes with allowlisted tests, and opens a PR for human review.
Never touches `main` and never merges.
"""

from backend.coding_agent.adapter import CodingAgentAdapter, get_coding_agent_adapter
from backend.coding_agent.graph import run_coding_agent_for_ticket

__all__ = [
    "CodingAgentAdapter",
    "get_coding_agent_adapter",
    "run_coding_agent_for_ticket",
]
