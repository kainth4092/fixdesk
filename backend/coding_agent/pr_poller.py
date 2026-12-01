"""
GitHub PR Merge / Close Polling Worker & Optional Signed Webhook Handler
------------------------------------------------------------------------
Laptop setups rarely have public inbound URLs, so `PrPollerWorker` polls GitHub
every `PR_POLL_INTERVAL_SECONDS` (default 60s) ONLY while at least one ticket
has an open PR. Also supports an optional signed `pull_request` webhook when
`GITHUB_WEBHOOK_SECRET` is explicitly configured in `.env`.
"""

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from backend.coding_agent.github_client import GitHubPrClient
from backend.coding_agent.policy import dual_redact_secrets
from mcp_server.support_tools import get_db_connection
from project_init.config import get_project_config

logger = logging.getLogger("fixdesk_pr_poller")

OPEN_PR_TICKET_STATUSES = ("investigating", "verification_failed", "fix_ready", "approved")


def _extract_verification_line(ticket: Dict[str, Any]) -> str:
    rep = ticket.get("verification_report") or {}
    if isinstance(rep, str):
        try:
            rep = json.loads(rep)
        except Exception:
            rep = {}
    summary = str(rep.get("one_line_summary") or "").strip()
    if summary:
        return summary
    return "Verification recorded in FixDesk."


def _apply_pr_transition(
    *,
    ticket: Dict[str, Any],
    pr_state: Dict[str, Any],
    adapter: Any = None,
) -> Optional[Dict[str, Any]]:
    """Transition ticket to `merged` or `closed`, log audit_log, and notify thread."""
    from backend.support.service import _dispatch_channel_reply, get_support_ticket

    ticket_id = str(ticket.get("id") or "")
    cur_status = str(ticket.get("status") or "")
    merged = bool(pr_state.get("merged"))
    state_str = str(pr_state.get("state") or "open").lower()

    if merged and cur_status != "merged":
        new_status = "merged"
        action_name = "PR_MERGED_BY_HUMAN"
        actor = str(pr_state.get("merged_by") or "github_human")
    elif (not merged) and state_str == "closed" and cur_status not in ("closed", "merged"):
        new_status = "closed"
        action_name = "PR_CLOSED_WITHOUT_MERGE"
        actor = "github_webhook_or_poll"
    else:
        return None

    run_data = ticket.get("coding_agent_run") or {}
    if isinstance(run_data, str):
        try:
            run_data = json.loads(run_data)
        except Exception:
            run_data = {}
    pr_num = pr_state.get("pr_number") or run_data.get("pr_number")
    pr_url = pr_state.get("html_url") or run_data.get("pr_url") or ""
    run_data["pr_state"] = "merged" if merged else "closed"
    if merged:
        run_data["merged_by"] = actor
        run_data["merged_at"] = pr_state.get("merged_at") or datetime.now(timezone.utc).isoformat()

    ver_line = _extract_verification_line(ticket)
    reply_msg = (
        f"Ticket #{ticket_id}: PR #{pr_num} merged in GitHub ({pr_url}). Verification: {ver_line}"
        if merged
        else f"Ticket #{ticket_id}: PR #{pr_num} was closed in GitHub without merging. Verification: {ver_line}"
    )

    conn = get_db_connection(readonly=False)
    try:
        conn.autocommit = True
        cur = conn.cursor()
        if merged:
            cur.execute(
                """
                UPDATE support_tickets
                SET status = %s,
                    merged_by = %s,
                    merged_at = NOW(),
                    coding_agent_run = %s,
                    reply_message = %s,
                    updated_at = NOW()
                WHERE id = %s;
                """,
                (new_status, actor, json.dumps(run_data, default=str), reply_msg, ticket_id),
            )
        else:
            cur.execute(
                """
                UPDATE support_tickets
                SET status = %s,
                    coding_agent_run = %s,
                    reply_message = %s,
                    updated_at = NOW()
                WHERE id = %s;
                """,
                (new_status, json.dumps(run_data, default=str), reply_msg, ticket_id),
            )

        cur.execute(
            """
            INSERT INTO audit_log (ticket_id, action, performed_by, details)
            VALUES (%s, %s, %s, %s);
            """,
            (
                ticket_id,
                action_name,
                actor,
                json.dumps(
                    {
                        "pr_number": pr_num,
                        "pr_url": pr_url,
                        "merged": merged,
                        "verification": ver_line,
                    },
                    default=str,
                ),
            ),
        )
        cur.close()
    finally:
        conn.close()

    updated = get_support_ticket(ticket_id) or ticket
    _dispatch_channel_reply(updated, reply_msg, adapter=adapter)
    return updated


def list_open_pr_tickets() -> List[Dict[str, Any]]:
    """Return tickets that have an open Coding Agent PR not yet marked merged/closed."""
    from backend.support.service import ensure_support_channel_columns

    ensure_support_channel_columns()
    conn = get_db_connection(readonly=True)
    try:
        from psycopg2.extras import RealDictCursor

        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT *
            FROM support_tickets
            WHERE status = ANY(%s)
              AND coding_agent_run IS NOT NULL
              AND (coding_agent_run->>'pr_number') IS NOT NULL
            ORDER BY updated_at DESC;
            """,
            (list(OPEN_PR_TICKET_STATUSES),),
        )
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()
        return rows
    except Exception as exc:
        logger.debug(f"Open PR query skipped: {dual_redact_secrets(str(exc))}")
        return []
    finally:
        conn.close()


def poll_open_prs_once(
    *,
    github_client: Optional[GitHubPrClient] = None,
    adapter: Any = None,
    ticket_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Poll GitHub PR status for open FixDesk PR tickets (zero API calls if none open)."""
    candidates = list_open_pr_tickets()
    if ticket_id:
        candidates = [t for t in candidates if t.get("id") == ticket_id]
    if not candidates:
        return {"checked": 0, "updated": []}

    updated_ids: List[str] = []
    errors: List[str] = []
    for ticket in candidates:
        run_data = ticket.get("coding_agent_run") or {}
        if isinstance(run_data, str):
            try:
                run_data = json.loads(run_data)
            except Exception:
                run_data = {}
        pr_num = run_data.get("pr_number")
        if not pr_num:
            continue

        project_name = str(ticket.get("target_project") or "fixdesk").strip()
        try:
            cfg = get_project_config(project_name)
            gh = github_client or GitHubPrClient(
                practice_repo=cfg.github_repo,
                token_env=cfg.github_token_env,
            )
            if not gh.is_live_configured() and github_client is None:
                continue
            pr_state = gh.get_pull_request(int(pr_num))
            changed = _apply_pr_transition(ticket=ticket, pr_state=pr_state, adapter=adapter)
            if changed:
                updated_ids.append(str(ticket["id"]))
        except Exception as exc:
            errors.append(f"{ticket.get('id')}: {dual_redact_secrets(str(exc))}")

    return {"checked": len(candidates), "updated": updated_ids, "errors": errors}


def handle_github_webhook_payload(
    payload: Dict[str, Any],
    *,
    adapter: Any = None,
) -> Dict[str, Any]:
    """Handle verified GitHub `pull_request` webhook events (`merged` / `closed`)."""
    pr_obj = payload.get("pull_request")
    if not isinstance(pr_obj, dict):
        return {"handled": False, "reason": "Not a pull_request event."}

    pr_num = pr_obj.get("number")
    head_branch = ((pr_obj.get("head") or {}).get("ref") or "").strip()
    merged = bool(pr_obj.get("merged"))
    state_str = str(pr_obj.get("state") or "open").lower()
    merged_by = ((pr_obj.get("merged_by") or {}).get("login") if isinstance(pr_obj.get("merged_by"), dict) else None)

    candidates = list_open_pr_tickets()
    matched = None
    for t in candidates:
        run_data = t.get("coding_agent_run") or {}
        if isinstance(run_data, str):
            try:
                run_data = json.loads(run_data)
            except Exception:
                run_data = {}
        if pr_num and str(run_data.get("pr_number")) == str(pr_num):
            matched = t
            break
        if head_branch and str(run_data.get("branch_name") or "") == head_branch:
            matched = t
            break

    if not matched:
        return {"handled": False, "reason": f"No open FixDesk ticket matched PR #{pr_num}."}

    updated = _apply_pr_transition(
        ticket=matched,
        pr_state={
            "pr_number": pr_num,
            "state": state_str,
            "merged": merged,
            "merged_by": merged_by,
            "merged_at": pr_obj.get("merged_at"),
            "html_url": pr_obj.get("html_url"),
        },
        adapter=adapter,
    )
    return {
        "handled": True,
        "ticket_id": matched.get("id"),
        "new_status": updated.get("status") if updated else matched.get("status"),
    }


class PrPollerWorker:
    """Background 60-second GitHub PR merge/close poller for laptop environments."""

    def __init__(self, interval_seconds: Optional[int] = None) -> None:
        raw = interval_seconds or int(os.environ.get("PR_POLL_INTERVAL_SECONDS", "60") or 60)
        self.interval_seconds = max(10, raw)
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            logger.info(f"[PRPoller] Started ({self.interval_seconds}s interval when open PRs exist).")
            while not self._stop_event.wait(self.interval_seconds):
                try:
                    res = poll_open_prs_once()
                    if res.get("updated"):
                        logger.info(f"[PRPoller] Updated merged/closed ticket(s): {res['updated']}")
                except Exception as exc:
                    logger.warning(f"[PRPoller] Poll cycle warning: {dual_redact_secrets(str(exc))}")

        self._thread = threading.Thread(target=_loop, name="github-pr-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()


pr_poller_worker = PrPollerWorker()
