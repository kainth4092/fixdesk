"""
Local App Disk Storage for Verification Screenshots & Reports
-------------------------------------------------------------
Stores Playwright PNG screenshots and `report.json` under `VERIFICATION_STORAGE_DIR`
(default `./data/verifications`, strictly git-ignored and excluded from RDS/Postgres).
"""

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional

from backend.coding_agent.policy import dual_redact_secrets

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_SAFE_TICKET_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_SAFE_FILE_RE = re.compile(r"^[a-zA-Z0-9_.-]+\.(png|json)$")


def _redact_nested(value: Any) -> Any:
    if isinstance(value, str):
        return dual_redact_secrets(value)
    if isinstance(value, list):
        return [_redact_nested(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _redact_nested(v) for k, v in value.items()}
    return value


def get_verification_root() -> Path:
    """Resolve and create local git-ignored verification evidence root."""
    raw = (os.environ.get("VERIFICATION_STORAGE_DIR") or "").strip()
    if raw:
        root = Path(raw)
        if not root.is_absolute():
            root = (REPO_ROOT / root).resolve()
        else:
            root = root.resolve()
    else:
        data_dir = (os.environ.get("DATA_DIR") or "").strip()
        base = Path(data_dir).resolve() if data_dir and Path(data_dir).is_absolute() else (REPO_ROOT / (data_dir or "data")).resolve()
        root = (base / "verifications").resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def get_ticket_evidence_dir(ticket_id: str) -> Path:
    """Return a path-safe storage directory for one ticket's screenshots and report."""
    safe_id = _SAFE_TICKET_RE.sub("", str(ticket_id or "").strip()) or "ticket_unknown"
    target = (get_verification_root() / safe_id).resolve()
    target.mkdir(parents=True, exist_ok=True)
    return target


def resolve_evidence_file(ticket_id: str, filename: str) -> Path:
    """Confine evidence filename strictly to `<storage>/<ticket_id>/<safe_file>.(png|json)`."""
    clean_name = Path(str(filename or "")).name
    if not clean_name or not _SAFE_FILE_RE.match(clean_name):
        raise ValueError("Invalid verification evidence filename.")
    evidence_dir = get_ticket_evidence_dir(ticket_id)
    target = (evidence_dir / clean_name).resolve()
    if target.parent != evidence_dir:
        raise PermissionError("Path traversal outside verification storage blocked.")
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"Evidence file '{clean_name}' not found for ticket '{ticket_id}'.")
    return target


def save_verification_report(ticket_id: str, report: Dict[str, Any]) -> Dict[str, Any]:
    """Redact any secret-looking tokens and persist `report.json` to local disk."""
    redacted = _redact_nested(report)
    out_dir = get_ticket_evidence_dir(ticket_id)
    report_path = out_dir / "report.json"
    report_path.write_text(json.dumps(redacted, indent=2, default=str), encoding="utf-8")
    return redacted


def load_verification_report(ticket_id: str) -> Optional[Dict[str, Any]]:
    """Load persisted `report.json` for a ticket if present."""
    safe_id = _SAFE_TICKET_RE.sub("", str(ticket_id or "").strip())
    if not safe_id:
        return None
    report_path = get_verification_root() / safe_id / "report.json"
    if not report_path.exists():
        return None
    try:
        return json.loads(report_path.read_text(encoding="utf-8"))
    except Exception:
        return None
