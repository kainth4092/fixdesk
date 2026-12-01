"""
Optional Adapter Interface for Plugging External CLI Coding Agents
------------------------------------------------------------------
Allows FixDesk to keep its own safe LangGraph Coding Agent as default while
supporting future CLI coding agents cleanly without UI screen-clicking automation.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Dict, List, Optional


@dataclass
class CodingAgentResult:
    """Normalized execution summary returned by any CodingAgentAdapter implementation."""

    ticket_id: str
    project: str
    status: str  # "pr_ready" | "tests_failing" | "needs_human" | "budget_exceeded" | "refused"
    branch_name: Optional[str] = None
    pr_url: Optional[str] = None
    pr_number: Optional[int] = None
    pr_label: Optional[str] = None
    root_cause: str = ""
    diff: str = ""
    files_read: List[str] = field(default_factory=list)
    changed_files: List[str] = field(default_factory=list)
    baseline_test_output: str = ""
    baseline_test_passed: Optional[bool] = None
    final_test_output: str = ""
    final_test_passed: Optional[bool] = None
    retries: int = 0
    budget_stopped: bool = False
    stop_reason: str = ""
    tool_audit_log: List[Dict[str, Any]] = field(default_factory=list)
    trace: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class CodingAgentAdapter(ABC):
    """Pluggable interface for Coding Agent implementations (default: LangGraphCodingAgent)."""

    adapter_name: str = "base"

    @abstractmethod
    def run_ticket(
        self,
        ticket: Dict[str, Any],
        *,
        allow_protected_paths: bool = False,
        config_path: Optional[str] = None,
        llm_runner: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
        github_client: Optional[Any] = None,
    ) -> CodingAgentResult:
        """Execute a bugfix workflow for `ticket` and return a normalized CodingAgentResult."""


class LangGraphCodingAgent(CodingAgentAdapter):
    """Default FixDesk Coding Agent backed by LangGraph + allowlisted tools + MemorySaver."""

    adapter_name = "langgraph_default"

    def run_ticket(
        self,
        ticket: Dict[str, Any],
        *,
        allow_protected_paths: bool = False,
        config_path: Optional[str] = None,
        llm_runner: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
        github_client: Optional[Any] = None,
    ) -> CodingAgentResult:
        from backend.coding_agent.graph import run_coding_agent_for_ticket

        raw = run_coding_agent_for_ticket(
            ticket=ticket,
            allow_protected_paths=allow_protected_paths,
            config_path=config_path,
            llm_runner=llm_runner,
            github_client=github_client,
        )
        return CodingAgentResult(**{k: v for k, v in raw.items() if k in CodingAgentResult.__dataclass_fields__})


def get_coding_agent_adapter(name: Optional[str] = None) -> CodingAgentAdapter:
    """Factory returning the active CodingAgentAdapter (defaults cleanly to LangGraphCodingAgent)."""
    selected = (name or "langgraph_default").strip().lower()
    if selected in ("", "default", "langgraph", "langgraph_default"):
        return LangGraphCodingAgent()
    raise ValueError(f"Unsupported coding agent adapter '{selected}'.")
