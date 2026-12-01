"""
LangGraph State Definition for Phase 3 Autonomous Coding Agent
"""

from typing import Any, Dict, List, Optional, TypedDict


class CodingAgentState(TypedDict, total=False):
    ticket_id: str
    ticket_message: str
    classification: str
    project: str
    branch_name: str
    base_branch: str
    allow_protected_paths: bool

    # Plan & Retrieval
    plan_summary: str
    suspected_files: List[str]
    retrieved_context: List[Dict[str, Any]]
    root_cause: str
    files_read: List[str]

    # Test-first reproduction + Editing + Retries
    repro_test_written: bool
    baseline_test_output: str
    baseline_test_passed: Optional[bool]
    edit_summary: str
    changed_files: List[str]
    diff: str
    final_test_output: str
    final_test_passed: Optional[bool]
    retries: int

    # Commit & PR outcome
    commit_sha: Optional[str]
    pr_url: Optional[str]
    pr_number: Optional[int]
    pr_label: Optional[str]

    # Safety & Telemetry
    status: str  # "pr_ready" | "tests_failing" | "needs_human" | "budget_exceeded" | "refused"
    budget_stopped: bool
    stop_reason: str
    tool_audit_log: List[Dict[str, Any]]
    trace: List[Dict[str, Any]]
