"""
FastAPI Application Entrypoint for Fixdesk
------------------------------------------------------
Exposes REST API endpoints:
- GET  /health: Health check and database connectivity audit
- POST /chat: Autonomous conversational AI powered by LangGraph agent
- GET  /data-quality: PySpark data quality audit metrics
- GET  /sources: Indexed company policy documents and chunk counts
"""

import os
import sys
import uuid
import json
import logging
from contextlib import asynccontextmanager
from typing import Optional, List, Dict, Any, Literal
from pydantic import BaseModel, Field
from fastapi import FastAPI, HTTPException, Request, Response, status, UploadFile, File, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from dotenv import load_dotenv
import psycopg2
from psycopg2.extras import RealDictCursor

# Add project root to sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.agent.graph import agent_graph
from backend.auth import (
    LoginRateLimitError,
    OperatorSession,
    authenticate_and_issue_cookie,
    clear_session_cookie,
    get_auth_config,
    get_optional_operator,
    require_operator,
    require_operator_csrf,
    require_role,
)
from backend.coding_agent.pr_poller import (
    handle_github_webhook_payload,
    poll_open_prs_once,
    pr_poller_worker,
)
from backend.hardening import (
    KillSwitchActiveError,
    StaleWebhookError,
    WebhookReplayError,
    assert_agents_not_paused,
    check_and_record_webhook_delivery,
    configure_structured_logging,
    enqueue_dead_letter,
    get_background_job,
    get_kill_switch_state,
    list_background_jobs,
    list_dead_letters,
    set_kill_switch_state,
    submit_background_agent_job,
    update_dead_letter,
)
from backend.rag.retrieval import list_indexed_sources, get_db_connection
from backend.support.channel_manager import channel_manager
from backend.support.security import redact_secrets
from mcp_server.tools import get_data_quality_report

load_dotenv()

configure_structured_logging()
logger = logging.getLogger("FastAPIServer")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Starts background channel workers and PR poller when backend launches."""
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            channel_manager.start_all()
        except Exception as e:
            logger.warning(f"Channel manager startup error: {e}")
        try:
            pr_poller_worker.start()
        except Exception as e:
            logger.warning(f"PR poller startup error: {e}")
    yield
    try:
        pr_poller_worker.stop()
    except Exception:
        pass
    try:
        channel_manager.stop_all()
    except Exception:
        pass


app = FastAPI(
    title="Fixdesk API",
    description="Fixdesk autonomous operations workbench combining PySpark data telemetry, pgvector docs, and safe remediation",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS configuration (explicit origins required when allow_credentials=True)
allowed_origins_env = os.environ.get("ALLOWED_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000")
origins = [o.strip() for o in allowed_origins_env.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ------------------------------------------------------------------------------
# Request & Response Schemas
# ------------------------------------------------------------------------------
class ChatRequest(BaseModel):
    query: str = Field(..., min_length=1, description="User's plain English question", json_schema_extra={"example": "What are the top 5 item types by sales?"})
    thread_id: Optional[str] = Field(None, description="Optional UUID for conversation memory session")
    route: Optional[Literal["auto", "data", "docs", "both"]] = Field(None, description="Optional explicit routing mode override")

class ExecutionTrace(BaseModel):
    route: str
    tools_called: List[str]
    retries: int
    is_grounded: bool
    feedback: Optional[str] = None

class ChatResponse(BaseModel):
    answer: str
    tools_used: List[str]
    sources: List[Dict[str, Any]]
    trace: ExecutionTrace
    thread_id: str

# ------------------------------------------------------------------------------
# API Endpoints
# ------------------------------------------------------------------------------
@app.get("/status", status_code=status.HTTP_200_OK)
@app.get("/health", status_code=status.HTTP_200_OK)
def get_system_status():
    """
    Returns real live telemetry across active local or GCP backends:
    - Active storage, vector, file store, LLM, and embedding backend flags
    - Sales records count & indexed document chunks count
    - ADC readiness & daily AI budget status
    """
    from backend.cloud.auth import check_adc_status
    from backend.cloud.budget import get_budget_status
    from backend.cloud.config import get_document_rag_backend
    from backend.cloud.factories import (
        get_embedding_client,
        get_file_store,
        get_llm_client,
        get_sales_store,
        get_vector_store,
    )

    sales_store = get_sales_store()
    vector_store = get_vector_store()
    file_store = get_file_store()

    sales_health = sales_store.health_check()
    vec_health = vector_store.health_check()

    db_status = sales_health.get("database", "disconnected")
    sales_count = int(sales_health.get("sales_records", 0) or 0)
    vector_chunks_count = int(vec_health.get("indexed_chunks", 0) or 0)
    vector_extension_ready = bool(vec_health.get("pgvector_ready", False))

    llm_client = None
    try:
        llm_client = get_llm_client()
    except Exception:
        llm_client = None
    emb_client = get_embedding_client()
    has_live_llm = bool(llm_client and llm_client.is_configured())

    adc_status = check_adc_status()
    budget_status = get_budget_status()
    kill_switch_state = get_kill_switch_state()

    available_tools = [
        {"name": "query_sales", "description": "Read-only SQL query against structured sales data", "type": "sql"},
        {"name": "search_docs", "description": "Semantic search over policy vector embeddings", "type": "rag"},
        {"name": "get_data_quality_report", "description": "PySpark data quality audit metrics", "type": "quality"},
        {"name": "get_ticket_context", "description": "Retrieve support ticket telemetry and context", "type": "support"},
        {"name": "run_data_quality_checks", "description": "Live schema and invariant checks", "type": "support"},
        {"name": "preview_fix", "description": "Dry-run remediation fix in isolated sandbox", "type": "support"},
        {"name": "apply_fix", "description": "Commit approved remediation to production", "type": "support"}
    ]

    return {
        "status": "healthy" if db_status == "connected" else "degraded",
        "database": db_status,
        "pgvector_ready": vector_extension_ready,
        "sales_records": sales_count,
        "indexed_chunks": vector_chunks_count,
        "tools_count": len(available_tools),
        "tools": available_tools,
        "llm_live_mode": has_live_llm,
        "llm_model": os.environ.get("LLM_MODEL", "gemini-3.5-flash-lite"),
        "embedding_model": os.environ.get("EMBEDDING_MODEL", "gemini-embedding-2"),
        "embedding_dimension": 768,
        "storage_backend": sales_store.backend_name,
        "vector_backend": vector_store.backend_name,
        "file_store_backend": file_store.backend_name,
        "llm_backend": llm_client.backend_name if llm_client else "unconfigured",
        "embedding_backend": emb_client.backend_name,
        "document_rag_backend": get_document_rag_backend(),
        "adc_status": adc_status,
        "ai_budget": budget_status,
        "kill_switch": kill_switch_state,
    }


@app.get("/healthz", status_code=status.HTTP_200_OK)
def liveness_endpoint():
    """Lightweight liveness probe for container orchestrators."""
    return {"status": "alive"}


@app.get("/readyz", status_code=status.HTTP_200_OK)
def readiness_endpoint(response: Response):
    """Readiness probe verifying PostgreSQL connectivity, Kill Switch state, and budget health."""
    from backend.cloud.budget import get_budget_status
    from backend.cloud.factories import get_sales_store, get_vector_store

    sales_health = get_sales_store().health_check()
    vec_health = get_vector_store().health_check()
    db_ok = sales_health.get("database") == "connected"
    ks = get_kill_switch_state()
    budget = get_budget_status()
    ready = bool(db_ok and not ks.get("enabled"))
    if not db_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {
        "status": "ready" if ready else ("paused" if ks.get("enabled") and db_ok else "not_ready"),
        "database": sales_health.get("database", "disconnected"),
        "pgvector_ready": bool(vec_health.get("pgvector_ready", False)),
        "kill_switch": ks,
        "ai_budget": budget,
    }


@app.post("/chat", response_model=ChatResponse, status_code=status.HTTP_200_OK)
def chat_endpoint(payload: ChatRequest):
    """
    Executes the autonomous LangGraph agent:
    1. Router: classifies intent (data, docs, or both)
    2. Agent: decides and executes MCP tools
    3. Answer: synthesizes grounded response with source citations
    4. Check: verifies factual groundedness with a max 2 retry cap
    5. Persistence: records chat exchange into PostgreSQL conversations and messages tables.
    """
    try:
        assert_agents_not_paused()
    except KillSwitchActiveError as kse:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(kse))
    thread_id = payload.thread_id or str(uuid.uuid4())
    config = {"configurable": {"thread_id": thread_id}}
    
    initial_state = {
        "user_query": payload.query,
        "messages": [{"role": "user", "content": payload.query}],
        "retry_count": 0,
        "route": payload.route if payload.route in ("data", "docs", "both") else "",
    }
    
    try:
        final_state = agent_graph.invoke(initial_state, config=config)
        
        trace_data = final_state.get("trace", {})
        trace = ExecutionTrace(
            route=trace_data.get("route", final_state.get("route", "docs")),
            tools_called=trace_data.get("tools_called", final_state.get("tools_used", [])),
            retries=trace_data.get("retries", final_state.get("retry_count", 0)),
            is_grounded=trace_data.get("is_grounded", final_state.get("is_grounded", True)),
            feedback=trace_data.get("feedback")
        )

        final_answer = final_state.get("final_answer", "No answer generated.")
        tools_used = final_state.get("tools_used", [])
        sources = final_state.get("sources", [])

        # Persist conversation and messages to PostgreSQL
        try:
            db_conn = get_db_connection(readonly=False)
            db_conn.autocommit = True
            db_cur = db_conn.cursor()
            
            # Upsert conversation
            db_cur.execute("""
                INSERT INTO conversations (id, title, updated_at)
                VALUES (%s, %s, CURRENT_TIMESTAMP)
                ON CONFLICT (id) DO UPDATE SET updated_at = CURRENT_TIMESTAMP;
            """, (thread_id, payload.query[:60]))
            
            # Insert user message
            user_msg_id = f"msg_{uuid.uuid4().hex[:12]}"
            db_cur.execute("""
                INSERT INTO messages (id, conversation_id, role, content)
                VALUES (%s, %s, 'user', %s);
            """, (user_msg_id, thread_id, payload.query))
            
            # Insert assistant message
            asst_msg_id = f"msg_{uuid.uuid4().hex[:12]}"
            db_cur.execute("""
                INSERT INTO messages (id, conversation_id, role, content, tools_used, sources, trace)
                VALUES (%s, %s, 'assistant', %s, %s, %s, %s);
            """, (
                asst_msg_id,
                thread_id,
                final_answer,
                json.dumps(tools_used),
                json.dumps(sources),
                json.dumps(trace_data)
            ))
            
            db_cur.close()
            db_conn.close()
        except Exception as persist_err:
            logger.warning(f"Could not persist conversation message to DB: {persist_err}")
        
        return ChatResponse(
            answer=final_answer,
            tools_used=tools_used,
            sources=sources,
            trace=trace,
            thread_id=thread_id
        )
    except Exception as e:
        logger.error(f"Error processing chat request: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Agent workflow error: {str(e)}"
        )

@app.get("/conversations", status_code=status.HTTP_200_OK)
def list_conversations_endpoint():
    """Retrieves all persisted chat conversations from PostgreSQL."""
    conn = None
    try:
        conn = get_db_connection(readonly=True)
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute("""
            SELECT c.id, c.title, c.created_at, c.updated_at,
                   COUNT(m.id) as message_count,
                   (SELECT content FROM messages WHERE conversation_id = c.id AND role = 'user' ORDER BY created_at ASC LIMIT 1) as initial_query
            FROM conversations c
            LEFT JOIN messages m ON c.id = m.conversation_id
            GROUP BY c.id
            ORDER BY c.updated_at DESC;
        """)
        rows = cursor.fetchall()
        cursor.close()
        return {"status": "SUCCESS", "conversations": [dict(r) for r in rows]}
    except Exception as e:
        logger.error(f"Error fetching conversations: {e}")
        return {"status": "SUCCESS", "conversations": []}
    finally:
        if conn:
            conn.close()

@app.get("/conversations/{conversation_id}", status_code=status.HTTP_200_OK)
def get_conversation_endpoint(conversation_id: str):
    """Retrieves a conversation and all its persisted messages, traces, and citations."""
    conn = None
    try:
        conn = get_db_connection(readonly=True)
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute("SELECT * FROM conversations WHERE id = %s;", (conversation_id,))
        conv = cursor.fetchone()
        if not conv:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Conversation '{conversation_id}' not found.")
            
        cursor.execute("""
            SELECT id, role, content, tools_used, sources, trace, created_at
            FROM messages
            WHERE conversation_id = %s
            ORDER BY created_at ASC;
        """, (conversation_id,))
        msgs = cursor.fetchall()
        cursor.close()
        
        return {
            "conversation": dict(conv),
            "messages": [dict(m) for m in msgs]
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching conversation {conversation_id}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))
    finally:
        if conn:
            conn.close()

@app.get("/data-quality", status_code=status.HTTP_200_OK)
def data_quality_endpoint():
    """
    Returns the real PySpark data quality audit metrics stored in PostgreSQL.
    """
    res = get_data_quality_report()
    if res.get("status") == "SUCCESS":
        return res.get("report")
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=res.get("error", "Data quality report not found. Run PySpark pipeline first.")
    )

@app.get("/documents", status_code=status.HTTP_200_OK)
def list_documents_endpoint():
    """Returns live list of indexed policy documents and chunk counts from PostgreSQL."""
    sources = list_indexed_sources()
    total_chunks = sum(int(s.get("total_chunks", 0)) for s in sources)
    return {
        "status": "SUCCESS",
        "total_documents": len(sources),
        "total_chunks": total_chunks,
        "documents": sources
    }

@app.get("/documents/{document_id}/chunks", status_code=status.HTTP_200_OK)
def get_document_chunks_endpoint(document_id: str):
    """Returns all individual chunks stored in pgvector for a specific document."""
    from backend.rag.retrieval import get_document_chunks
    chunks = get_document_chunks(document_id)
    if not chunks:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No chunks found for document '{document_id}'."
        )
    return {
        "status": "SUCCESS",
        "document_id": document_id,
        "total_chunks": len(chunks),
        "chunks": chunks
    }

@app.get("/sources", status_code=status.HTTP_200_OK)
def sources_endpoint():
    """Backward compatibility alias for /documents."""
    sources = list_indexed_sources()
    return {
        "status": "SUCCESS",
        "total_documents": len(sources),
        "documents": sources
    }

_SAMPLE_QUESTIONS_CACHE = None

@app.get("/sample-questions", status_code=status.HTTP_200_OK)
def get_sample_questions_endpoint():
    """
    Generates dynamic starter questions strictly from real content via active SalesStore & VectorStore.
    Returns an empty list if there is no data or documents loaded yet.
    """
    global _SAMPLE_QUESTIONS_CACHE
    if _SAMPLE_QUESTIONS_CACHE is not None:
        return {"status": "SUCCESS", "starters": _SAMPLE_QUESTIONS_CACHE}

    try:
        from backend.cloud.factories import get_sales_store, get_vector_store
        from mcp_server.tools import get_schema_metadata

        sales_store = get_sales_store()
        vector_store = get_vector_store()

        meta = get_schema_metadata()
        cat_cols = meta.get("categorical_columns", [])
        num_cols = meta.get("numeric_columns", [])

        sales_count = sales_store.get_sales_count()
        doc_count = vector_store.count_chunks()

        if sales_count == 0 and doc_count == 0:
            return {"status": "SUCCESS", "starters": []}

        starters = []
        num_idx = 1

        if sales_count > 0 and (cat_cols or num_cols):
            primary_num = num_cols[0] if num_cols else "id"
            primary_cat = cat_cols[0] if cat_cols else None

            top_type_name = None
            second_type_name = None
            if primary_cat:
                top_vals = sales_store.get_top_categorical_values(primary_cat, limit=2)
                if top_vals:
                    top_type_name = top_vals[0]
                if len(top_vals) > 1:
                    second_type_name = top_vals[1]

            if top_type_name:
                starters.append({
                    "num": f"{num_idx:02d}",
                    "label": f"{top_type_name} Summary",
                    "caption": f"Calculates total {primary_num} for {top_type_name}.",
                    "query": f"What is the total {primary_num} and count for {top_type_name} in {primary_cat}?",
                    "route": "data"
                })
                num_idx += 1

            if second_type_name:
                starters.append({
                    "num": f"{num_idx:02d}",
                    "label": f"{second_type_name} Analysis",
                    "caption": f"Calculates average metrics for {second_type_name}.",
                    "query": f"What is the average {primary_num} for {second_type_name}?",
                    "route": "data"
                })
                num_idx += 1
            elif not top_type_name and primary_num:
                starters.append({
                    "num": f"{num_idx:02d}",
                    "label": f"{primary_num.title()} Overview",
                    "caption": f"Calculates summary statistics for {primary_num}.",
                    "query": f"What are the total and average values of {primary_num}?",
                    "route": "data"
                })
                num_idx += 1

        if doc_count > 0:
            for doc in vector_store.list_indexed_sources()[:2]:
                title = doc.get("sample_title") or doc.get("source_file")
                starters.append({
                    "num": f"{num_idx:02d}",
                    "label": title,
                    "caption": f"Searches operational procedures in {doc.get('source_file')}.",
                    "query": f"What are the key policy guidelines outlined in {doc.get('source_file')}?",
                    "route": "docs"
                })
                num_idx += 1

        if sales_count > 0 and doc_count > 0 and starters:
            top_kw = starters[0]["label"].split()[0]
            starters.append({
                "num": f"{num_idx:02d}",
                "label": f"{top_kw} & Guidelines",
                "caption": "Correlates quantitative metrics with operational policies.",
                "query": f"What are total metrics for {top_kw}, and what operational rules apply?",
                "route": "both"
            })

        _SAMPLE_QUESTIONS_CACHE = starters
        return {"status": "SUCCESS", "starters": starters}
    except Exception as e:
        logger.error(f"Error generating dynamic sample questions: {e}")
        return {"status": "ERROR", "error": str(e), "starters": []}

# ------------------------------------------------------------------------------
# Single-User Operator Authentication Endpoints
# ------------------------------------------------------------------------------
class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)


@app.get("/auth/me", status_code=status.HTTP_200_OK)
def get_auth_me_endpoint(request: Request):
    """Return current session authentication state, role & CSRF token (read-only)."""
    cfg = get_auth_config()
    session = get_optional_operator(request)
    return {
        "authenticated": session is not None,
        "username": session.username if session else None,
        "role": session.role if session else None,
        "csrf_token": session.csrf_token if session else None,
        "configured": cfg["configured"],
        "roles_configured": cfg.get("roles_configured", []),
    }


@app.post("/auth/login", status_code=status.HTTP_200_OK)
def login_endpoint(payload: LoginRequest, request: Request, response: Response):
    """Authenticate operator (`viewer`, `reviewer`, `admin`) with rate limiting & httpOnly cookie."""
    try:
        session = authenticate_and_issue_cookie(
            request,
            response,
            username=payload.username,
            password=payload.password,
        )
        return {
            "status": "SUCCESS",
            "authenticated": True,
            "username": session.username,
            "role": session.role,
            "csrf_token": session.csrf_token,
        }
    except LoginRateLimitError as rle:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(rle),
        )


@app.post("/auth/logout", status_code=status.HTTP_200_OK)
def logout_endpoint(request: Request, response: Response):
    """Clear operator session cookie cleanly (enforces CSRF when already signed in)."""
    session = get_optional_operator(request)
    if session is not None:
        require_operator_csrf(request)
    clear_session_cookie(request, response)
    return {"status": "SUCCESS", "authenticated": False}


# ------------------------------------------------------------------------------
# Support Desk Endpoints (Human-in-the-Loop Remediation)
# ------------------------------------------------------------------------------
class SupportMessageRequest(BaseModel):
    message: str = Field(..., min_length=1, description="Client problem or inquiry message")
    client_name: Optional[str] = Field(None, description="Name of reporting client")
    sender: Optional[str] = Field(None, description="Alias for client_name")
    client_email: Optional[str] = Field(None, description="Client email address")
    sender_email: Optional[str] = Field(None, description="Alias for client_email")
    channel: Optional[str] = Field("webhook", description="Channel origin (telegram, slack, email, teams, simulated, webhook, or custom label)")
    target_project: Optional[str] = Field(None, description="Optional target codebase slug from projects.yaml")
    thread_id: Optional[str] = Field(None, description="Optional thread identifier to group follow-ups")
    action: Optional[str] = Field(None, description="Optional directive field (channels cannot approve/reject)")

    def get_client_name(self) -> str:
        return self.client_name or self.sender or "Client User"

    def get_client_email(self) -> str:
        return self.client_email or self.sender_email or "client@example.com"

class ApproveTicketRequest(BaseModel):
    operator_name: Optional[str] = Field("human_operator", description="Ignored in favor of authenticated operator")
    environment: str = Field("staging", description="Target deploy environment (strictly staging only)")
    dry_run: Optional[bool] = Field(None, description="Optional override for staging dry-run mode")

class RejectTicketRequest(BaseModel):
    reason: str = Field(..., min_length=1, description="Mandatory reason for rejection")
    operator_name: Optional[str] = Field("human_operator", description="Ignored in favor of authenticated operator")

class ToggleChannelRequest(BaseModel):
    enabled: bool = Field(..., description="Whether the channel background worker should run")


class KillSwitchRequest(BaseModel):
    enabled: bool = Field(..., description="True pauses all agent & deploy actions; False resumes")
    reason: str = Field("", description="Optional reason shown across Support Desk UI")


class CodingAgentRunRequest(BaseModel):
    allow_protected_paths: bool = Field(False, description="Explicit human override allowing protected paths")
    adapter_name: Optional[str] = Field(None, description="Optional coding agent adapter identifier")


@app.get("/ops/status", status_code=status.HTTP_200_OK)
def get_ops_status_endpoint():
    """Read-only operational status: Kill Switch, daily AI token/cost budget, and DLQ count."""
    from backend.cloud.budget import get_budget_status

    dlq_rows = list_dead_letters(limit=50)
    pending_dlq = sum(1 for row in dlq_rows if row.get("status") == "pending")
    return {
        "status": "SUCCESS",
        "kill_switch": get_kill_switch_state(),
        "ai_budget": get_budget_status(),
        "dlq_pending_count": pending_dlq,
        "dlq_total_count": len(dlq_rows),
    }


@app.post("/ops/kill-switch", status_code=status.HTTP_200_OK)
def toggle_kill_switch_endpoint(
    payload: KillSwitchRequest,
    operator: OperatorSession = Depends(require_role("admin")),
):
    """Pause or resume all agent, coding, verification, and deploy actions (Admin + CSRF only)."""
    state_out = set_kill_switch_state(
        payload.enabled,
        reason=payload.reason,
        updated_by=f"{operator.username} ({operator.role})",
    )
    return {"status": "SUCCESS", "operator": operator.username, "role": operator.role, "kill_switch": state_out}


@app.get("/ops/dlq", status_code=status.HTTP_200_OK)
def list_dlq_endpoint():
    """Return latest failed inbound messages captured in the Dead-Letter Queue."""
    items = list_dead_letters(limit=50)
    return {"status": "SUCCESS", "items": items, "pending_count": sum(1 for i in items if i.get("status") == "pending")}


@app.post("/ops/dlq/{dlq_id}/retry", status_code=status.HTTP_200_OK)
def retry_dlq_endpoint(
    dlq_id: str,
    operator: OperatorSession = Depends(require_role("admin")),
):
    """Retry processing a failed message from the Dead-Letter Queue (Admin + CSRF only)."""
    from backend.support.service import retry_dead_letter_entry

    try:
        out = retry_dead_letter_entry(
            dlq_id,
            operator_name=operator.username,
            operator_role=operator.role,
        )
        return {"status": "SUCCESS", "operator": operator.username, **out}
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(ve))
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=redact_secrets(str(exc)))


@app.post("/ops/dlq/{dlq_id}/dismiss", status_code=status.HTTP_200_OK)
def dismiss_dlq_endpoint(
    dlq_id: str,
    operator: OperatorSession = Depends(require_role("admin")),
):
    """Dismiss a Dead-Letter Queue item cleanly (Admin + CSRF only)."""
    updated = update_dead_letter(dlq_id, status_val="dismissed")
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"DLQ item '{dlq_id}' not found.")
    return {"status": "SUCCESS", "operator": operator.username, "dlq": updated}


@app.get("/ops/jobs", status_code=status.HTTP_200_OK)
def list_ops_jobs_endpoint(
    ticket_id: Optional[str] = None,
    kind: Optional[str] = None,
    limit: int = 50,
    _operator: OperatorSession = Depends(require_operator),
):
    """List background Coding Agent / Verification jobs (Authenticated Operator only)."""
    jobs = list_background_jobs(ticket_id=ticket_id, kind=kind, limit=limit)
    active_count = sum(1 for j in jobs if j.get("status") in {"queued", "running"})
    return {"status": "SUCCESS", "jobs": jobs, "active_count": active_count}


@app.get("/ops/jobs/{job_id}", status_code=status.HTTP_200_OK)
def get_ops_job_endpoint(
    job_id: str,
    _operator: OperatorSession = Depends(require_operator),
):
    """Return status and result of a background agent job (Authenticated Operator only)."""
    job = get_background_job(job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job '{job_id}' not found.")
    return {"status": "SUCCESS", "job": job}


@app.get("/support/channels", status_code=status.HTTP_200_OK)
def list_support_channels_endpoint():
    """Returns live connection status, mode, error reason, and last activity per support channel."""
    return {
        "status": "SUCCESS",
        "channels": channel_manager.get_all_statuses(),
    }


@app.post("/support/channels/{channel_id}/toggle", status_code=status.HTTP_200_OK)
def toggle_support_channel_endpoint(
    channel_id: str,
    payload: ToggleChannelRequest,
    operator: OperatorSession = Depends(require_role("admin")),
):
    """Enables or pauses a specific Support Desk channel worker (Admin + CSRF only)."""
    try:
        updated = channel_manager.toggle_channel(channel_id, payload.enabled)
        return {
            "status": "SUCCESS",
            "operator": operator.username,
            "channel": updated,
            "channels": channel_manager.get_all_statuses(),
        }
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(ve))


@app.post("/support/messages", status_code=status.HTTP_200_OK)
def create_support_message_endpoint(payload: SupportMessageRequest):
    """
    Receives an incoming client message from UI Simulator or HTTP Webhook.
    Never allows channels or webhooks to approve/reject/merge tickets.
    """
    if payload.action and payload.action.strip().lower() in ("approve", "reject", "merge"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Channels and webhooks cannot approve, reject, or merge tickets. Use the authenticated FixDesk Web UI.",
        )
    try:
        from backend.support.service import (
            ChannelPermissionError,
            RateLimitExceededError,
            submit_support_message,
        )
        ticket = submit_support_message(
            message=payload.message,
            client_name=payload.get_client_name(),
            client_email=payload.get_client_email(),
            channel=payload.channel or "webhook",
            target_project=payload.target_project,
            thread_id=payload.thread_id,
        )
        return ticket
    except ChannelPermissionError as pe:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(pe))
    except RateLimitExceededError as rle:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(rle))
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))
    except Exception as e:
        logger.error(f"Error processing support message: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Support workflow error: {str(e)}"
        )

@app.get("/support/tickets", status_code=status.HTTP_200_OK)
def list_support_tickets_endpoint(project: Optional[str] = None):
    """Lists support tickets ordered by latest creation date, optionally filtered by target_project."""
    try:
        from backend.support.service import list_support_tickets
        tickets = list_support_tickets(project=project)
        return {"tickets": tickets, "total": len(tickets), "project": project}
    except Exception as e:
        logger.error(f"Error listing support tickets: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))

@app.get("/support/tickets/{ticket_id}", status_code=status.HTTP_200_OK)
def get_support_ticket_endpoint(ticket_id: str):
    """Retrieves full support ticket details, execution trace, verification report, and audit trail."""
    try:
        from backend.support.service import get_support_ticket
        from backend.verification.storage import load_verification_report

        ticket = get_support_ticket(ticket_id)
        if not ticket:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Ticket '{ticket_id}' not found.")
        disk_report = load_verification_report(ticket_id)
        if disk_report and not ticket.get("verification_report"):
            ticket["verification_report"] = disk_report
        return ticket
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching ticket {ticket_id}: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))

@app.get("/support/tickets/{ticket_id}/evidence/{filename}", status_code=status.HTTP_200_OK)
def get_ticket_evidence_file_endpoint(ticket_id: str, filename: str):
    """Serve stored Playwright screenshot PNGs or report.json strictly from local verification storage."""
    from backend.verification.storage import resolve_evidence_file

    try:
        path = resolve_evidence_file(ticket_id, filename)
        media_type = "image/png" if path.suffix.lower() == ".png" else "application/json"
        return FileResponse(str(path), media_type=media_type)
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))
    except PermissionError as pe:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(pe))
    except FileNotFoundError as fnf:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(fnf))

@app.get("/support/tickets/{ticket_id}/verification", status_code=status.HTTP_200_OK)
def get_ticket_verification_endpoint(ticket_id: str):
    """Read-only endpoint returning local verification report JSON for a ticket."""
    from backend.support.service import get_support_ticket
    from backend.verification.storage import load_verification_report

    ticket = get_support_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Ticket '{ticket_id}' not found.")
    report = load_verification_report(ticket_id) or ticket.get("verification_report") or {}
    return {"ticket_id": ticket_id, "verification_report": report}

def _enqueue_ticket_agent_job(
    kind: str,
    ticket_id: str,
    worker_fn,
    operator: OperatorSession,
) -> JSONResponse:
    """Validate Kill Switch & ticket eligibility upfront, then enqueue a background agent job."""
    from backend.support.service import get_support_ticket

    assert_agents_not_paused()
    ticket = get_support_ticket(ticket_id)
    if not ticket:
        raise ValueError(f"Ticket '{ticket_id}' not found.")
    if ticket.get("is_flagged"):
        raise PermissionError(f"Flagged security tickets cannot run {kind}.")

    job, created = submit_background_agent_job(
        kind,
        ticket_id,
        worker_fn,
        operator_name=operator.username,
    )
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={
            "status": job["status"],
            "job_id": job["job_id"],
            "deduplicated": not created,
            "job": job,
        },
    )


@app.post("/support/tickets/{ticket_id}/verify", status_code=status.HTTP_200_OK)
def verify_support_ticket_endpoint(
    ticket_id: str,
    async_job: bool = False,
    operator: OperatorSession = Depends(require_role("reviewer", "admin")),
):
    """Trigger Playwright/API verification on a ticket (Reviewer/Admin + CSRF only)."""
    try:
        from backend.support.service import run_ticket_verification

        def _execute():
            out = run_ticket_verification(ticket_id, operator_name=operator.username)
            return {
                "status": "PASS" if (out.get("verification_report") or {}).get("passed") else "FAIL",
                **out,
            }

        if async_job:
            return _enqueue_ticket_agent_job("verification", ticket_id, _execute, operator)
        return _execute()
    except KillSwitchActiveError as kse:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(kse))
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))
    except PermissionError as pe:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(pe))
    except Exception as e:
        logger.error(f"Error verifying ticket {ticket_id}: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))

@app.post("/support/tickets/{ticket_id}/approve", status_code=status.HTTP_200_OK)
def approve_support_ticket_endpoint(
    ticket_id: str,
    payload: ApproveTicketRequest = None,
    operator: OperatorSession = Depends(require_role("reviewer", "admin")),
):
    """
    Human-in-the-Loop Approval Gate (Reviewer or Admin + CSRF ONLY).
    Viewer role, channels, webhooks, and anonymous callers get 401/403.
    Only `staging` deployment environment is permitted; production deploys are rejected with 403.
    """
    try:
        from backend.support.service import approve_support_ticket
        deploy_env = payload.environment if payload else "staging"
        deploy_dry_run = payload.dry_run if payload else None
        updated_ticket = approve_support_ticket(
            ticket_id,
            operator_name=operator.username,
            operator_role=operator.role,
            deploy_environment=deploy_env,
            deploy_dry_run=deploy_dry_run,
        )
        return {
            "status": "SUCCESS",
            "message": f"Remediation for ticket {ticket_id} approved by {operator.username} ({operator.role}).",
            "ticket": updated_ticket
        }
    except KillSwitchActiveError as kse:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(kse))
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))
    except PermissionError as pe:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(pe))
    except Exception as e:
        logger.error(f"Error approving ticket {ticket_id}: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))

@app.post("/support/tickets/{ticket_id}/reject", status_code=status.HTTP_200_OK)
def reject_support_ticket_endpoint(
    ticket_id: str,
    payload: RejectTicketRequest,
    operator: OperatorSession = Depends(require_role("reviewer", "admin")),
):
    """
    Rejects the proposed remediation with a required reason (Reviewer or Admin + CSRF ONLY).
    """
    if not (payload.reason or "").strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Rejection reason is required.")
    try:
        from backend.support.service import reject_support_ticket
        updated_ticket = reject_support_ticket(
            ticket_id,
            reason=payload.reason.strip(),
            operator_name=operator.username,
            operator_role=operator.role,
        )
        return {
            "status": "REJECTED",
            "message": f"Remediation for ticket {ticket_id} rejected by {operator.username} ({operator.role}).",
            "ticket": updated_ticket
        }
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))
    except Exception as e:
        logger.error(f"Error rejecting ticket {ticket_id}: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@app.post("/support/tickets/{ticket_id}/coding-agent", status_code=status.HTTP_200_OK)
def run_coding_agent_endpoint(
    ticket_id: str,
    payload: CodingAgentRunRequest = None,
    async_job: bool = False,
    operator: OperatorSession = Depends(require_role("reviewer", "admin")),
):
    """Triggers Phase 3 Coding Agent + Phase 4 Verification (Reviewer or Admin + CSRF ONLY)."""
    try:
        from backend.support.service import trigger_coding_agent_for_ticket
        allow_prot = payload.allow_protected_paths if payload else False
        adapter_name = payload.adapter_name if payload else None

        def _execute():
            out = trigger_coding_agent_for_ticket(
                ticket_id,
                allow_protected_paths=allow_prot,
                adapter_name=adapter_name,
                operator_name=operator.username,
                operator_role=operator.role,
            )
            run_data = out.get("coding_agent_run") or {}
            return {
                "status": run_data.get("status", "SUCCESS"),
                "coding_agent_run": run_data,
                "verification_report": out.get("verification_report"),
                "ticket": out.get("ticket"),
            }

        if async_job:
            return _enqueue_ticket_agent_job("coding_agent", ticket_id, _execute, operator)
        return _execute()
    except KillSwitchActiveError as kse:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(kse))
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))
    except PermissionError as pe:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(pe))
    except Exception as e:
        logger.error(f"Error running coding agent for {ticket_id}: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@app.post("/support/tickets/{ticket_id}/sync-pr", status_code=status.HTTP_200_OK)
def sync_ticket_pr_endpoint(
    ticket_id: str,
    operator: OperatorSession = Depends(require_role("reviewer", "admin")),
):
    """Poll GitHub API on demand to detect merged/closed PR state for one ticket."""
    from backend.support.service import get_support_ticket

    res = poll_open_prs_once(ticket_id=ticket_id)
    ticket = get_support_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Ticket '{ticket_id}' not found.")
    return {"status": "SUCCESS", "operator": operator.username, "role": operator.role, **res, "ticket": ticket}


@app.post("/support/github/poll", status_code=status.HTTP_200_OK)
def poll_open_prs_endpoint(operator: OperatorSession = Depends(require_role("reviewer", "admin"))):
    """Poll GitHub API for all tickets with open PRs (Reviewer or Admin + CSRF)."""
    return {"status": "SUCCESS", "operator": operator.username, "role": operator.role, **poll_open_prs_once()}


@app.post("/api/teams/messages", status_code=status.HTTP_200_OK)
@app.post("/webhooks/teams", status_code=status.HTTP_200_OK)
async def teams_webhook_endpoint(request: Request):
    """
    Inbound Microsoft Teams Activity / Outgoing Webhook endpoint (M365 Agents SDK pattern).
    Disabled (`503`) unless Teams credentials exist in `.env`.
    Enforces Bearer JWT or Outgoing Webhook HMAC verification, replay protection, and allowlists.
    """
    from backend.support.channels.teams import TeamsAdapter, TeamsAuthError
    from backend.support.service import (
        ChannelPermissionError,
        RateLimitExceededError,
        ingest_channel_message,
    )

    adapter = TeamsAdapter()
    if not adapter.is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Microsoft Teams integration is disabled until credentials exist in .env (see docs/TEAMS_SETUP.md).",
        )

    raw_body = await request.body()
    try:
        payload = json.loads(raw_body.decode("utf-8") or "{}")
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON Teams payload.")

    try:
        auth_info = adapter.verify_incoming_request(dict(request.headers), raw_body, payload=payload)
    except TeamsAuthError as tae:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(tae))

    delivery_id = str(payload.get("id") or request.headers.get("x-ms-request-id") or "").strip()
    ts_val = payload.get("timestamp")
    try:
        check_and_record_webhook_delivery(
            source="teams",
            delivery_id=delivery_id,
            timestamp_value=ts_val,
        )
    except (WebhookReplayError, StaleWebhookError) as rpe:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(rpe))

    try:
        from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
        import threading

        from backend.support.service import _dispatch_channel_reply

        norm = adapter.parse_incoming(payload)
        if not norm.text:
            return {
                "type": "message",
                "text": "FixDesk received an empty message. Please describe the issue after @FixDesk.",
                "status": "ignored",
                "reason": "empty_activity_text",
            }

        def _format_teams_reply(tkt: Dict[str, Any]) -> str:
            area = (tkt.get("suspected_area") or "Queued for investigation in FixDesk UI.")[:280]
            return redact_secrets(
                f"FixDesk Ticket {tkt.get('id')} [{tkt.get('status')}] "
                f"(project: {tkt.get('target_project') or 'fixdesk'}, "
                f"agent: {tkt.get('routed_agent') or 'triage'}): {area}"
            )

        is_hmac_mode = (auth_info or {}).get("mode") == "hmac"
        sync_only = (
            os.environ.get("TEAMS_SYNC_INGEST", "").strip().lower() in ("1", "true", "yes")
            or (os.environ.get("TESTING") == "1" and "TEAMS_OUTGOING_WAIT_SECONDS" not in os.environ)
        )

        if not is_hmac_mode or sync_only:
            ticket = ingest_channel_message(
                norm,
                enforce_allowlist=True,
                adapter=adapter,
                notify_on_channel=not is_hmac_mode,
            )
            return {
                "type": "message",
                "text": _format_teams_reply(ticket),
                "status": "SUCCESS",
                "ticket_id": ticket.get("id"),
                "ticket_status": ticket.get("status"),
                "ticket": ticket,
            }

        # Outgoing Webhooks enforce a ~5s HTTP timeout: wait briefly for a fast answer,
        # then return HTTP 200 ACK and push the finished result via TEAMS_CHANNEL_WEBHOOK_URL.
        if not adapter.is_sender_allowed(norm):
            raise ChannelPermissionError("Sender or channel is not allowlisted for Teams.")

        try:
            wait_secs = min(4.2, max(0.05, float(os.environ.get("TEAMS_OUTGOING_WAIT_SECONDS", "3.5"))))
        except ValueError:
            wait_secs = 3.5

        timed_out = threading.Event()
        executor = ThreadPoolExecutor(max_workers=1)

        def _bg_ingest() -> Dict[str, Any]:
            try:
                tkt = ingest_channel_message(
                    norm,
                    enforce_allowlist=True,
                    adapter=adapter,
                    notify_on_channel=False,
                )
                if timed_out.is_set() and tkt:
                    _dispatch_channel_reply(tkt, _format_teams_reply(tkt), adapter=adapter)
                return tkt
            except Exception as bg_exc:
                if timed_out.is_set():
                    enqueue_dead_letter(
                        channel="teams",
                        payload=payload,
                        error_message=redact_secrets(str(bg_exc)),
                        external_message_id=delivery_id or None,
                    )
                raise

        fut = executor.submit(_bg_ingest)
        try:
            ticket = fut.result(timeout=wait_secs)
            executor.shutdown(wait=False)
            return {
                "type": "message",
                "text": _format_teams_reply(ticket),
                "status": "SUCCESS",
                "ticket_id": ticket.get("id"),
                "ticket_status": ticket.get("status"),
                "ticket": ticket,
            }
        except FuturesTimeoutError:
            timed_out.set()
            executor.shutdown(wait=False)
            return {
                "type": "message",
                "text": (
                    "FixDesk received your message and is investigating in the background. "
                    "Updates will appear in FixDesk Support Desk"
                    + (
                        " and post back to this channel shortly."
                        if adapter.channel_webhook_url or adapter._env("TEAMS_CHANNEL_WEBHOOK_MAP_JSON")
                        else "."
                    )
                ),
                "status": "PROCESSING",
            }
    except ChannelPermissionError as cpe:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(cpe))
    except RateLimitExceededError as rle:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(rle))
    except Exception as exc:
        err_msg = redact_secrets(str(exc))
        enqueue_dead_letter(
            channel="teams",
            payload=payload,
            error_message=err_msg,
            external_message_id=delivery_id or None,
        )
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=err_msg)


@app.post("/webhooks/github", status_code=status.HTTP_200_OK)
async def github_webhook_endpoint(request: Request):
    """
    Optional signed GitHub webhook handler for PR merge/close events.
    Disabled cleanly unless GITHUB_WEBHOOK_SECRET is configured in .env.
    Never allows webhooks to approve tickets.
    """
    from backend.coding_agent.github_client import verify_github_webhook_signature

    secret = (os.environ.get("GITHUB_WEBHOOK_SECRET") or "").strip()
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GitHub webhook is disabled (GITHUB_WEBHOOK_SECRET not configured). Polling is used instead.",
        )
    raw_body = await request.body()
    sig_header = request.headers.get("x-hub-signature-256", "")
    if not verify_github_webhook_signature(secret, raw_body, sig_header):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid GitHub webhook signature.")
    try:
        payload = json.loads(raw_body.decode("utf-8") or "{}")
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON webhook payload.")

    delivery_id = (request.headers.get("x-github-delivery") or "").strip()
    if delivery_id:
        try:
            check_and_record_webhook_delivery(source="github", delivery_id=delivery_id)
        except WebhookReplayError as wre:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(wre))

    event_name = (request.headers.get("x-github-event") or "").strip().lower()
    if event_name and event_name != "pull_request":
        return {"handled": False, "event": event_name}
    return handle_github_webhook_payload(payload)

# -----------------------------------------------------------------------------
# Upload & Pipeline Orchestration Endpoints (Part 4 Item 6)
# -----------------------------------------------------------------------------
@app.post("/upload/csv", status_code=status.HTTP_200_OK)
async def upload_csv_endpoint(
    file: UploadFile = File(...),
    _operator: OperatorSession = Depends(require_role("admin")),
):
    """Accepts CSV file upload, validates extension, and saves via active FileStore (data/ or GCS raw/)."""
    if not file.filename.lower().endswith(".csv"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid file format. Only .csv files are supported."
        )

    try:
        from backend.cloud.factories import get_file_store

        content = await file.read()
        if len(content) == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded CSV file is empty."
            )
        file_store = get_file_store()
        saved_uri = file_store.save_bytes("raw", file.filename, content)

        global _SAMPLE_QUESTIONS_CACHE
        _SAMPLE_QUESTIONS_CACHE = None

        return {
            "status": "SUCCESS",
            "message": f"Successfully uploaded CSV '{file.filename}'.",
            "filename": file.filename,
            "location": saved_uri,
            "file_store_backend": file_store.backend_name,
            "bytes_received": len(content)
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error saving uploaded CSV: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))

@app.post("/upload/documents", status_code=status.HTTP_200_OK)
async def upload_documents_endpoint(
    files: List[UploadFile] = File(...),
    _operator: OperatorSession = Depends(require_role("admin")),
):
    """Accepts document files (.md, .txt, .pdf), saves via active FileStore (docs/ or GCS docs/), and auto-indexes."""
    from backend.cloud.factories import get_file_store

    allowed_exts = (".md", ".txt", ".pdf")
    saved = []
    saved_locations = []
    file_store = get_file_store()

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    docs_dir = os.path.join(project_root, "docs")
    os.makedirs(docs_dir, exist_ok=True)

    for file in files:
        ext = os.path.splitext(file.filename)[1].lower()
        if ext not in allowed_exts:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported format for '{file.filename}'. Supported formats: .md, .txt, .pdf"
            )
        content = await file.read()
        saved_uri = file_store.save_bytes("docs", file.filename, content)
        saved.append(file.filename)
        saved_locations.append(saved_uri)

    global _SAMPLE_QUESTIONS_CACHE
    _SAMPLE_QUESTIONS_CACHE = None

    # Automatically index documents into active VectorStore immediately
    doc_chunks = 0
    try:
        from pipelines.ingest_docs import ingest_all_docs
        doc_chunks = ingest_all_docs(docs_dir=docs_dir)
        logger.info(f"Auto-ingested {len(saved)} uploaded files, producing {doc_chunks} vector chunks.")
    except Exception as e:
        logger.error(f"Error auto-ingesting uploaded documents: {e}")

    return {
        "status": "SUCCESS",
        "message": f"Successfully uploaded {len(saved)} document(s) and indexed {doc_chunks} vector chunks.",
        "saved_files": saved,
        "locations": saved_locations,
        "file_store_backend": file_store.backend_name,
        "indexed_chunks": doc_chunks
    }

@app.post("/pipeline/ingest-docs", status_code=status.HTTP_200_OK)
def ingest_docs_endpoint(_operator: OperatorSession = Depends(require_role("admin"))):
    """Ingests and indexes all documents in docs/ (and GCS docs/) into active VectorStore."""
    global _SAMPLE_QUESTIONS_CACHE
    _SAMPLE_QUESTIONS_CACHE = None

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    docs_dir = os.path.join(project_root, "docs")

    try:
        from pipelines.ingest_docs import ingest_all_docs
        chunks = ingest_all_docs(docs_dir=docs_dir)
        return {
            "status": "SUCCESS",
            "message": f"Successfully indexed {chunks} vector chunks from documents.",
            "indexed_chunks": chunks
        }
    except Exception as e:
        logger.error(f"Document ingestion error: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Document ingestion failed: {str(e)}"
        )

@app.get("/pipeline/status", status_code=status.HTTP_200_OK)
def get_pipeline_status_endpoint():
    """Returns the current state of uploaded files in local/GCS raw/ and docs/."""
    from backend.cloud.factories import get_file_store
    from pipelines.ingest_docs import is_user_policy_doc

    file_store = get_file_store()
    raw_entries = file_store.list_files("raw", extensions=(".csv",))
    csv_files = [os.path.basename(p) for p in raw_entries]

    doc_entries = file_store.list_files("docs", extensions=(".md", ".txt", ".pdf"))
    doc_files = sorted([os.path.basename(p) for p in doc_entries if is_user_policy_doc(p)])

    return {
        "file_store_backend": file_store.backend_name,
        "has_csv": len(csv_files) > 0,
        "csv_files": csv_files,
        "primary_csv": csv_files[0] if csv_files else None,
        "has_documents": len(doc_files) > 0,
        "document_files": doc_files,
        "documents_count": len(doc_files)
    }

@app.post("/pipeline/run", status_code=status.HTTP_200_OK)
def run_pipeline_endpoint(_operator: OperatorSession = Depends(require_role("admin"))):
    """Executes the universal PySpark cleaning pipeline and document ingestion."""
    global _SAMPLE_QUESTIONS_CACHE
    _SAMPLE_QUESTIONS_CACHE = None

    from backend.cloud.factories import get_file_store

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    file_store = get_file_store()
    csv_entries = file_store.list_files("raw", extensions=(".csv",))

    pyspark_res = None
    if csv_entries:
        try:
            from pipelines.clean_sales import run_sales_pipeline
            pyspark_res = run_sales_pipeline(input_csv=csv_entries[0])
        except Exception as e:
            logger.error(f"Error running PySpark pipeline: {e}")
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"PySpark cleaning failed: {str(e)}")

    doc_chunks = 0
    try:
        from pipelines.ingest_docs import ingest_all_docs
        doc_chunks = ingest_all_docs(docs_dir=os.path.join(project_root, "docs"))
    except Exception as e:
        logger.error(f"Error ingesting documents: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Document ingestion failed: {str(e)}")

    return {
        "status": "SUCCESS",
        "message": "Pipeline and document ingestion completed.",
        "csv_processed": os.path.basename(csv_entries[0]) if csv_entries else None,
        "cleaned_records": pyspark_res.get("records_profile", {}).get("cleaned_total_rows") if pyspark_res else 0,
        "indexed_chunks": doc_chunks
    }


# ------------------------------------------------------------------------------
# Project Init (Codebase RAG) Endpoints
# ------------------------------------------------------------------------------
class ProjectAskRequest(BaseModel):
    question: str = Field(..., min_length=1, description="Plain-English question about the indexed codebase")
    top_k: int = Field(default=6, ge=1, le=20)


class ProjectIndexRequest(BaseModel):
    incremental: bool = Field(default=True, description="Incremental re-index when true; full rebuild when false")


def get_code_store():
    """FastAPI dependency yielding the active Codebase RAG store (local unless cloud_index_allowed)."""
    from backend.cloud.factories import get_code_store as _resolve_code_store

    return _resolve_code_store()


@app.get("/projects", status_code=status.HTTP_200_OK)
def list_projects_endpoint(store=Depends(get_code_store)):
    """List configured projects and their latest codebase RAG indexing telemetry."""
    from project_init.config import load_projects_config
    from project_init.security import redact_secrets

    configs = load_projects_config()
    indexed_map: Dict[str, Any] = {}
    db_error: Optional[str] = None
    try:
        for row in store.list_projects():
            indexed_map[row["name"]] = row
    except Exception as exc:
        db_error = str(exc)

    projects_payload: List[Dict[str, Any]] = []
    for cfg in configs:
        db_row = indexed_map.get(cfg.name, {})
        projects_payload.append(
            {
                "name": cfg.name,
                "local_path": cfg.local_path,
                "clone_url": cfg.clone_url,
                "default_branch": cfg.default_branch,
                "cloud_index_allowed": cfg.cloud_index_allowed,
                "allowed_repo": cfg.is_allowed_repo,
                "github_repo": cfg.github_repo,
                "github_token_env": cfg.github_token_env,
                "github_token_configured": bool(cfg.get_scoped_github_token()),
                "allowed_deploy_env": cfg.allowed_deploy_env,
                "deploy_workflow": cfg.deploy_workflow,
                "allowed_channels": cfg.allowed_channels,
                "allowed_senders": cfg.allowed_senders,
                "status": db_row.get("status", "database_unavailable" if db_error else "not_indexed"),
                "last_commit_hash": db_row.get("last_commit_hash"),
                "last_indexed_at": str(db_row["last_indexed_at"]) if db_row.get("last_indexed_at") else None,
                "file_count": int(db_row.get("file_count") or 0),
                "chunk_count": int(db_row.get("chunk_count") or 0),
                "skipped_count": int(db_row.get("skipped_count") or 0),
                "last_error": redact_secrets(str(db_row.get("last_error"))) if db_row.get("last_error") else None,
            }
        )

    return {
        "status": "SUCCESS",
        "database_ready": db_error is None,
        "database_error": redact_secrets(db_error) if db_error else None,
        "projects": projects_payload,
    }


@app.get("/projects/{name}/index-status", status_code=status.HTTP_200_OK)
def get_project_index_status_endpoint(name: str, store=Depends(get_code_store)):
    """Return index metrics, commit hash, languages, and file tree summary for a project."""
    from project_init.config import get_project_config
    from project_init.security import redact_secrets

    try:
        cfg = get_project_config(name)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Project '{name}' not found.")

    try:
        info = store.get_project_status(name)
        file_tree = store.list_file_tree(name, limit=150)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Code RAG store unavailable: {redact_secrets(str(exc))}",
        )

    if not info:
        return {
            "status": "not_indexed",
            "project": {
                "name": cfg.name,
                "local_path": cfg.local_path,
                "default_branch": cfg.default_branch,
                "last_commit_hash": None,
                "last_indexed_at": None,
                "file_count": 0,
                "chunk_count": 0,
                "skipped_count": 0,
                "status": "not_indexed",
                "languages": [],
            },
            "file_tree": [],
        }

    info["last_indexed_at"] = str(info["last_indexed_at"]) if info.get("last_indexed_at") else None
    return {
        "status": info.get("status", "indexed"),
        "project": info,
        "file_tree": file_tree,
    }


@app.get("/projects/{name}/skipped", status_code=status.HTTP_200_OK)
def get_project_skipped_files_endpoint(name: str, store=Depends(get_code_store)):
    """Return skipped filenames and reasons for `name` (never secret values)."""
    from project_init.config import get_project_config
    from project_init.security import redact_secrets

    try:
        get_project_config(name)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Project '{name}' not found.")

    try:
        items = store.get_skipped_files(name)
        sanitized = [
            {
                "file_path": row["file_path"],
                "reason": redact_secrets(str(row["reason"])),
                "rule": str(row.get("rule", "policy")),
                "scanned_at": str(row["scanned_at"]) if row.get("scanned_at") else None,
            }
            for row in items
        ]
        return {"status": "SUCCESS", "project": name, "skipped_files": sanitized}
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Could not read skipped files report: {redact_secrets(str(exc))}",
        )


class ProjectConfigUpdateRequest(BaseModel):
    default_branch: Optional[str] = None
    allowed_deploy_env: Optional[str] = None
    deploy_workflow: Optional[str] = None
    github_token_env: Optional[str] = None
    allowed_channels: Optional[List[str]] = None
    allowed_senders: Optional[List[str]] = None
    allowed_repo: Optional[bool] = None


@app.get("/projects/{name}/config", status_code=status.HTTP_200_OK)
def get_project_config_endpoint(name: str):
    """Read-only sanitized repository configuration (env var name ONLY, never token value)."""
    from project_init.config import get_project_config

    try:
        cfg = get_project_config(name)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Project '{name}' not found.")
    return {
        "status": "SUCCESS",
        "config": {
            "name": cfg.name,
            "local_path": cfg.local_path,
            "clone_url": cfg.clone_url,
            "default_branch": cfg.default_branch,
            "allowed_repo": cfg.is_allowed_repo,
            "github_repo": cfg.github_repo,
            "github_token_env": cfg.github_token_env,
            "github_token_configured": bool(cfg.get_scoped_github_token()),
            "allowed_deploy_env": cfg.allowed_deploy_env,
            "deploy_workflow": cfg.deploy_workflow,
            "allowed_channels": cfg.allowed_channels,
            "allowed_senders": cfg.allowed_senders,
            "test_commands": cfg.test_commands,
            "protected_paths": cfg.protected_paths,
        },
    }


@app.put("/projects/{name}/config", status_code=status.HTTP_200_OK)
def update_project_config_endpoint(
    name: str,
    payload: ProjectConfigUpdateRequest,
    operator: OperatorSession = Depends(require_role("admin")),
):
    """Update non-secret multi-repo permissions & staging deploy config (Admin + CSRF only)."""
    from project_init.config import update_project_config_entry

    updates = payload.model_dump(exclude_none=True)
    try:
        cfg = update_project_config_entry(name, updates)
        return {
            "status": "SUCCESS",
            "operator": operator.username,
            "role": operator.role,
            "config": {
                "name": cfg.name,
                "default_branch": cfg.default_branch,
                "allowed_repo": cfg.is_allowed_repo,
                "github_repo": cfg.github_repo,
                "github_token_env": cfg.github_token_env,
                "allowed_deploy_env": cfg.allowed_deploy_env,
                "deploy_workflow": cfg.deploy_workflow,
                "allowed_channels": cfg.allowed_channels,
                "allowed_senders": cfg.allowed_senders,
            },
        }
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Project '{name}' not found.")
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))


@app.post("/projects/{name}/index", status_code=status.HTTP_200_OK)
def trigger_project_index_endpoint(
    name: str,
    payload: Optional[ProjectIndexRequest] = None,
    store=Depends(get_code_store),
    _operator: OperatorSession = Depends(require_role("admin")),
):
    """Trigger full or incremental indexing of project `name`."""
    from project_init.config import get_project_config
    from project_init.indexer import index_project
    from project_init.security import redact_secrets

    try:
        cfg = get_project_config(name)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Project '{name}' not found.")

    if not cfg.cloud_index_allowed and getattr(store, "backend_name", "local") == "gcp":
        from project_init.store import PostgresCodeStore
        store = PostgresCodeStore()

    incremental = payload.incremental if payload is not None else True
    try:
        stats = index_project(name, incremental=incremental, store=store)
        return {
            "status": "SUCCESS",
            "project": stats.project,
            "commit_hash": stats.commit_hash,
            "incremental": stats.incremental,
            "scanned_files": stats.scanned_files,
            "indexed_files": stats.indexed_files,
            "unchanged_files": stats.unchanged_files,
            "removed_files": stats.removed_files,
            "indexed_chunks": stats.indexed_chunks,
            "dropped_chunks": stats.dropped_chunks,
            "skipped_count": len(stats.skipped_files),
        }
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Project indexing failed: {redact_secrets(str(exc))}",
        )


@app.post("/projects/{name}/ask", status_code=status.HTTP_200_OK)
def ask_project_codebase_endpoint(
    name: str,
    payload: ProjectAskRequest,
    store=Depends(get_code_store),
):
    """Answer a question strictly from indexed chunks of `name` with file:line citations."""
    from project_init.config import get_project_config
    from project_init.retriever import ask_codebase
    from project_init.security import redact_secrets

    try:
        cfg = get_project_config(name)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Project '{name}' not found.")

    if not cfg.cloud_index_allowed and getattr(store, "backend_name", "local") == "gcp":
        from project_init.store import PostgresCodeStore
        store = PostgresCodeStore()

    try:
        result = ask_codebase(
            project=name,
            question=payload.question,
            top_k=payload.top_k,
            store=store,
        )
        return {"status": "SUCCESS", **result}
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Codebase query failed: {redact_secrets(str(exc))}",
        )

if __name__ == "__main__":
    import uvicorn
    host = os.environ.get("BACKEND_HOST", "0.0.0.0")
    port = int(os.environ.get("BACKEND_PORT", 8000))
    logger.info(f"Starting FastAPI backend server on {host}:{port}...")
    uvicorn.run("backend.main:app", host=host, port=port, reload=False)
