"""
Operational Hardening Utilities for FixDesk:
1. Structured JSON log formatting with automatic secret redaction
2. Retry with exponential backoff & Gemini 429 / transient rate-limit detection
3. PostgreSQL-backed Kill Switch pausing agent/deploy mutations safely
4. Dead-Letter Queue (DLQ) persistence for failed inbound channel messages
5. Webhook replay protection (delivery ID deduplication + timestamp freshness check)
"""

import json
import logging
import os
import random
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar

from backend.support.security import redact_secrets

logger = logging.getLogger("fixdesk_hardening")

T = TypeVar("T")

_LOCK = threading.Lock()
_TABLES_READY = False
_KILL_SWITCH_FALLBACK: Dict[str, Any] = {
    "enabled": False,
    "reason": "",
    "updated_by": None,
    "updated_at": None,
}
_REPLAY_CACHE: Dict[Tuple[str, str], float] = {}
_MAX_REPLAY_CACHE_ENTRIES = 2000


class KillSwitchActiveError(RuntimeError):
    """Raised when automated or mutating agent/deploy actions are paused via Kill Switch."""


class GeminiRateLimitError(RuntimeError):
    """Raised cleanly when Gemini / Vertex AI rate limits persist after retries."""


class WebhookReplayError(ValueError):
    """Raised when an already-processed webhook delivery ID is replayed."""


class StaleWebhookError(ValueError):
    """Raised when an inbound webhook timestamp is outside the accepted freshness window."""


def _redact_obj(val: Any) -> Any:
    if isinstance(val, str):
        return redact_secrets(val)
    if isinstance(val, dict):
        return {str(k): _redact_obj(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_redact_obj(item) for item in val]
    return val


class JsonRedactingFormatter(logging.Formatter):
    """Formats Python log records as single-line JSON with secret redaction."""

    _STANDARD_FIELDS = {
        "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
        "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
        "created", "msecs", "relativeCreated", "thread", "threadName", "processName",
        "process", "message", "asctime", "taskName",
    }

    def format(self, record: logging.LogRecord) -> str:
        msg = redact_secrets(record.getMessage())
        payload: Dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": msg,
        }
        for key, value in record.__dict__.items():
            if key not in self._STANDARD_FIELDS and not key.startswith("_"):
                payload[key] = _redact_obj(value)
        if record.exc_info:
            payload["exception"] = redact_secrets(self.formatException(record.exc_info))
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_structured_logging(force_json: Optional[bool] = None) -> None:
    """Configure root logger to emit structured redacted JSON when LOG_FORMAT=json."""
    use_json = force_json if force_json is not None else (
        os.environ.get("LOG_FORMAT", "json").strip().lower() == "json"
    )
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler()
        root.addHandler(handler)
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
    formatter: logging.Formatter = (
        JsonRedactingFormatter()
        if use_json
        else logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    for handler in root.handlers:
        handler.setFormatter(formatter)


def is_rate_limit_error(exc: BaseException) -> bool:
    """Detect HTTP 429 / Quota / High-Demand / ResourceExhausted errors across Gemini, Groq & GitHub SDKs."""
    if isinstance(exc, GeminiRateLimitError):
        return True
    text = f"{type(exc).__name__} {exc}".lower()
    if any(
        tok in text
        for tok in (
            "429",
            "resourceexhausted",
            "resource_exhausted",
            "rate limit",
            "ratelimit",
            "too many requests",
            "quota",
            "high demand",
            "overloaded",
        )
    ):
        return True
    status_code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    return status_code in (429, 503)


def is_transient_error(exc: BaseException) -> bool:
    """Detect retryable transient network/rate-limit/server errors."""
    if is_rate_limit_error(exc):
        return True
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    status_code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status_code, int) and status_code >= 500:
        return True
    text = str(exc).lower()
    return any(tok in text for tok in ("timed out", "temporarily unavailable", "connection reset", "502", "503", "504"))


def retry_with_backoff(
    fn: Callable[[], T],
    *,
    max_attempts: int = 3,
    base_delay: float = 0.4,
    max_delay: float = 4.0,
    retry_if: Callable[[BaseException], bool] = is_transient_error,
    sleep_fn: Callable[[float], None] = time.sleep,
    jitter: bool = False,
) -> T:
    """
    Execute `fn()` with bounded exponential backoff retries for transient or rate-limit errors.
    """
    attempts = max(1, int(max_attempts))
    last_exc: Optional[BaseException] = None
    for idx in range(attempts):
        try:
            return fn()
        except BaseException as exc:
            last_exc = exc
            if idx >= attempts - 1 or not retry_if(exc):
                raise
            delay = min(max_delay, base_delay * (2 ** idx))
            if jitter:
                delay = delay * (0.75 + 0.5 * random.random())
            sleep_fn(max(0.0, delay))
    assert last_exc is not None
    raise last_exc


def ensure_hardening_tables(force: bool = False) -> None:
    """Idempotently ensure system_settings, dead_letter_queue, and webhook_deliveries exist."""
    global _TABLES_READY
    if _TABLES_READY and not force:
        return
    from mcp_server.support_tools import get_db_connection

    conn = None
    try:
        conn = get_db_connection(readonly=False)
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS system_settings (
                setting_key VARCHAR(64) PRIMARY KEY,
                setting_value JSONB NOT NULL DEFAULT '{}'::jsonb,
                updated_by VARCHAR(128),
                updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS dead_letter_queue (
                id VARCHAR(64) PRIMARY KEY,
                channel VARCHAR(64) NOT NULL,
                sender_id VARCHAR(128),
                target_project VARCHAR(128) NOT NULL DEFAULT 'fixdesk',
                external_message_id VARCHAR(255),
                payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                error_message TEXT NOT NULL,
                attempts INT NOT NULL DEFAULT 1,
                status VARCHAR(32) NOT NULL DEFAULT 'pending',
                created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS webhook_deliveries (
                source VARCHAR(32) NOT NULL,
                delivery_id VARCHAR(255) NOT NULL,
                received_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (source, delivery_id)
            );
            """
        )
        cur.close()
        _TABLES_READY = True
    except Exception as exc:
        logger.warning(f"Could not ensure hardening tables: {redact_secrets(str(exc))}")
    finally:
        if conn:
            conn.close()


# -----------------------------------------------------------------------------
# Kill Switch
# -----------------------------------------------------------------------------
def get_kill_switch_state() -> Dict[str, Any]:
    """Return current Kill Switch state `{enabled, reason, updated_by, updated_at}`."""
    ensure_hardening_tables()
    from mcp_server.support_tools import get_db_connection

    conn = None
    try:
        conn = get_db_connection(readonly=False)
        cur = conn.cursor()
        cur.execute(
            "SELECT setting_value, updated_by, updated_at FROM system_settings WHERE setting_key = 'kill_switch';"
        )
        row = cur.fetchone()
        cur.close()
        if row:
            val = row[0] if isinstance(row[0], dict) else json.loads(row[0] or "{}")
            state = {
                "enabled": bool(val.get("enabled", False)),
                "reason": str(val.get("reason") or ""),
                "updated_by": row[1] or val.get("updated_by"),
                "updated_at": str(row[2]) if row[2] else val.get("updated_at"),
            }
            with _LOCK:
                _KILL_SWITCH_FALLBACK.update(state)
            return state
    except Exception:
        pass
    finally:
        if conn:
            conn.close()

    with _LOCK:
        return dict(_KILL_SWITCH_FALLBACK)


def set_kill_switch_state(
    enabled: bool,
    *,
    reason: str = "",
    updated_by: str = "admin",
) -> Dict[str, Any]:
    """Enable or disable the global Kill Switch and record the change cleanly."""
    ensure_hardening_tables()
    now_iso = datetime.now(timezone.utc).isoformat()
    clean_reason = redact_secrets((reason or "").strip())[:300]
    payload = {
        "enabled": bool(enabled),
        "reason": clean_reason or ("Paused by administrator via Kill Switch." if enabled else ""),
        "updated_by": updated_by,
        "updated_at": now_iso,
    }
    with _LOCK:
        _KILL_SWITCH_FALLBACK.update(payload)

    from mcp_server.support_tools import get_db_connection

    conn = None
    try:
        conn = get_db_connection(readonly=False)
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO system_settings (setting_key, setting_value, updated_by, updated_at)
            VALUES ('kill_switch', %s, %s, NOW())
            ON CONFLICT (setting_key) DO UPDATE SET
                setting_value = EXCLUDED.setting_value,
                updated_by = EXCLUDED.updated_by,
                updated_at = NOW();
            """,
            (json.dumps(payload), updated_by),
        )
        cur.execute(
            """
            INSERT INTO audit_log (ticket_id, action, performed_by, details)
            VALUES ('SYSTEM', %s, %s, %s);
            """,
            (
                "KILL_SWITCH_ENABLED" if enabled else "KILL_SWITCH_DISABLED",
                updated_by,
                json.dumps(payload),
            ),
        )
        cur.close()
    except Exception as exc:
        logger.warning(f"Kill switch DB persist warning: {redact_secrets(str(exc))}")
    finally:
        if conn:
            conn.close()

    return payload


def assert_agents_not_paused() -> None:
    """Raise KillSwitchActiveError if the global UI Kill Switch is active."""
    st = get_kill_switch_state()
    if st.get("enabled"):
        reason = st.get("reason") or "All agent actions are currently paused by an administrator."
        raise KillSwitchActiveError(f"Kill switch is active: {reason}")


# -----------------------------------------------------------------------------
# Dead-Letter Queue (DLQ)
# -----------------------------------------------------------------------------
def enqueue_dead_letter(
    *,
    channel: str,
    payload: Dict[str, Any],
    error_message: str,
    sender_id: Optional[str] = None,
    target_project: str = "fixdesk",
    external_message_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Store a failed inbound message payload (redacted) in the PostgreSQL Dead-Letter Queue."""
    ensure_hardening_tables()
    from mcp_server.support_tools import get_db_connection

    dlq_id = f"dlq_{uuid.uuid4().hex[:12]}"
    safe_payload = _redact_obj(payload or {})
    safe_error = redact_secrets(str(error_message or "Unknown processing failure"))[:1000]

    conn = get_db_connection(readonly=False)
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO dead_letter_queue (
                id, channel, sender_id, target_project, external_message_id,
                payload, error_message, attempts, status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, 1, 'pending')
            RETURNING id, channel, sender_id, target_project, external_message_id,
                      payload, error_message, attempts, status, created_at, updated_at;
            """,
            (
                dlq_id,
                (channel or "webhook").lower(),
                sender_id,
                target_project or "fixdesk",
                external_message_id,
                json.dumps(safe_payload, default=str),
                safe_error,
            ),
        )
        row = cur.fetchone()
        cur.close()
        return {
            "id": row[0],
            "channel": row[1],
            "sender_id": row[2],
            "target_project": row[3],
            "external_message_id": row[4],
            "payload": row[5] if isinstance(row[5], dict) else safe_payload,
            "error_message": row[6],
            "attempts": int(row[7] or 1),
            "status": row[8],
            "created_at": str(row[9]),
            "updated_at": str(row[10]),
        }
    finally:
        conn.close()


def list_dead_letters(limit: int = 50) -> List[Dict[str, Any]]:
    """Return latest Dead-Letter Queue entries ordered newest-first."""
    ensure_hardening_tables()
    from mcp_server.support_tools import get_db_connection

    conn = None
    try:
        conn = get_db_connection(readonly=False)
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, channel, sender_id, target_project, external_message_id,
                   payload, error_message, attempts, status, created_at, updated_at
            FROM dead_letter_queue
            ORDER BY created_at DESC
            LIMIT %s;
            """,
            (max(1, min(200, int(limit))),),
        )
        rows = []
        for r in cur.fetchall():
            rows.append(
                {
                    "id": r[0],
                    "channel": r[1],
                    "sender_id": r[2],
                    "target_project": r[3],
                    "external_message_id": r[4],
                    "payload": r[5] if isinstance(r[5], dict) else json.loads(r[5] or "{}"),
                    "error_message": redact_secrets(str(r[6] or "")),
                    "attempts": int(r[7] or 1),
                    "status": r[8],
                    "created_at": str(r[9]),
                    "updated_at": str(r[10]),
                }
            )
        cur.close()
        return rows
    except Exception as exc:
        logger.warning(f"Failed listing dead letters: {redact_secrets(str(exc))}")
        return []
    finally:
        if conn:
            conn.close()


def update_dead_letter(
    dlq_id: str,
    *,
    status_val: str,
    error_message: Optional[str] = None,
    increment_attempts: bool = False,
) -> Optional[Dict[str, Any]]:
    """Update status/error/attempt count of a Dead-Letter Queue entry."""
    ensure_hardening_tables()
    from mcp_server.support_tools import get_db_connection

    conn = get_db_connection(readonly=False)
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE dead_letter_queue
            SET status = %s,
                error_message = COALESCE(%s, error_message),
                attempts = CASE WHEN %s THEN attempts + 1 ELSE attempts END,
                updated_at = NOW()
            WHERE id = %s
            RETURNING id, channel, sender_id, target_project, external_message_id,
                      payload, error_message, attempts, status, created_at, updated_at;
            """,
            (
                status_val,
                redact_secrets(error_message)[:1000] if error_message is not None else None,
                bool(increment_attempts),
                dlq_id,
            ),
        )
        r = cur.fetchone()
        cur.close()
        if not r:
            return None
        return {
            "id": r[0],
            "channel": r[1],
            "sender_id": r[2],
            "target_project": r[3],
            "external_message_id": r[4],
            "payload": r[5] if isinstance(r[5], dict) else json.loads(r[5] or "{}"),
            "error_message": redact_secrets(str(r[6] or "")),
            "attempts": int(r[7] or 1),
            "status": r[8],
            "created_at": str(r[9]),
            "updated_at": str(r[10]),
        }
    finally:
        conn.close()


# -----------------------------------------------------------------------------
# Webhook Replay Protection
# -----------------------------------------------------------------------------
def check_and_record_webhook_delivery(
    *,
    source: str,
    delivery_id: str,
    timestamp_value: Optional[str | int | float] = None,
    max_age_seconds: int = 300,
) -> None:
    """
    Prevent webhook replay attacks:
    1. Validate timestamp freshness when timestamp_value is supplied (`<= max_age_seconds`).
    2. Record `(source, delivery_id)` atomically in PostgreSQL & memory; reject duplicates.
    """
    src = (source or "webhook").strip().lower()[:32]
    deliv = (delivery_id or "").strip()[:255]
    now = time.time()

    if timestamp_value is not None and str(timestamp_value).strip():
        ts_float: Optional[float] = None
        raw_ts = str(timestamp_value).strip()
        try:
            ts_float = float(raw_ts)
        except ValueError:
            try:
                iso = raw_ts.replace("Z", "+00:00")
                ts_float = datetime.fromisoformat(iso).timestamp()
            except ValueError:
                ts_float = None
        if ts_float is not None:
            age = abs(now - ts_float)
            if age > max_age_seconds:
                raise StaleWebhookError(
                    f"Rejected stale webhook delivery from '{src}' (age {int(age)}s exceeds {max_age_seconds}s)."
                )

    if not deliv:
        return

    cache_key = (src, deliv)
    with _LOCK:
        if cache_key in _REPLAY_CACHE:
            raise WebhookReplayError(f"Replayed webhook delivery '{deliv}' rejected for '{src}'.")

    ensure_hardening_tables()
    from mcp_server.support_tools import get_db_connection

    conn = None
    try:
        conn = get_db_connection(readonly=False)
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO webhook_deliveries (source, delivery_id)
            VALUES (%s, %s)
            ON CONFLICT (source, delivery_id) DO NOTHING
            RETURNING delivery_id;
            """,
            (src, deliv),
        )
        inserted = cur.fetchone()
        cur.close()
        if not inserted:
            raise WebhookReplayError(f"Replayed webhook delivery '{deliv}' rejected for '{src}'.")
    except WebhookReplayError:
        raise
    except Exception:
        # DB unavailable: fallback to in-memory replay map cleanly
        pass
    finally:
        if conn:
            conn.close()

    with _LOCK:
        if len(_REPLAY_CACHE) >= _MAX_REPLAY_CACHE_ENTRIES:
            oldest_key = next(iter(_REPLAY_CACHE))
            _REPLAY_CACHE.pop(oldest_key, None)
        _REPLAY_CACHE[cache_key] = now


_BACKGROUND_JOBS: Dict[str, Dict[str, Any]] = {}
_ACTIVE_JOB_KEYS: Dict[Tuple[str, str], str] = {}
_JOB_EVENTS: Dict[str, threading.Event] = {}
_MAX_BACKGROUND_JOBS = 200


def _copy_job(job: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "job_id": job["job_id"],
        "kind": job["kind"],
        "ticket_id": job["ticket_id"],
        "status": job["status"],
        "operator": job["operator"],
        "created_at": job["created_at"],
        "started_at": job["started_at"],
        "finished_at": job["finished_at"],
        "result": job["result"],
        "error": job["error"],
    }


def _prune_completed_jobs_locked() -> None:
    if len(_BACKGROUND_JOBS) < _MAX_BACKGROUND_JOBS:
        return
    removable = [
        jid for jid, job in _BACKGROUND_JOBS.items()
        if job.get("status") not in {"queued", "running"}
    ]
    for jid in removable[: max(1, len(_BACKGROUND_JOBS) - _MAX_BACKGROUND_JOBS + 1)]:
        _BACKGROUND_JOBS.pop(jid, None)
        _JOB_EVENTS.pop(jid, None)


def submit_background_agent_job(
    kind: str,
    ticket_id: str,
    fn: Callable[[], Dict[str, Any]],
    *,
    operator_name: str = "human_operator",
) -> Tuple[Dict[str, Any], bool]:
    """
    Queue an asynchronous Coding Agent or Verification job in a background daemon thread.
    Deduplicates concurrent queued/running jobs for the same `(kind, ticket_id)` pair.
    Returns `(job_snapshot, created_new)`.
    """
    clean_kind = str(kind or "agent").strip().lower()
    clean_ticket = str(ticket_id or "").strip()
    dedupe_key = (clean_kind, clean_ticket)

    with _LOCK:
        existing_id = _ACTIVE_JOB_KEYS.get(dedupe_key)
        existing = _BACKGROUND_JOBS.get(existing_id) if existing_id else None
        if existing and existing.get("status") in {"queued", "running"}:
            return _copy_job(existing), False

        _prune_completed_jobs_locked()
        job_id = f"job_{uuid.uuid4().hex[:12]}"
        job: Dict[str, Any] = {
            "job_id": job_id,
            "kind": clean_kind,
            "ticket_id": clean_ticket,
            "status": "queued",
            "operator": str(operator_name or "human_operator"),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "started_at": None,
            "finished_at": None,
            "result": None,
            "error": None,
        }
        _BACKGROUND_JOBS[job_id] = job
        _ACTIVE_JOB_KEYS[dedupe_key] = job_id
        done_event = threading.Event()
        _JOB_EVENTS[job_id] = done_event
        snapshot = _copy_job(job)

    def _worker() -> None:
        with _LOCK:
            current = _BACKGROUND_JOBS.get(job_id)
            if current is not None:
                current["status"] = "running"
                current["started_at"] = datetime.now(timezone.utc).isoformat()
        try:
            outcome = fn()
            with _LOCK:
                current = _BACKGROUND_JOBS.get(job_id)
                if current is not None:
                    current["status"] = "completed"
                    current["result"] = outcome
                    current["finished_at"] = datetime.now(timezone.utc).isoformat()
        except Exception as exc:
            logger.error(
                "Background %s job %s for ticket %s failed: %s",
                clean_kind,
                job_id,
                clean_ticket,
                redact_secrets(str(exc)),
                exc_info=True,
            )
            with _LOCK:
                current = _BACKGROUND_JOBS.get(job_id)
                if current is not None:
                    current["status"] = "failed"
                    current["error"] = redact_secrets(str(exc))
                    current["finished_at"] = datetime.now(timezone.utc).isoformat()
        finally:
            with _LOCK:
                if _ACTIVE_JOB_KEYS.get(dedupe_key) == job_id:
                    _ACTIVE_JOB_KEYS.pop(dedupe_key, None)
            done_event.set()

    thread = threading.Thread(target=_worker, name=f"fixdesk-{clean_kind}-{job_id}", daemon=True)
    thread.start()
    return snapshot, True


def get_background_job(job_id: str) -> Optional[Dict[str, Any]]:
    """Return a thread-safe snapshot of one background agent job, or None."""
    clean_id = str(job_id or "").strip()
    if not clean_id:
        return None
    with _LOCK:
        job = _BACKGROUND_JOBS.get(clean_id)
        return _copy_job(job) if job is not None else None


def await_background_job(job_id: str, timeout: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Block until a queued/running background job finishes (or timeout expires) and return its snapshot."""
    clean_id = str(job_id or "").strip()
    if not clean_id:
        return None
    with _LOCK:
        ev = _JOB_EVENTS.get(clean_id)
    if ev is not None:
        ev.wait(timeout=timeout)
    return get_background_job(clean_id)


def list_background_jobs(
    *,
    ticket_id: Optional[str] = None,
    kind: Optional[str] = None,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """Return recent background agent jobs (most recent first) with optional ticket/kind filters."""
    clean_ticket = str(ticket_id).strip() if ticket_id else None
    clean_kind = str(kind).strip().lower() if kind else None
    bounded = max(1, min(int(limit or 50), 200))
    with _LOCK:
        jobs = list(reversed(_BACKGROUND_JOBS.values()))
        filtered = [
            _copy_job(j)
            for j in jobs
            if (clean_ticket is None or j.get("ticket_id") == clean_ticket)
            and (clean_kind is None or j.get("kind") == clean_kind)
        ]
        return filtered[:bounded]


def reset_background_jobs() -> None:
    """Clear in-memory background job registry (intended for isolated test cleanup)."""
    with _LOCK:
        _BACKGROUND_JOBS.clear()
        _ACTIVE_JOB_KEYS.clear()
        _JOB_EVENTS.clear()
