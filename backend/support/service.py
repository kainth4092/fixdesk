"""
Support Desk Service Layer:
Orchestrates normalized inbound channel messages, allowlist/dedupe/rate-limit/injection safety,
LangGraph triage execution, human approvals, outbound thread notifications, and audit logging.
"""

import os
import json
import uuid
import logging
from typing import Dict, Any, List, Optional
from datetime import datetime
import psycopg2
from psycopg2.extras import RealDictCursor

from backend.agent.support_graph import support_graph
from backend.support.adapters import (
    ChannelAdapter,
    NormalizedChannelMessage,
    WebhookAdapter,
    get_channel_adapter,
)
from backend.support.security import (
    detect_untrusted_injection,
    redact_secrets,
    sanitize_channel_reply,
)
from mcp_server.support_tools import get_db_connection

logger = logging.getLogger("support_service")
logger.setLevel(logging.INFO)

LIVE_EXTERNAL_CHANNELS = {"telegram", "email", "slack", "teams"}
_SCHEMA_MIGRATED = False


class ChannelPermissionError(PermissionError):
    """Raised when an inbound sender/chat/channel is not on the allowlist."""


class RateLimitExceededError(ValueError):
    """Raised when a sender exceeds the hourly ticket creation limit."""


def ensure_support_channel_columns(force: bool = False) -> None:
    """
    Idempotently ensures channel, threading, dedupe, routing, and Code RAG columns/indexes
    exist on support_tickets for existing databases.
    """
    global _SCHEMA_MIGRATED
    if _SCHEMA_MIGRATED and not force:
        return

    conn = None
    try:
        conn = get_db_connection(readonly=False)
        conn.autocommit = True
        cur = conn.cursor()
        ddl_statements = [
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS sender_id VARCHAR(128);",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS external_message_id VARCHAR(255);",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS thread_id VARCHAR(255);",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS thread_url TEXT;",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS channel_metadata JSONB DEFAULT '{}'::jsonb;",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS is_flagged BOOLEAN NOT NULL DEFAULT FALSE;",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS flag_reason TEXT;",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS target_project VARCHAR(128) NOT NULL DEFAULT 'fixdesk';",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS raw_message TEXT;",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS classification_reason TEXT;",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS routed_agent VARCHAR(64);",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS suspected_area TEXT;",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS linked_code JSONB DEFAULT '[]'::jsonb;",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS attachments JSONB DEFAULT '[]'::jsonb;",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS thread_followups JSONB DEFAULT '[]'::jsonb;",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS coding_agent_run JSONB DEFAULT '{}'::jsonb;",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS verification_report JSONB DEFAULT '{}'::jsonb;",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS approved_by VARCHAR(128);",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ;",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS merged_by VARCHAR(128);",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS merged_at TIMESTAMPTZ;",
            "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS deploy_status JSONB DEFAULT '{}'::jsonb;",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_support_tickets_channel_ext_id ON support_tickets(channel, external_message_id) WHERE external_message_id IS NOT NULL;",
            "CREATE INDEX IF NOT EXISTS idx_support_tickets_channel_thread ON support_tickets(channel, thread_id) WHERE thread_id IS NOT NULL;",
            "CREATE INDEX IF NOT EXISTS idx_support_tickets_sender_rate ON support_tickets(channel, sender_id, created_at);",
        ]
        for stmt in ddl_statements:
            cur.execute(stmt)
        cur.close()
        _SCHEMA_MIGRATED = True
        try:
            from backend.hardening import ensure_hardening_tables
            ensure_hardening_tables(force=force)
        except Exception:
            pass
    except Exception as e:
        logger.warning(f"Could not verify support_tickets channel columns: {redact_secrets(str(e))}")
    finally:
        if conn:
            conn.close()


def _max_tickets_per_hour() -> int:
    try:
        val = int(os.environ.get("SUPPORT_RATE_LIMIT_PER_HOUR", "10").strip() or "10")
        return max(1, val)
    except ValueError:
        return 10


def _dispatch_channel_reply(
    ticket: Dict[str, Any],
    text: str,
    adapter: Optional[ChannelAdapter] = None,
) -> bool:
    """
    Sends a sanitized status reply on the ticket's original channel and thread.
    Only external configured channels dispatch network replies unless an explicit adapter is provided.
    """
    channel = (ticket.get("channel") or "webhook").lower()
    if adapter is None:
        if channel not in LIVE_EXTERNAL_CHANNELS:
            return False
        adapter = get_channel_adapter(channel)
        if not adapter.is_configured():
            return False

    meta = ticket.get("channel_metadata") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:
            meta = {}

    thread_id = ticket.get("thread_id")
    safe_text = sanitize_channel_reply(text)
    if not safe_text:
        return False

    try:
        ok = bool(adapter.send_reply(thread_id=thread_id, text=safe_text, metadata=meta))
        reply_msg_id = str(meta.get("last_reply_message_id") or "").strip()
        if ok and reply_msg_id and ticket.get("id"):
            _record_bot_reply_id(ticket["id"], meta, reply_msg_id)
        return ok
    except Exception as e:
        logger.error(f"Error sending reply on {channel}: {redact_secrets(str(e))}")
        return False


def _record_bot_reply_id(ticket_id: str, meta: Dict[str, Any], reply_msg_id: str) -> None:
    """Persist outbound bot message IDs inside channel_metadata so user replies to bot messages group cleanly."""
    conn = None
    try:
        existing_ids = list(meta.get("bot_reply_ids") or [])
        if reply_msg_id in existing_ids:
            return
        existing_ids.append(reply_msg_id)
        updated_meta = {**meta, "bot_reply_ids": existing_ids[-20:]}
        conn = get_db_connection(readonly=False)
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            "UPDATE support_tickets SET channel_metadata = %s WHERE id = %s;",
            (json.dumps(updated_meta, default=str), ticket_id),
        )
        cur.close()
    except Exception:
        pass
    finally:
        if conn:
            conn.close()


def _format_cited_files(linked_code: Any) -> str:
    if isinstance(linked_code, str):
        try:
            linked_code = json.loads(linked_code)
        except Exception:
            linked_code = []
    paths: List[str] = []
    for item in (linked_code or []):
        if isinstance(item, dict):
            val = str(item.get("citation") or item.get("file_path") or "").strip()
            if val:
                paths.append(redact_secrets(val))
    return ", ".join(paths[:4]) if paths else "None found in indexed codebase"


def _format_post_triage_reply(ticket: Dict[str, Any]) -> str:
    """Builds a concise, secret-free, SQL-free summary reply after triage/routing."""
    ticket_id = ticket.get("id")
    status_val = ticket.get("status")
    classification = ticket.get("classification") or "other"
    confidence_pct = int(round(float(ticket.get("confidence") or 0.0) * 100))
    routed_agent = ticket.get("routed_agent") or "triage_queue"
    files_str = _format_cited_files(ticket.get("linked_code"))

    if ticket.get("is_flagged"):
        return (
            f"Ticket #{ticket_id} created and flagged for manual security review. "
            "No automated actions were executed."
        )

    if status_val == "needs_triage":
        return (
            f"Ticket #{ticket_id} created. Classification: {classification} ({confidence_pct}% confidence). "
            f"Routed to: {routed_agent}. Relevant files: {files_str}. "
            "Next state: needs_triage — waiting for human operator review in Support Desk."
        )

    if status_val == "queued":
        return (
            f"Ticket #{ticket_id} created. Classification: {classification} ({confidence_pct}% confidence). "
            f"Routed to: {routed_agent}. Relevant files: {files_str}. "
            "Next state: queued — deployment request recorded (automated deploy disabled)."
        )

    if status_val == "fix_ready":
        inv = ticket.get("investigation") or {}
        if isinstance(inv, str):
            try:
                inv = json.loads(inv)
            except Exception:
                inv = {}
        finding = inv.get("root_cause") or f"Diagnosed {classification.replace('_', ' ')}."
        return (
            f"Ticket #{ticket_id} created. Classification: {classification} ({confidence_pct}% confidence) -> {routed_agent}. "
            f"Summary: {finding} "
            f"Next state: fix_ready — sandbox test passed, waiting for approval in the Support Desk UI."
        )

    if status_val == "investigating":
        coding_run = ticket.get("coding_agent_run") or {}
        if isinstance(coding_run, str):
            try:
                coding_run = json.loads(coding_run)
            except Exception:
                coding_run = {}
        pr_url = coding_run.get("pr_url")
        if pr_url:
            pr_status = coding_run.get("status", "pr_ready")
            return (
                f"Ticket #{ticket_id} created. Classification: {classification} ({confidence_pct}% confidence). "
                f"Routed to: {routed_agent}. Relevant files: {files_str}. "
                f"Coding Agent ({pr_status}): {pr_url} — waiting for human review."
            )
        if coding_run.get("budget_stopped") and coding_run.get("stop_reason"):
            return (
                f"Ticket #{ticket_id} created. Classification: {classification} ({confidence_pct}% confidence). "
                f"Coding Agent paused: {coding_run.get('stop_reason')}"
            )
        return (
            f"Ticket #{ticket_id} created. Classification: {classification} ({confidence_pct}% confidence). "
            f"Routed to: {routed_agent}. Relevant files: {files_str}. "
            "Next state: investigating — engineering context attached in Support Desk."
        )

    reply = (ticket.get("reply_message") or "").strip()
    if reply:
        return f"Ticket #{ticket_id} ({classification}, {confidence_pct}% -> {routed_agent}). {reply}"

    return (
        f"Ticket #{ticket_id} logged ({classification}, {confidence_pct}% -> {routed_agent}). "
        f"Relevant files: {files_str}. Next state: {status_val}."
    )


def _to_normalized(
    payload: NormalizedChannelMessage | Dict[str, Any],
    channel_hint: Optional[str] = None,
) -> NormalizedChannelMessage:
    if isinstance(payload, NormalizedChannelMessage):
        return payload
    ch = (channel_hint or payload.get("channel") or "webhook").lower()
    adapter = get_channel_adapter(ch) if ch in LIVE_EXTERNAL_CHANNELS | {"teams", "simulated", "webhook"} else WebhookAdapter()
    return adapter.parse_incoming(payload)


# =============================================================================
# 1. Unified Channel Ingestion (Called by /support/messages & all channel workers)
# =============================================================================
def ingest_channel_message(
    incoming: NormalizedChannelMessage | Dict[str, Any],
    enforce_allowlist: bool = False,
    adapter: Optional[ChannelAdapter] = None,
    notify_on_channel: bool = True,
    config_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Central entry point for ALL support messages (UI, Webhook API, Email, Slack, Teams):
    1. Normalizes payload into NormalizedChannelMessage.
    2. Resolves target repository cleanly (channel mapping first, keywords second, ambiguity check).
    3. Checks channel & per-repo allowlists (when enforce_allowlist=True).
    4. Deduplicates by (channel, external_message_id).
    5. Enforces per-sender hourly rate limiting.
    6. Checks untrusted message text for prompt injection / destructive directives.
    7. Honors Kill Switch if active (queues safely without invoking agents).
    8. Inserts ticket and executes support_graph (up to approval gate or reply).
    9. Sends concise status notification back to the originating thread.
    """
    from backend.hardening import get_kill_switch_state
    from project_init.config import (
        check_project_channel_and_sender_permission,
        get_project_config,
        resolve_target_project_with_ambiguity,
    )

    ensure_support_channel_columns()
    msg = _to_normalized(incoming)
    if not msg.text or not msg.text.strip():
        raise ValueError("Incoming message text cannot be empty.")

    resolved_adapter = adapter or get_channel_adapter(msg.channel)
    is_external = (msg.channel in LIVE_EXTERNAL_CHANNELS) or (adapter is not None)

    if enforce_allowlist and not resolved_adapter.is_sender_allowed(msg):
        raise ChannelPermissionError(f"Sender '{msg.sender_id}' is not allowlisted for channel '{msg.channel}'.")

    # Multi-repo routing + ambiguity check
    explicit_proj = (
        incoming.get("target_project")
        if isinstance(incoming, dict)
        else (msg.metadata or {}).get("explicit_target_project")
    )
    meta_dict = msg.metadata or {}
    channel_ref = str(
        meta_dict.get("channel_id")
        or meta_dict.get("team_id")
        or meta_dict.get("chat_id")
        or msg.thread_id
        or ""
    )
    proj_resolution = resolve_target_project_with_ambiguity(
        channel=msg.channel,
        channel_ref=channel_ref,
        text=msg.text,
        explicit_project=explicit_proj or (msg.target_project if explicit_proj is not None else None),
        config_path=config_path,
    )
    target_project = proj_resolution.project_name
    msg.target_project = target_project

    # Per-repo allowed_channels and allowed_senders checks
    try:
        proj_cfg = get_project_config(target_project, config_path=config_path)
    except KeyError:
        proj_cfg = None

    if proj_cfg is not None and not proj_resolution.ambiguous:
        repo_perm_err = check_project_channel_and_sender_permission(
            proj_cfg,
            channel=msg.channel,
            sender_id=msg.sender_id,
            sender_email=msg.sender_email or "",
            channel_ref=channel_ref,
        )
        if repo_perm_err and (enforce_allowlist or msg.channel in LIVE_EXTERNAL_CHANNELS):
            raise ChannelPermissionError(repo_perm_err)
        if repo_perm_err and "*" not in [s.lower() for s in (proj_cfg.allowed_senders or ["*"])]:
            raise ChannelPermissionError(repo_perm_err)

    conn = None
    ticket_id = f"tick_{uuid.uuid4().hex[:12]}"
    try:
        conn = get_db_connection(readonly=False)
        conn.autocommit = True
        cur = conn.cursor(cursor_factory=RealDictCursor)

        # Deduplication check by (channel, external_message_id)
        if msg.external_message_id:
            cur.execute(
                "SELECT id FROM support_tickets WHERE channel = %s AND external_message_id = %s LIMIT 1;",
                (msg.channel, msg.external_message_id),
            )
            existing = cur.fetchone()
            if existing:
                cur.close()
                logger.info(f"Deduplicated {msg.channel} message '{msg.external_message_id}' -> ticket {existing['id']}")
                existing_ticket = get_support_ticket(existing["id"]) or {"id": existing["id"]}
                existing_ticket["_deduplicated"] = True
                return existing_ticket

        # Per-sender hourly rate limit check
        sender_key = (msg.sender_id or msg.sender_email or msg.sender_name or "unknown").lower()
        limit = _max_tickets_per_hour()
        cur.execute(
            """
            SELECT count(*) AS recent_count
            FROM support_tickets
            WHERE channel = %s
              AND LOWER(COALESCE(sender_id, client_email, client_name)) = %s
              AND created_at >= NOW() - INTERVAL '1 hour';
            """,
            (msg.channel, sender_key),
        )
        recent_count = int((cur.fetchone() or {}).get("recent_count", 0))
        if recent_count >= limit:
            cur.close()
            logger.warning(
                f"Rate limit exceeded for channel='{msg.channel}' sender='{sender_key}' ({recent_count}/{limit} per hour)"
            )
            raise RateLimitExceededError(
                f"Rate limit reached ({limit} tickets per hour). Please wait before sending more requests."
            )

        # Untrusted text inspection for prompt injection / destructive SQL / bypass attempts
        flag_reason = detect_untrusted_injection(msg.text)
        client_email = msg.sender_email or f"{sender_key}@{msg.channel}.local"
        raw_message_val = redact_secrets(msg.raw_text or msg.text)
        scrubbed_text = redact_secrets(msg.text)

        if flag_reason:
            safe_reply = (
                f"Ticket #{ticket_id} created and flagged for manual security review. "
                "No automated actions were executed."
            )
            cur.execute(
                """
                INSERT INTO support_tickets (
                    id, client_name, client_email, sender_id, channel, target_project,
                    message, raw_message, status, classification, confidence,
                    classification_reason, routed_agent, attachments, reply_message,
                    external_message_id, thread_id, thread_url, channel_metadata,
                    is_flagged, flag_reason
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'flagged', 'security_flagged', 1.000, %s, 'security_guard', %s, %s, %s, %s, %s, %s, TRUE, %s)
                RETURNING *;
                """,
                (
                    ticket_id,
                    msg.sender_name,
                    client_email,
                    sender_key,
                    msg.channel,
                    msg.target_project or "fixdesk",
                    scrubbed_text,
                    raw_message_val,
                    flag_reason,
                    json.dumps(msg.attachments or [], default=str),
                    safe_reply,
                    msg.external_message_id,
                    msg.thread_id,
                    msg.thread_url,
                    json.dumps(msg.metadata or {}, default=str),
                    flag_reason,
                ),
            )
            flagged_ticket = dict(cur.fetchone())
            cur.execute(
                """
                INSERT INTO audit_log (ticket_id, action, performed_by, details)
                VALUES (%s, 'SECURITY_FLAGGED', %s, %s);
                """,
                (
                    ticket_id,
                    f"{msg.channel}:{sender_key}",
                    json.dumps({"reason": flag_reason, "channel": msg.channel}),
                ),
            )
            cur.close()

            if notify_on_channel and is_external:
                _dispatch_channel_reply(flagged_ticket, safe_reply, adapter=resolved_adapter)
            return get_support_ticket(ticket_id) or flagged_ticket

        # Group clean follow-up messages arriving on an active matching channel thread
        reply_to_id = str((msg.metadata or {}).get("reply_to_message_id") or "").strip()
        chat_id = str((msg.metadata or {}).get("chat_id") or "").strip()
        parent_row = None
        if msg.thread_id:
            cur.execute(
                """
                SELECT id, thread_followups, thread_id, channel_metadata
                FROM support_tickets
                WHERE channel = %s AND thread_id = %s AND is_flagged = FALSE
                ORDER BY created_at ASC LIMIT 1;
                """,
                (msg.channel, msg.thread_id),
            )
            parent_row = cur.fetchone()
        if not parent_row and reply_to_id and chat_id:
            cur.execute(
                """
                SELECT id, thread_followups, thread_id, channel_metadata
                FROM support_tickets
                WHERE channel = %s
                  AND is_flagged = FALSE
                  AND channel_metadata->>'chat_id' = %s
                  AND (channel_metadata->'bot_reply_ids') ? %s
                ORDER BY created_at ASC LIMIT 1;
                """,
                (msg.channel, chat_id, reply_to_id),
            )
            parent_row = cur.fetchone()

        if parent_row:
            parent_id = parent_row["id"]
            existing_followups = parent_row.get("thread_followups") or []
            if isinstance(existing_followups, str):
                try:
                    existing_followups = json.loads(existing_followups)
                except Exception:
                    existing_followups = []
            existing_followups.append(
                {
                    "external_message_id": msg.external_message_id,
                    "sender_id": sender_key,
                    "sender_name": msg.sender_name,
                    "text": scrubbed_text,
                    "raw_text": raw_message_val,
                    "attachments": msg.attachments or [],
                    "timestamp": msg.timestamp,
                }
            )
            cur.execute(
                """
                UPDATE support_tickets
                SET thread_followups = %s,
                    updated_at = NOW()
                WHERE id = %s;
                """,
                (json.dumps(existing_followups, default=str), parent_id),
            )
            cur.execute(
                """
                INSERT INTO audit_log (ticket_id, action, performed_by, details)
                VALUES (%s, 'THREAD_FOLLOWUP', %s, %s);
                """,
                (
                    parent_id,
                    f"{msg.channel}:{sender_key}",
                    json.dumps({"message": scrubbed_text[:160], "external_message_id": msg.external_message_id}),
                ),
            )
            cur.close()
            parent_ticket = get_support_ticket(parent_id) or {"id": parent_id, "channel": msg.channel, "thread_id": msg.thread_id, "channel_metadata": msg.metadata}
            parent_ticket["_grouped_followup"] = True
            if notify_on_channel and is_external:
                followup_reply = f"Follow-up added to existing ticket #{parent_id} (status: {parent_ticket.get('status')})."
                _dispatch_channel_reply(parent_ticket, followup_reply, adapter=resolved_adapter)
            return parent_ticket

        # Insert clean ticket into PostgreSQL
        cur.execute(
            """
            INSERT INTO support_tickets (
                id, client_name, client_email, sender_id, channel, target_project,
                message, raw_message, attachments, status,
                external_message_id, thread_id, thread_url, channel_metadata
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'new', %s, %s, %s, %s)
            RETURNING *;
            """,
            (
                ticket_id,
                msg.sender_name,
                client_email,
                sender_key,
                msg.channel,
                msg.target_project or "fixdesk",
                scrubbed_text,
                raw_message_val,
                json.dumps(msg.attachments or [], default=str),
                msg.external_message_id,
                msg.thread_id,
                msg.thread_url,
                json.dumps(msg.metadata or {}, default=str),
            ),
        )
        created_ticket = dict(cur.fetchone())

        cur.execute(
            """
            INSERT INTO audit_log (ticket_id, action, performed_by, details)
            VALUES (%s, 'TICKET_CREATED', %s, %s);
            """,
            (
                ticket_id,
                f"client:{client_email}",
                json.dumps({"channel": msg.channel, "target_project": msg.target_project or "fixdesk", "message": scrubbed_text[:100]}),
            ),
        )

        # Ambiguous project mapping across multiple repositories -> prompt sender & hold in needs_triage
        if proj_resolution.ambiguous:
            prompt_reply = proj_resolution.prompt_message or (
                f"Ticket #{ticket_id} logged. Which project does this belong to? "
                f"Candidates: {', '.join(proj_resolution.candidates)}. Reply with [project_name]."
            )
            cur.execute(
                """
                UPDATE support_tickets
                SET status = 'needs_triage',
                    classification = 'other',
                    confidence = 0.400,
                    classification_reason = %s,
                    routed_agent = 'triage_queue',
                    suspected_area = %s,
                    reply_message = %s,
                    updated_at = NOW()
                WHERE id = %s;
                """,
                (prompt_reply, f"Ambiguous repository candidates: {', '.join(proj_resolution.candidates)}", prompt_reply, ticket_id),
            )
            cur.execute(
                """
                INSERT INTO audit_log (ticket_id, action, performed_by, details)
                VALUES (%s, 'AMBIGUOUS_PROJECT_TRIAGE', 'router', %s);
                """,
                (ticket_id, json.dumps({"candidates": proj_resolution.candidates, "matched_by": proj_resolution.matched_by})),
            )
            cur.close()
            amb_ticket = get_support_ticket(ticket_id) or created_ticket
            if notify_on_channel and is_external:
                _dispatch_channel_reply(amb_ticket, prompt_reply, adapter=resolved_adapter)
            return amb_ticket

        # Kill switch active -> hold ticket cleanly in queued without running AI or agents
        ks = get_kill_switch_state()
        if ks.get("enabled"):
            paused_msg = f"Ticket #{ticket_id} queued safely. All agent actions are paused by Kill Switch ({ks.get('reason') or 'admin pause'})."
            cur.execute(
                "UPDATE support_tickets SET status = 'queued', reply_message = %s, updated_at = NOW() WHERE id = %s;",
                (paused_msg, ticket_id),
            )
            cur.execute(
                "INSERT INTO audit_log (ticket_id, action, performed_by, details) VALUES (%s, 'KILL_SWITCH_PAUSED', 'system', %s);",
                (ticket_id, json.dumps(ks)),
            )
            cur.close()
            paused_ticket = get_support_ticket(ticket_id) or created_ticket
            if notify_on_channel and is_external:
                _dispatch_channel_reply(paused_ticket, paused_msg, adapter=resolved_adapter)
            return paused_ticket

        cur.close()

        # Notify originating channel immediately that ticket was created
        if notify_on_channel and is_external:
            _dispatch_channel_reply(
                created_ticket,
                f"Ticket #{ticket_id} created for {msg.target_project or 'fixdesk'}. Classifying and checking code context...",
                adapter=resolved_adapter,
            )

        # Execute LangGraph triage, specialist routing, Code RAG linking, and HITL gate
        initial_state = {
            "ticket_id": ticket_id,
            "client_name": msg.sender_name,
            "client_email": client_email,
            "channel": msg.channel,
            "target_project": msg.target_project or "fixdesk",
            "message": scrubbed_text,
            "retry_count": 0,
            "trace": [],
        }
        config = {"configurable": {"thread_id": ticket_id}}
        support_graph.invoke(initial_state, config=config)

        final_ticket = get_support_ticket(ticket_id)
        coding_verified_replied = False
        # Auto-run Phase 3 Coding Agent + Phase 4 Verification ONLY outside offline unit tests and ONLY for allowed repo
        if (
            final_ticket
            and not os.environ.get("PYTEST_CURRENT_TEST")
            and not final_ticket.get("is_flagged")
            and final_ticket.get("status") != "needs_triage"
            and final_ticket.get("classification") in ("frontend_bug", "backend_bug", "api_issue")
        ):
            try:
                from backend.hardening import await_background_job, submit_background_agent_job
                from project_init.config import get_project_config

                proj_cfg = get_project_config(final_ticket.get("target_project") or "fixdesk")
                if proj_cfg.is_allowed_repo:
                    def _run_auto_coding():
                        res = trigger_coding_agent_for_ticket(
                            ticket_id,
                            operator_name="auto_triage",
                            run_verification=True,
                            channel_adapter=resolved_adapter if (notify_on_channel and is_external) else None,
                        )
                        run_data = res.get("coding_agent_run") or {}
                        return {
                            "status": run_data.get("status", "SUCCESS"),
                            "coding_agent_run": run_data,
                            "verification_report": res.get("verification_report"),
                            "ticket": res.get("ticket"),
                        }

                    auto_job, _ = submit_background_agent_job(
                        "coding_agent",
                        ticket_id,
                        _run_auto_coding,
                        operator_name="auto_triage",
                    )
                    finished = await_background_job(auto_job["job_id"])
                    if finished and finished.get("status") == "failed":
                        raise RuntimeError(finished.get("error") or "Auto-triage coding agent failed.")
                    out = (finished or {}).get("result") or {}
                    final_ticket = out.get("ticket") or get_support_ticket(ticket_id) or final_ticket
                    coding_verified_replied = bool(out.get("verification_report"))
            except Exception as exc:
                logger.warning(f"Coding Agent auto-run skipped for {ticket_id}: {redact_secrets(str(exc))}")

        if final_ticket and notify_on_channel and is_external and not coding_verified_replied:
            status_msg = _format_post_triage_reply(final_ticket)
            _dispatch_channel_reply(final_ticket, status_msg, adapter=resolved_adapter)

        return final_ticket or created_ticket
    except (ChannelPermissionError, RateLimitExceededError, ValueError):
        raise
    except Exception as e:
        logger.error(f"Error ingesting support message: {redact_secrets(str(e))}", exc_info=True)
        raise
    finally:
        if conn:
            conn.close()


def submit_support_message(
    message: str,
    client_name: str = "Client User",
    client_email: str = "client@example.com",
    channel: str = "webhook",
    target_project: Optional[str] = None,
    thread_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Backwards-compatible wrapper used by /support/messages and tests.
    Routes through the unified ingest_channel_message pipeline.
    """
    from backend.support.adapters import normalize_message_text
    from project_init.config import resolve_target_project

    ch = (channel or "webhook").strip().lower()
    clean_text, original_raw, _ = normalize_message_text(message)
    resolved_proj = resolve_target_project(
        channel=ch,
        text=clean_text,
        explicit_project=target_project,
    )
    normalized = NormalizedChannelMessage(
        sender_name=client_name or "Client User",
        sender_id=(client_email or client_name or "client").lower(),
        sender_email=client_email or "client@example.com",
        channel=ch,
        text=clean_text,
        raw_text=original_raw,
        thread_id=thread_id,
        target_project=resolved_proj,
        timestamp=datetime.utcnow().isoformat(),
    )
    return ingest_channel_message(normalized, enforce_allowlist=False, notify_on_channel=False)


# =============================================================================
# 2. List Support Tickets
# =============================================================================
def list_support_tickets(project: Optional[str] = None) -> List[Dict[str, Any]]:
    """Returns support tickets ordered by creation time descending, optionally isolated by target_project."""
    ensure_support_channel_columns()
    conn = None
    try:
        conn = get_db_connection(readonly=True)
        cur = conn.cursor(cursor_factory=RealDictCursor)
        if project and project.strip():
            cur.execute("""
                SELECT id, client_name, client_email, sender_id, channel, target_project,
                       message, status, classification, confidence, classification_reason,
                       routed_agent, suspected_area, linked_code, attachments, thread_followups,
                       coding_agent_run, deploy_status, approval_token, thread_id, thread_url, is_flagged, flag_reason,
                       created_at, updated_at
                FROM support_tickets
                WHERE LOWER(target_project) = LOWER(%s)
                ORDER BY created_at DESC;
            """, (project.strip(),))
        else:
            cur.execute("""
                SELECT id, client_name, client_email, sender_id, channel, target_project,
                       message, status, classification, confidence, classification_reason,
                       routed_agent, suspected_area, linked_code, attachments, thread_followups,
                       coding_agent_run, deploy_status, approval_token, thread_id, thread_url, is_flagged, flag_reason,
                       created_at, updated_at
                FROM support_tickets
                ORDER BY created_at DESC;
            """)
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()
        return rows
    except Exception as e:
        logger.error(f"Error listing tickets: {e}")
        return []
    finally:
        if conn:
            conn.close()


# =============================================================================
# 3. Get Support Ticket Detail (with Audit Log)
# =============================================================================
def get_support_ticket(ticket_id: str) -> Optional[Dict[str, Any]]:
    """Fetches full ticket details, investigation, fix proposal, and audit history."""
    ensure_support_channel_columns()
    conn = None
    try:
        conn = get_db_connection(readonly=True)
        cur = conn.cursor(cursor_factory=RealDictCursor)

        cur.execute("SELECT * FROM support_tickets WHERE id = %s;", (ticket_id,))
        ticket = cur.fetchone()
        if not ticket:
            return None

        ticket_data = dict(ticket)

        cur.execute("""
            SELECT id, ticket_id, action, performed_by, timestamp, before_counts, after_counts, details
            FROM audit_log
            WHERE ticket_id = %s
            ORDER BY timestamp ASC;
        """, (ticket_id,))
        ticket_data["audit_trail"] = [dict(r) for r in cur.fetchall()]

        cur.close()
        return ticket_data
    except Exception as e:
        logger.error(f"Error fetching ticket {ticket_id}: {e}")
        return None
    finally:
        if conn:
            conn.close()


def _parse_json_field(val: Any, default: Any) -> Any:
    if isinstance(val, str):
        try:
            return json.loads(val)
        except Exception:
            return default
    return val if val is not None else default


def _apply_verification_result(
    ticket_id: str,
    report: Dict[str, Any],
    *,
    operator_name: str = "verification_runner",
    adapter: Optional[ChannelAdapter] = None,
) -> Dict[str, Any]:
    """Persist Phase 4 verification report, update ticket state (`fix_ready` or `verification_failed`), log audit, and reply."""
    ticket = get_support_ticket(ticket_id)
    if not ticket:
        raise ValueError(f"Ticket '{ticket_id}' not found.")

    passed = bool(report.get("passed"))
    coding_run = dict(_parse_json_field(ticket.get("coding_agent_run"), {}))
    if coding_run.get("status") == "tests_failing" or coding_run.get("final_test_passed") is False:
        passed = False
        report = {**report, "passed": False}

    coding_run["verification"] = {
        "passed": passed,
        "kind": report.get("kind"),
        "one_line_summary": report.get("one_line_summary"),
        "verified_at": report.get("verified_at"),
        "screenshots": report.get("screenshots") or [],
    }
    new_status = "fix_ready" if passed else "verification_failed"
    approval_token = ticket.get("approval_token") or (f"tok_{uuid.uuid4().hex[:12]}" if passed else None)
    if not passed:
        approval_token = None

    pr_url = coding_run.get("pr_url") or ""
    pr_num = coding_run.get("pr_number")
    ver_line = str(report.get("one_line_summary") or ("Verification PASS" if passed else "Verification FAIL"))
    if passed:
        reply_msg = (
            f"Ticket #{ticket_id}: PR #{pr_num or ''} ready for review ({pr_url}). "
            f"Verification: {ver_line}. Approve or reject in the FixDesk UI."
        ).strip()
    else:
        reply_msg = (
            f"Ticket #{ticket_id}: Verification FAILED — fix not marked ready"
            f"{f' ({pr_url})' if pr_url else ''}. Verification: {ver_line}."
        )

    conn = get_db_connection(readonly=False)
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE support_tickets
            SET status = %s,
                approval_token = %s,
                verification_report = %s,
                coding_agent_run = %s,
                reply_message = %s,
                updated_at = NOW()
            WHERE id = %s;
            """,
            (
                new_status,
                approval_token,
                json.dumps(report, default=str),
                json.dumps(coding_run, default=str),
                reply_msg,
                ticket_id,
            ),
        )
        cur.execute(
            """
            INSERT INTO audit_log (ticket_id, action, performed_by, details)
            VALUES (%s, %s, %s, %s);
            """,
            (
                ticket_id,
                "VERIFICATION_PASSED" if passed else "VERIFICATION_FAILED",
                operator_name,
                json.dumps({"passed": passed, "summary": ver_line, "pr_number": pr_num}, default=str),
            ),
        )
        cur.close()
    finally:
        conn.close()

    updated = get_support_ticket(ticket_id) or ticket
    _dispatch_channel_reply(updated, reply_msg, adapter=adapter)
    return updated


def run_ticket_verification(
    ticket_id: str,
    *,
    operator_name: str = "human_operator",
    config_path: Optional[str] = None,
    before_dir: Any = None,
    after_dir: Any = None,
    before_url: Optional[str] = None,
    after_url: Optional[str] = None,
    mock_runner: Any = None,
    github_client: Any = None,
    adapter: Optional[ChannelAdapter] = None,
) -> Dict[str, Any]:
    """Run Playwright (frontend) or API (backend) verification on a ticket and update state/replies."""
    from backend.hardening import assert_agents_not_paused

    assert_agents_not_paused()
    ticket = get_support_ticket(ticket_id)
    if not ticket:
        raise ValueError(f"Ticket '{ticket_id}' not found.")
    if ticket.get("is_flagged"):
        raise PermissionError("Flagged security tickets cannot run verification.")

    from backend.verification import verify_ticket_fix

    report = verify_ticket_fix(
        ticket,
        config_path=config_path,
        before_dir=before_dir,
        after_dir=after_dir,
        before_url=before_url,
        after_url=after_url,
        mock_runner=mock_runner,
        github_client=github_client,
    )
    updated = _apply_verification_result(
        ticket_id,
        report,
        operator_name=operator_name,
        adapter=adapter,
    )
    return {"verification_report": report, "ticket": updated}


def trigger_coding_agent_for_ticket(
    ticket_id: str,
    allow_protected_paths: bool = False,
    adapter_name: Optional[str] = None,
    operator_name: str = "human_operator",
    operator_role: str = "admin",
    llm_runner: Any = None,
    github_client: Any = None,
    run_verification: bool = True,
    mock_verifier: Any = None,
    before_dir: Any = None,
    after_dir: Any = None,
    before_url: Optional[str] = None,
    after_url: Optional[str] = None,
    channel_adapter: Optional[ChannelAdapter] = None,
    config_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Run Phase 3 Coding Agent and Phase 4 Verification on an existing Support Desk ticket."""
    from backend.hardening import assert_agents_not_paused

    assert_agents_not_paused()
    ensure_support_channel_columns()
    ticket = get_support_ticket(ticket_id)
    if not ticket:
        raise ValueError(f"Ticket '{ticket_id}' not found.")
    if ticket.get("is_flagged"):
        raise PermissionError("Flagged security tickets cannot run Coding Agent.")

    conn = get_db_connection(readonly=False)
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO audit_log (ticket_id, action, performed_by, details) VALUES (%s, 'CODING_AGENT_STARTED', %s, %s);",
            (
                ticket_id,
                operator_name,
                json.dumps({"allow_protected_paths": bool(allow_protected_paths), "operator_role": operator_role}),
            ),
        )
        cur.close()
    finally:
        conn.close()

    from backend.coding_agent import get_coding_agent_adapter

    adapter = get_coding_agent_adapter(adapter_name)
    res = adapter.run_ticket(
        ticket,
        allow_protected_paths=allow_protected_paths,
        config_path=config_path,
        llm_runner=llm_runner,
        github_client=github_client,
    ).to_dict()

    verification_report = None
    if run_verification and res.get("status") in ("pr_ready", "tests_failing"):
        refreshed_pre = get_support_ticket(ticket_id) or ticket
        from backend.verification import verify_ticket_fix

        verification_report = verify_ticket_fix(
            refreshed_pre,
            coding_run=res,
            config_path=config_path,
            before_dir=before_dir,
            after_dir=after_dir,
            before_url=before_url,
            after_url=after_url,
            mock_runner=mock_verifier,
            github_client=github_client,
        )
        _apply_verification_result(
            ticket_id,
            verification_report,
            operator_name=operator_name,
            adapter=channel_adapter,
        )

    refreshed = get_support_ticket(ticket_id) or ticket
    return {
        "coding_agent_run": refreshed.get("coding_agent_run") or res,
        "verification_report": verification_report or refreshed.get("verification_report"),
        "ticket": refreshed,
    }


# =============================================================================
# 4. Approve Support Ticket (Web UI Operator + CSRF Only)
# =============================================================================
def approve_support_ticket(
    ticket_id: str,
    operator_name: str = "human_operator",
    operator_role: str = "admin",
    adapter: Optional[ChannelAdapter] = None,
    github_client: Any = None,
    deploy_environment: str = "staging",
    deploy_dry_run: Optional[bool] = None,
    deploy_client_factory: Any = None,
    config_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Approves a verified `fix_ready` ticket (logged-in reviewer/admin Web UI operator only):
    - For Staging Deploy requests (`deploy_request` / `staging_deploy`): enforces strictly `staging`
      (rejects production), triggers CI workflow_dispatch (or safe dry-run), updates `deploy_status`,
      records audit_log, and posts status + manual rollback instructions in the channel thread.
    - For Coding Agent PR tickets: records approval in audit_log, comments acceptance on PR,
      keeps PR unmerged for human merge in GitHub (unless AUTO_MERGE_ON_APPROVAL is enabled AND all checks pass),
      and notifies the originating channel thread.
    - For Phase 2 data_issue tickets: resumes LangGraph apply_fix + notify nodes cleanly.
    """
    from backend.deploy.staging import ProductionDeployForbiddenError, trigger_staging_deploy
    from backend.hardening import assert_agents_not_paused

    assert_agents_not_paused()
    ensure_support_channel_columns()

    if (deploy_environment or "staging").strip().lower() != "staging":
        raise ProductionDeployForbiddenError(
            f"Refused: FixDesk has no production deployment path (received environment='{deploy_environment}')."
        )

    ticket = get_support_ticket(ticket_id)
    if not ticket:
        raise ValueError(f"Ticket '{ticket_id}' not found.")

    if ticket.get("is_flagged"):
        raise PermissionError("Flagged security tickets cannot be auto-applied.")

    if ticket.get("status") != "fix_ready":
        raise ValueError(f"Cannot approve ticket in status '{ticket.get('status')}'. Must be 'fix_ready'.")

    approval_token = ticket.get("approval_token")
    if not approval_token:
        raise ValueError("Ticket is missing an approval token. Cannot verify safety gate.")

    coding_run = _parse_json_field(ticket.get("coding_agent_run"), {})
    proposed_fix = _parse_json_field(ticket.get("proposed_fix"), {})
    ver_rep = _parse_json_field(ticket.get("verification_report"), {})
    ver_line = str(ver_rep.get("one_line_summary") or "Tests & verification passed.")

    conn = None
    try:
        conn = get_db_connection(readonly=False)
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO audit_log (ticket_id, action, performed_by, details)
            VALUES (%s, 'APPROVAL_GRANTED', %s, %s);
        """, (
            ticket_id,
            operator_name,
            json.dumps({
                "approval_token": approval_token,
                "approved_by": operator_name,
                "operator_role": operator_role,
                "pr_number": coding_run.get("pr_number"),
                "timestamp": datetime.now().isoformat(),
            }),
        ))
        cur.close()
    finally:
        if conn:
            conn.close()

    # Phase 5 Staging-Only CI Workflow Dispatch Gate
    if ticket.get("classification") == "deploy_request" or (
        isinstance(proposed_fix, dict) and proposed_fix.get("fix_type") == "staging_deploy"
    ):
        deploy_res = trigger_staging_deploy(
            ticket_id=ticket_id,
            project_name=str(ticket.get("target_project") or "fixdesk"),
            approved_by=operator_name,
            approved_role=operator_role,
            approval_token=approval_token,
            environment=deploy_environment,
            config_path=config_path,
            dry_run_override=deploy_dry_run,
            client_factory=deploy_client_factory,
        )
        reply_msg = (
            f"Ticket #{ticket_id}: Staging deploy ({deploy_res.get('mode')}) triggered by "
            f"{operator_name} ({operator_role}) for workflow {deploy_res.get('workflow')}@{deploy_res.get('ref')} "
            f"[status: {deploy_res.get('status')}]. {deploy_res.get('rollback_instructions')}"
        )
        conn = get_db_connection(readonly=False)
        try:
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE support_tickets
                SET status = 'approved',
                    approved_by = %s,
                    approved_at = NOW(),
                    deploy_status = %s,
                    reply_message = %s,
                    updated_at = NOW()
                WHERE id = %s;
                """,
                (operator_name, json.dumps(deploy_res, default=str), reply_msg, ticket_id),
            )
            cur.execute(
                """
                INSERT INTO audit_log (ticket_id, action, performed_by, details)
                VALUES (%s, 'STAGING_DEPLOY_DISPATCHED', %s, %s);
                """,
                (ticket_id, operator_name, json.dumps(deploy_res, default=str)),
            )
            cur.close()
        finally:
            conn.close()

        updated = get_support_ticket(ticket_id) or ticket
        _dispatch_channel_reply(updated, reply_msg, adapter=adapter)
        return updated

    # Phase 4 Code PR Approval Gate
    if isinstance(coding_run, dict) and coding_run.get("pr_number"):
        pr_num = int(coding_run["pr_number"])
        pr_url = str(coding_run.get("pr_url") or "")
        from backend.coding_agent.github_client import GitHubPrClient
        from project_init.config import get_project_config

        cfg = get_project_config(str(ticket.get("target_project") or "fixdesk"), config_path=config_path)
        gh = github_client or GitHubPrClient(practice_repo=cfg.github_repo, token_env=cfg.github_token_env)
        gh.post_pr_comment(
            pr_num,
            f"Approved in FixDesk UI by `{operator_name}` ({operator_role}). {ver_line} Ready for human merge.",
        )

        auto_merge_enabled = bool(
            cfg.auto_merge_on_approval
            or os.environ.get("AUTO_MERGE_ON_APPROVAL", "false").strip().lower() == "true"
        )
        merged_now = False
        if auto_merge_enabled and gh.are_all_checks_passing(pr_num):
            gh.merge_pull_request(pr_num, commit_title=f"fix({ticket_id}): approved PR #{pr_num}")
            merged_now = True

        next_status = "merged" if merged_now else "approved"
        reply_msg = (
            f"Ticket #{ticket_id}: PR #{pr_num} approved by {operator_name} and auto-merged ({pr_url}). Verification: {ver_line}"
            if merged_now
            else f"Ticket #{ticket_id}: PR #{pr_num} approved by {operator_name} ({pr_url}). Verification: {ver_line}. Ready for human merge in GitHub."
        )
        coding_run["approved_by"] = operator_name
        coding_run["pr_state"] = "merged" if merged_now else "approved"

        conn = get_db_connection(readonly=False)
        try:
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE support_tickets
                SET status = %s,
                    approved_by = %s,
                    approved_at = NOW(),
                    merged_by = CASE WHEN %s THEN %s ELSE merged_by END,
                    merged_at = CASE WHEN %s THEN NOW() ELSE merged_at END,
                    coding_agent_run = %s,
                    reply_message = %s,
                    updated_at = NOW()
                WHERE id = %s;
                """,
                (next_status, operator_name, merged_now, operator_name, merged_now, json.dumps(coding_run, default=str), reply_msg, ticket_id),
            )
            if merged_now:
                cur.execute(
                    "INSERT INTO audit_log (ticket_id, action, performed_by, details) VALUES (%s, 'PR_AUTO_MERGED', %s, %s);",
                    (ticket_id, operator_name, json.dumps({"pr_number": pr_num})),
                )
            cur.close()
        finally:
            conn.close()

        updated = get_support_ticket(ticket_id) or ticket
        _dispatch_channel_reply(updated, reply_msg, adapter=adapter)
        return updated

    # Legacy Phase 2 Data Fix Approval Path (unchanged HITL resume)
    config = {"configurable": {"thread_id": ticket_id}}
    state_values = support_graph.get_state(config).values

    if state_values:
        support_graph.update_state(config, {"approval_status": "approved", "approval_token": approval_token})
        support_graph.invoke(None, config=config)
    else:
        from backend.agent.support_nodes import apply_fix_node, notify_node
        proposed_fix = _parse_json_field(ticket.get("proposed_fix"), {})
        resume_state = {
            "ticket_id": ticket_id,
            "client_name": ticket.get("client_name", "Client User"),
            "client_email": ticket.get("client_email", "client@example.com"),
            "channel": ticket.get("channel", "webhook"),
            "message": ticket.get("message", ""),
            "classification": ticket.get("classification", "data_issue"),
            "confidence": float(ticket.get("confidence") or 1.0),
            "proposed_fix": proposed_fix,
            "approval_token": approval_token,
            "approval_status": "approved",
            "retry_count": 0,
            "trace": [],
        }
        res_state = apply_fix_node(resume_state)
        notify_node(res_state)

    conn = get_db_connection(readonly=False)
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            "UPDATE support_tickets SET approved_by = %s, approved_at = NOW() WHERE id = %s;",
            (operator_name, ticket_id),
        )
        cur.close()
    finally:
        conn.close()

    updated = get_support_ticket(ticket_id)
    if updated:
        _dispatch_channel_reply(
            updated,
            f"Ticket #{ticket_id}: Fix approved by {operator_name} and applied successfully.",
            adapter=adapter,
        )
    return updated


# =============================================================================
# 5. Reject Support Ticket (Rejection Reason Required)
# =============================================================================
def reject_support_ticket(
    ticket_id: str,
    reason: str = "",
    operator_name: str = "human_operator",
    operator_role: str = "admin",
    adapter: Optional[ChannelAdapter] = None,
) -> Dict[str, Any]:
    """
    Rejects the proposed remediation with a required human reason, logs to audit_log,
    and replies on the originating channel thread.
    """
    ensure_support_channel_columns()
    ticket = get_support_ticket(ticket_id)
    if not ticket:
        raise ValueError(f"Ticket '{ticket_id}' not found.")

    rejection_note = (reason or "").strip()
    if not rejection_note:
        raise ValueError("Rejection reason is required.")

    ver_rep = _parse_json_field(ticket.get("verification_report"), {})
    ver_line = str(ver_rep.get("one_line_summary") or "")
    ver_suffix = f" Verification: {ver_line}." if ver_line else ""
    reply = (
        f"Ticket #{ticket_id}: Rejected by {operator_name} ({rejection_note}).{ver_suffix} "
        "No changes were merged or applied."
    )

    conn = None
    try:
        conn = get_db_connection(readonly=False)
        conn.autocommit = True
        cur = conn.cursor()

        cur.execute("""
            UPDATE support_tickets
            SET status = 'rejected',
                reply_message = %s,
                updated_at = NOW()
            WHERE id = %s;
        """, (reply, ticket_id))

        cur.execute("""
            INSERT INTO audit_log (ticket_id, action, performed_by, details)
            VALUES (%s, 'TICKET_REJECTED', %s, %s);
        """, (
            ticket_id,
            operator_name,
            json.dumps({
                "reason": rejection_note,
                "rejected_by": operator_name,
                "operator_role": operator_role,
                "timestamp": datetime.now().isoformat(),
            }),
        ))
        cur.close()
    finally:
        if conn:
            conn.close()

    updated = get_support_ticket(ticket_id)
    if updated:
        _dispatch_channel_reply(updated, reply, adapter=adapter)
    return updated


def retry_dead_letter_entry(
    dlq_id: str,
    *,
    operator_name: str = "admin",
    operator_role: str = "admin",
) -> Dict[str, Any]:
    """Retry a failed Dead-Letter Queue item cleanly (Admin only)."""
    from backend.hardening import list_dead_letters, update_dead_letter

    entries = [row for row in list_dead_letters(limit=200) if row.get("id") == dlq_id]
    if not entries:
        raise ValueError(f"Dead-letter entry '{dlq_id}' not found.")
    entry = entries[0]
    payload = dict(entry.get("payload") or {})
    channel = str(entry.get("channel") or "webhook")
    payload.setdefault("channel", channel)
    if entry.get("target_project"):
        payload.setdefault("target_project", entry["target_project"])

    try:
        ticket = ingest_channel_message(payload, enforce_allowlist=False, notify_on_channel=False)
        updated_dlq = update_dead_letter(dlq_id, status_val="resolved", increment_attempts=True)
        conn = get_db_connection(readonly=False)
        try:
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO audit_log (ticket_id, action, performed_by, details) VALUES (%s, 'DLQ_RETRY_RESOLVED', %s, %s);",
                (ticket.get("id") or "SYSTEM", operator_name, json.dumps({"dlq_id": dlq_id, "operator_role": operator_role})),
            )
            cur.close()
        finally:
            conn.close()
        return {"dlq": updated_dlq, "ticket": ticket}
    except Exception as exc:
        updated_dlq = update_dead_letter(
            dlq_id,
            status_val="pending",
            error_message=redact_secrets(str(exc)),
            increment_attempts=True,
        )
        raise RuntimeError(f"DLQ retry failed: {redact_secrets(str(exc))}") from exc
