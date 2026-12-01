"""
Thread-safe Daily AI Request, Token & Cost Budget Guard for Fixdesk.
Tracks daily Vertex AI / Gemini calls locally in `data/.budget_state.json`
to prevent accidental quota/billing spikes during laptop development.
"""

import json
import os
import threading
from datetime import date
from pathlib import Path
from typing import Any, Dict, Optional


class BudgetExceededError(RuntimeError):
    """Raised when daily AI request, token, or USD cost safety limits are reached."""


_LOCK = threading.Lock()


def _get_budget_file_path() -> Path:
    custom = os.environ.get("AI_BUDGET_STATE_PATH", "").strip()
    if custom:
        return Path(custom).expanduser()
    data_dir = os.environ.get("DATA_DIR", "").strip()
    if data_dir:
        return Path(data_dir).expanduser() / ".budget_state.json"
    repo_root = Path(__file__).resolve().parents[2]
    return repo_root / "data" / ".budget_state.json"


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default)).strip()))
    except ValueError:
        return default


def _float_env(name: str, default: float) -> float:
    try:
        val = float(os.environ.get(name, str(default)).strip())
        return min(1.0, max(0.05, val))
    except ValueError:
        return default


def _positive_float_env(name: str, default: float) -> float:
    try:
        val = float(os.environ.get(name, str(default)).strip())
        return max(0.0001, val)
    except ValueError:
        return default


def _load_state_unlocked(path: Path) -> Dict[str, Any]:
    today = date.today().isoformat()
    default_state = {
        "date": today,
        "requests_used": 0,
        "tokens_used": 0,
        "input_tokens_used": 0,
        "output_tokens_used": 0,
        "estimated_cost_usd": 0.0,
    }
    if not path.exists():
        return default_state
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("date") != today:
            return default_state
        return {
            "date": today,
            "requests_used": int(data.get("requests_used", 0)),
            "tokens_used": int(data.get("tokens_used", 0)),
            "input_tokens_used": int(data.get("input_tokens_used", 0)),
            "output_tokens_used": int(data.get("output_tokens_used", 0)),
            "estimated_cost_usd": round(float(data.get("estimated_cost_usd", 0.0) or 0.0), 6),
        }
    except Exception:
        return default_state


def _save_state_unlocked(path: Path, state: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except OSError:
        # Never crash core flows if state file is read-only
        pass


def estimate_tokens(text_or_chars: int | str) -> int:
    if isinstance(text_or_chars, str):
        chars = len(text_or_chars)
    else:
        chars = max(0, int(text_or_chars))
    return max(1, (chars + 3) // 4) if chars > 0 else 0


def estimate_cost_usd(input_tokens: int, output_tokens: int) -> float:
    """Estimate USD cost using conservative configurable Gemini per-1M token pricing."""
    in_rate = _positive_float_env("AI_COST_PER_1M_INPUT_TOKENS_USD", 0.10)
    out_rate = _positive_float_env("AI_COST_PER_1M_OUTPUT_TOKENS_USD", 0.40)
    usd = (max(0, int(input_tokens)) / 1_000_000.0) * in_rate + (
        max(0, int(output_tokens)) / 1_000_000.0
    ) * out_rate
    return round(usd, 6)


def get_budget_status() -> Dict[str, Any]:
    """Return current daily AI usage, estimated USD cost, caps, and warning state."""
    req_limit = _int_env("AI_DAILY_REQUEST_LIMIT", 500)
    tok_limit = _int_env("AI_DAILY_TOKEN_LIMIT", 500000)
    cost_limit = _positive_float_env("AI_DAILY_COST_LIMIT_USD", 5.0)
    warn_ratio = _float_env("AI_BUDGET_WARN_RATIO", 0.8)

    path = _get_budget_file_path()
    with _LOCK:
        state = _load_state_unlocked(path)

    req_used = state["requests_used"]
    tok_used = state["tokens_used"]
    cost_used = round(float(state.get("estimated_cost_usd", 0.0) or 0.0), 6)

    req_ratio = req_used / req_limit
    tok_ratio = tok_used / tok_limit
    cost_ratio = cost_used / cost_limit
    usage_ratio = round(max(req_ratio, tok_ratio, cost_ratio), 4)

    limit_reached = req_used >= req_limit or tok_used >= tok_limit or cost_used >= cost_limit
    warning_active = usage_ratio >= warn_ratio
    alert_level = "exceeded" if limit_reached else ("warning" if warning_active else "ok")

    message = None
    if limit_reached:
        message = (
            f"Daily AI safety budget reached ({req_used}/{req_limit} requests, "
            f"{tok_used:,}/{tok_limit:,} tokens, ${cost_used:.4f}/${cost_limit:.2f}). Live calls are paused until tomorrow."
        )
    elif warning_active:
        pct = int(round(usage_ratio * 100))
        message = (
            f"Daily AI budget at {pct}% ({req_used}/{req_limit} requests, "
            f"{tok_used:,}/{tok_limit:,} tokens, ${cost_used:.4f}/${cost_limit:.2f})."
        )

    return {
        "date": state["date"],
        "requests_used": req_used,
        "request_limit": req_limit,
        "tokens_used": tok_used,
        "token_limit": tok_limit,
        "input_tokens_used": state.get("input_tokens_used", 0),
        "output_tokens_used": state.get("output_tokens_used", 0),
        "estimated_cost_usd": round(cost_used, 4),
        "cost_limit_usd": round(cost_limit, 2),
        "warn_ratio": warn_ratio,
        "usage_ratio": usage_ratio,
        "warning_active": warning_active,
        "limit_reached": limit_reached,
        "alert_level": alert_level,
        "message": message,
    }


def check_budget_available() -> Dict[str, Any]:
    """Raise BudgetExceededError if daily request, token, or cost limit has been reached."""
    status = get_budget_status()
    if status["limit_reached"]:
        raise BudgetExceededError(status["message"])
    return status


def record_ai_usage(
    requests: int = 1,
    input_chars: int = 0,
    output_chars: int = 0,
    tokens: Optional[int] = None,
    input_tokens: Optional[int] = None,
    output_tokens: Optional[int] = None,
) -> Dict[str, Any]:
    """Atomically increment daily request, token, and estimated USD cost counters."""
    est_in = max(0, int(input_tokens)) if input_tokens is not None else estimate_tokens(input_chars)
    est_out = max(0, int(output_tokens)) if output_tokens is not None else estimate_tokens(output_chars)
    added_tokens = max(0, int(tokens)) if tokens is not None else (est_in + est_out)
    if tokens is not None and input_tokens is None and output_tokens is None:
        # Split reported total tokens proportionally between input/output if not provided separately
        est_in = int(added_tokens * 0.7)
        est_out = max(0, added_tokens - est_in)
    added_cost = estimate_cost_usd(est_in, est_out)

    path = _get_budget_file_path()
    with _LOCK:
        state = _load_state_unlocked(path)
        state["requests_used"] += max(0, int(requests))
        state["tokens_used"] += added_tokens
        state["input_tokens_used"] += est_in
        state["output_tokens_used"] += est_out
        state["estimated_cost_usd"] = round(float(state.get("estimated_cost_usd", 0.0)) + added_cost, 6)
        _save_state_unlocked(path, state)
    return get_budget_status()


def reset_budget_state() -> None:
    """Reset the local daily budget file (used in tests or operator reset)."""
    path = _get_budget_file_path()
    with _LOCK:
        if path.exists():
            path.unlink()
