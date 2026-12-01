"""
Safety Policy Guards for Phase 3 Coding Agent
---------------------------------------------
Enforces:
1. Practice-repository-only execution lock (`is_practice_repo: true`).
2. Protected file read/write blocks (.env, secrets, workflows, lockfiles, auth, destructive migrations).
3. Maximum changed files & changed lines caps per PR.
4. Dual secret redaction & untrusted-data prompt isolation.
"""

import fnmatch
import os
import re
from pathlib import Path
from typing import Iterable, Optional

from backend.support.security import redact_secrets as channel_redact
from project_init.config import ProjectConfig
from project_init.security import LOCKFILE_NAMES, redact_secrets as code_redact

DEFAULT_PROTECTED_GLOBS = (
    ".env",
    ".env.*",
    "*.env",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    "*secret*",
    "*credentials*",
    "*.tfstate*",
    ".github/workflows/*",
    ".github/workflows/**",
    ".gitlab-ci.yml",
    "Jenkinsfile",
    ".circleci/*",
    ".circleci/**",
    "azure-pipelines.yml",
    "**/auth/*",
    "**/auth/**",
    "*auth*.py",
    "*auth*.js",
    "*permission*",
    "**/security.py",
    "security.py",
    "infra/init.sql",
)

_DESTRUCTIVE_SQL_MIGRATION_RE = re.compile(
    r"\b(?:DROP\s+TABLE|DROP\s+COLUMN|TRUNCATE\s+TABLE|DELETE\s+FROM)\b",
    re.IGNORECASE,
)


class PracticeRepoRequiredError(PermissionError):
    """Raised when attempting to run the Coding Agent against a non-practice repository."""


class ProtectedFileError(PermissionError):
    """Raised when the Coding Agent tries to read a secret file or write a protected file."""


class ChangeLimitError(ValueError):
    """Raised when proposed changes exceed configured max files or max lines limits."""


def dual_redact_secrets(text: str) -> str:
    """Apply both Phase 1 code redaction and Phase 2 channel secret redaction."""
    if not text:
        return ""
    return channel_redact(code_redact(str(text)))


def wrap_untrusted_text(source_label: str, text: str) -> str:
    """Wrap untrusted tickets, code files, and comments cleanly inside boundary tags."""
    safe_content = dual_redact_secrets(text or "")
    safe_label = re.sub(r"[^A-Za-z0-9_.:/-]", "_", source_label or "untrusted")
    return f'<untrusted_data source="{safe_label}">\n{safe_content}\n</untrusted_data>'


def validate_practice_project(cfg: ProjectConfig) -> None:
    """
    Refuse to run the Coding Agent unless `cfg` is explicitly configured as an allowed repo.
    If `GITHUB_ALLOWED_REPO` or `GITHUB_PRACTICE_REPO` is set, enforce exact `owner/repo` match.
    """
    if not cfg.is_allowed_repo:
        raise PracticeRepoRequiredError(
            f"Refused: repository '{cfg.name}' is not enabled as an allowed repository "
            "(set `is_practice_repo: true` / `allowed_repo: true` in projects.yaml). "
            "The Coding Agent refuses to run against any other repository."
        )
    raw_allowed = (
        os.environ.get("GITHUB_ALLOWED_REPO", "").strip()
        or os.environ.get("GITHUB_PRACTICE_REPO", "").strip()
    )
    allowed_repos = {item.strip().lower() for item in raw_allowed.split(",") if item.strip()}
    if allowed_repos and cfg.github_repo and cfg.github_repo.strip().lower() not in allowed_repos:
        raise PracticeRepoRequiredError(
            f"Refused: project '{cfg.name}' github_repo '{cfg.github_repo}' is not in "
            f"configured allowed repo(s) '{', '.join(sorted(allowed_repos))}'."
        )


AllowedRepoRequiredError = PracticeRepoRequiredError
validate_allowed_project = validate_practice_project


def is_secret_read_blocked(rel_path: str) -> Optional[str]:
    """Return a refusal reason if reading `rel_path` could access .env or private key files."""
    posix = Path(rel_path).as_posix().removeprefix("./")
    name = Path(posix).name.lower()
    if name == ".env" or name.startswith(".env.") or name.endswith(".env"):
        return f"Reading environment secret file '{posix}' is strictly prohibited."
    for pat in ("*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*", "*.kdbx", "service-account*.json"):
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(posix.lower(), pat):
            return f"Reading sensitive credential file '{posix}' is strictly prohibited."
    return None


def check_protected_write(
    rel_path: str,
    new_content: str = "",
    extra_globs: Iterable[str] = (),
    allow_protected: bool = False,
) -> Optional[str]:
    """
    Check whether writing `rel_path` violates protected-path or destructive-migration rules.
    Returns reason string when blocked, else None.
    """
    if allow_protected:
        return None

    posix = Path(rel_path).as_posix().removeprefix("./")
    low = posix.lower()
    name = Path(posix).name.lower()

    if name in LOCKFILE_NAMES or low in LOCKFILE_NAMES:
        return f"Modifying dependency lockfile '{posix}' requires human approval."

    all_globs = list(DEFAULT_PROTECTED_GLOBS) + [g.strip() for g in extra_globs if g and g.strip()]
    for pat in all_globs:
        pat_low = pat.lower()
        if fnmatch.fnmatch(low, pat_low) or fnmatch.fnmatch(name, pat_low):
            return f"Protected path '{posix}' (matched rule '{pat}') cannot be modified without human override."

    if name.endswith(".sql") or "/migrations/" in low or low.startswith("migrations/"):
        if _DESTRUCTIVE_SQL_MIGRATION_RE.search(new_content or ""):
            return f"Destructive SQL migration statement in '{posix}' is blocked without human review."

    return None


def enforce_change_limits(
    changed_files: int,
    changed_lines: int,
    max_files: Optional[int] = None,
    max_lines: Optional[int] = None,
) -> None:
    """Enforce maximum changed files & lines per PR so oversized edits escalate to human review."""
    limit_files = max_files or int(os.environ.get("CODING_AGENT_MAX_FILES", "4") or "4")
    limit_lines = max_lines or int(os.environ.get("CODING_AGENT_MAX_LINES", "120") or "120")

    if changed_files > limit_files:
        raise ChangeLimitError(
            f"needs_human: PR modifies {changed_files} files (limit {limit_files}). Split or review manually."
        )
    if changed_lines > limit_lines:
        raise ChangeLimitError(
            f"needs_human: PR modifies {changed_lines} lines (limit {limit_lines}). Split or review manually."
        )
