"""
Compiled LangGraph Graph for Support Desk:
Classify -> Specialist Router (Frontend | Backend/API | Data | Deploy | Question | Triage)
-> Code/Doc/Sandbox Investigation -> Propose/Test/Await_Approval (for data_issue & code_bug)
-> Apply_Fix (after HITL approval) -> Notify -> END
Uses LangGraph MemorySaver checkpointer for Human-in-the-Loop approval pausing.
"""

from langgraph.graph import StateGraph, END

from backend.agent.checkpointer import get_checkpointer

from backend.agent.support_state import SupportState
from backend.agent.support_nodes import (
    classify_node,
    frontend_agent_node,
    backend_api_agent_node,
    data_agent_node,
    deploy_agent_node,
    question_agent_node,
    triage_node,
    propose_fix_node,
    test_fix_node,
    await_approval_node,
    apply_fix_node,
    notify_node,
)


def route_after_classify(state: SupportState) -> str:
    """Route classified tickets into their scoped specialist LangGraph node."""
    if state.get("needs_triage"):
        return "triage"
    classification = state.get("classification", "other")
    if classification == "frontend_bug":
        return "frontend_agent"
    if classification in ("backend_bug", "api_issue", "code_bug"):
        return "backend_api_agent"
    if classification == "data_issue":
        return "data_agent"
    if classification == "deploy_request":
        return "deploy_agent"
    if classification == "question":
        return "question_agent"
    return "triage"


def route_after_backend_api(state: SupportState) -> str:
    """
    Legacy `demo_target` `code_bug` flows continue through sandbox patch verification + HITL gate.
    Phase 2 repo `backend_bug`/`api_issue` reports attach Phase 1 Code RAG context and notify directly.
    """
    if state.get("classification") == "code_bug":
        return "propose_fix"
    return "notify"


def route_after_test(state: SupportState) -> str:
    """
    Decides whether to retry fix proposal (capped at 2 retries) or advance to approval gate.
    """
    test_res = state.get("test_results", {})
    passed = test_res.get("passed", False)
    retries = state.get("retry_count", 0)

    if passed:
        return "await_approval"

    if retries < 2:
        return "propose_fix"

    return "await_approval"


def route_after_approval(state: SupportState) -> str:
    """
    If ticket was classified as a question or is pre-approved, routes directly to notify.
    Otherwise, pauses at Human-in-the-Loop gateway before apply_fix.
    """
    classification = state.get("classification")
    if classification == "question":
        return "notify"
    return "apply_fix"


def create_support_graph(checkpointer=None):
    """
    Builds and compiles the Support Desk LangGraph workflow.
    Configures interrupt_before=['apply_fix'] to ensure code/data changes pause for approval.
    """
    workflow = StateGraph(SupportState)

    # 1. Register Nodes
    workflow.add_node("classify", classify_node)
    workflow.add_node("frontend_agent", frontend_agent_node)
    workflow.add_node("backend_api_agent", backend_api_agent_node)
    workflow.add_node("data_agent", data_agent_node)
    workflow.add_node("deploy_agent", deploy_agent_node)
    workflow.add_node("question_agent", question_agent_node)
    workflow.add_node("triage", triage_node)
    workflow.add_node("propose_fix", propose_fix_node)
    workflow.add_node("test_fix", test_fix_node)
    workflow.add_node("await_approval", await_approval_node)
    workflow.add_node("apply_fix", apply_fix_node)
    workflow.add_node("notify", notify_node)

    # 2. Entry + Specialist Routing
    workflow.set_entry_point("classify")
    workflow.add_conditional_edges(
        "classify",
        route_after_classify,
        {
            "frontend_agent": "frontend_agent",
            "backend_api_agent": "backend_api_agent",
            "data_agent": "data_agent",
            "deploy_agent": "deploy_agent",
            "question_agent": "question_agent",
            "triage": "triage",
        },
    )

    workflow.add_edge("frontend_agent", "notify")
    workflow.add_conditional_edges(
        "backend_api_agent",
        route_after_backend_api,
        {
            "propose_fix": "propose_fix",
            "notify": "notify",
        },
    )
    workflow.add_edge("data_agent", "propose_fix")
    workflow.add_edge("question_agent", "propose_fix")
    workflow.add_edge("deploy_agent", "notify")
    workflow.add_edge("triage", "notify")

    workflow.add_edge("propose_fix", "test_fix")

    # 3. Conditional Retry Loop Edge (Retry cap = 2)
    workflow.add_conditional_edges(
        "test_fix",
        route_after_test,
        {
            "propose_fix": "propose_fix",
            "await_approval": "await_approval",
        },
    )

    # 4. Approval Routing Edge
    workflow.add_conditional_edges(
        "await_approval",
        route_after_approval,
        {
            "notify": "notify",
            "apply_fix": "apply_fix",
        },
    )

    workflow.add_edge("apply_fix", "notify")
    workflow.add_edge("notify", END)

    # Compile with persistent Postgres checkpointer and human-in-the-loop interruption
    memory = checkpointer or get_checkpointer()
    compiled_app = workflow.compile(
        checkpointer=memory,
        interrupt_before=["apply_fix"],
    )
    return compiled_app

# Singleton instance of compiled support graph
support_memory = get_checkpointer()
support_graph = create_support_graph(support_memory)
