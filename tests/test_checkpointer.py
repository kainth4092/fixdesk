"""
Tests for Persistent PostgreSQL LangGraph Checkpointer (`backend/agent/checkpointer.py`).
"""

import asyncio
import uuid
from typing import TypedDict

import psycopg2
from langgraph.graph import END, StateGraph

from backend.agent.checkpointer import (
    PostgresCheckpointSaver,
    ResilientPostgresCheckpointSaver,
    get_checkpointer,
    reset_checkpointer_schema_cache,
)
from backend.agent.graph import build_agent_graph
from backend.agent.support_graph import create_support_graph


class _WorkflowState(TypedDict):
    ticket_id: str
    step_count: int
    approval_status: str
    note: str


def _build_hitl_test_graph(checkpointer):
    wf = StateGraph(_WorkflowState)

    def _propose(state: _WorkflowState) -> dict:
        return {"step_count": state["step_count"] + 1, "note": "proposed"}

    def _apply(state: _WorkflowState) -> dict:
        return {"step_count": state["step_count"] + 10, "note": f"applied:{state['approval_status']}"}

    wf.add_node("propose", _propose)
    wf.add_node("apply_fix", _apply)
    wf.set_entry_point("propose")
    wf.add_edge("propose", "apply_fix")
    wf.add_edge("apply_fix", END)
    return wf.compile(checkpointer=checkpointer, interrupt_before=["apply_fix"])


def test_postgres_checkpointer_survives_graph_restart_and_hitl_resume():
    reset_checkpointer_schema_cache()
    thread_id = f"pg_ckpt_hitl_{uuid.uuid4().hex[:10]}"
    cfg = {"configurable": {"thread_id": thread_id}}

    saver1 = PostgresCheckpointSaver()
    try:
        graph1 = _build_hitl_test_graph(saver1)
        paused = graph1.invoke(
            {"ticket_id": thread_id, "step_count": 1, "approval_status": "pending", "note": ""},
            config=cfg,
        )
        assert paused["step_count"] == 2
        assert paused["note"] == "proposed"

        # Simulate full process restart: brand new checkpointer + compiled graph instance
        saver2 = PostgresCheckpointSaver()
        graph2 = _build_hitl_test_graph(saver2)
        snap = graph2.get_state(cfg)
        assert snap.values["ticket_id"] == thread_id
        assert snap.values["note"] == "proposed"
        assert "apply_fix" in snap.next

        graph2.update_state(cfg, {"approval_status": "approved"})
        resumed = graph2.invoke(None, config=cfg)
        assert resumed["step_count"] == 12
        assert resumed["note"] == "applied:approved"

        history = list(saver2.list(cfg, limit=10))
        assert len(history) >= 2
        assert list(saver2.list(cfg, filter={"source": "loop"}))
    finally:
        saver1.delete_thread(thread_id)
        assert saver1.get_tuple(cfg) is None


def test_postgres_checkpointer_async_and_delete_thread():
    thread_id = f"pg_ckpt_async_{uuid.uuid4().hex[:10]}"
    cfg = {"configurable": {"thread_id": thread_id}}

    async def _run():
        saver_a = PostgresCheckpointSaver()
        graph_a = _build_hitl_test_graph(saver_a)
        await graph_a.ainvoke(
            {"ticket_id": thread_id, "step_count": 5, "approval_status": "pending", "note": ""},
            config=cfg,
        )
        saver_b = PostgresCheckpointSaver()
        tup = await saver_b.aget_tuple(cfg)
        assert tup is not None
        assert tup.checkpoint["channel_values"]["step_count"] == 6
        listed = [item async for item in saver_b.alist(cfg, limit=5)]
        assert len(listed) >= 1
        await saver_b.adelete_thread(thread_id)
        assert await saver_b.aget_tuple(cfg) is None

    asyncio.run(_run())


def test_resilient_checkpointer_fallback_and_graph_wiring(monkeypatch):
    # Wired workflows default to Postgres-backed resilient checkpointer
    monkeypatch.delenv("FIXDESK_CHECKPOINTER", raising=False)
    default_saver = get_checkpointer()
    assert isinstance(default_saver, ResilientPostgresCheckpointSaver)

    chat_g = build_agent_graph()
    support_g = create_support_graph()
    assert isinstance(chat_g.checkpointer, ResilientPostgresCheckpointSaver)
    assert isinstance(support_g.checkpointer, ResilientPostgresCheckpointSaver)

    # DB outage falls back cleanly to MemorySaver without crashing
    def _down_conn():
        raise psycopg2.OperationalError("simulated Postgres outage")

    resilient = ResilientPostgresCheckpointSaver(
        postgres_saver=PostgresCheckpointSaver(conn_factory=_down_conn),
        fallback_to_memory=True,
    )
    tid = f"fallback_{uuid.uuid4().hex[:8]}"
    cfg = {"configurable": {"thread_id": tid}}
    g = _build_hitl_test_graph(resilient)
    out = g.invoke({"ticket_id": tid, "step_count": 0, "approval_status": "pending", "note": ""}, config=cfg)
    assert out["note"] == "proposed"
    assert g.get_state(cfg).values["step_count"] == 1
    resilient.delete_thread(tid)

    # Explicit memory opt-out works cleanly
    monkeypatch.setenv("FIXDESK_CHECKPOINTER", "memory")
    from langgraph.checkpoint.memory import MemorySaver
    assert isinstance(get_checkpointer(), MemorySaver)
