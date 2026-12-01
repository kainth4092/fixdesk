"""
Isolated Git Worktree / Shallow Clone Lifecycle for Phase 3 Coding Agent
------------------------------------------------------------------------
Creates an ephemeral workspace on a dedicated `fix/<ticket_id>-<short-slug>` branch
in a temporary directory, refuses dirty shared checkouts, never modifies `main`,
and removes the temporary workspace after execution.
"""

import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from backend.support.security import redact_secrets

logger = logging.getLogger("coding_agent_workspace")

PROTECTED_BRANCHES = {"main", "master", "prod", "production"}


class DirtyCheckoutError(RuntimeError):
    """Raised when the source repository checkout has uncommitted changes."""


def build_fix_branch_name(ticket_id: str, summary: str) -> str:
    """Generate a deterministic, safe branch name strictly prefixed with `fix/`."""
    clean_ticket = re.sub(r"[^a-z0-9_-]+", "-", (ticket_id or "ticket").lower()).strip("-") or "ticket"
    slug_words = re.findall(r"[a-z0-9]+", (summary or "bugfix").lower())[:5]
    slug = "-".join(slug_words) or "fix"
    branch = f"fix/{clean_ticket}-{slug}"[:64].rstrip("-")
    if branch in PROTECTED_BRANCHES or not branch.startswith("fix/"):
        branch = f"fix/{clean_ticket}-patch"
    return branch


def _run_git(cwd: Path, args: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def ensure_clean_checkout(repo_root: Path) -> None:
    """Refuse to start if the local repository checkout contains uncommitted changes."""
    if not (repo_root / ".git").exists():
        raise RuntimeError(f"Repository '{repo_root}' is not a valid git checkout (.git missing).")
    res = _run_git(repo_root, ["status", "--porcelain"])
    if res.returncode != 0:
        raise RuntimeError(f"git status failed: {redact_secrets(res.stderr)}")
    if res.stdout.strip():
        raise DirtyCheckoutError(
            "Refused: target repository has uncommitted local changes. Commit or stash before running Coding Agent."
        )


@dataclass
class IsolatedWorkspace:
    """Tracks temporary workspace path, source repo, branch name, and isolation method."""

    source_repo: Path
    workspace_dir: Path
    branch_name: str
    base_branch: str
    mode: str  # "worktree" or "clone"
    cleaned_up: bool = False

    def cleanup(self) -> None:
        """Delete the temporary worktree or clone directory cleanly."""
        if self.cleaned_up:
            return
        try:
            if self.mode == "worktree" and self.source_repo.exists():
                _run_git(self.source_repo, ["worktree", "remove", "--force", str(self.workspace_dir)])
        except Exception as exc:
            logger.warning(f"Worktree remove warning: {redact_secrets(str(exc))}")
        finally:
            try:
                if self.workspace_dir.exists():
                    shutil.rmtree(self.workspace_dir, ignore_errors=True)
            except Exception:
                pass
            self.cleaned_up = True


def create_isolated_workspace(
    source_repo: Path,
    ticket_id: str,
    summary: str,
    base_branch: str = "main",
    prefer_clone: bool = False,
) -> IsolatedWorkspace:
    """
    Create an isolated temporary git worktree (or shallow local clone) on `fix/<ticket_id>-<slug>`.
    Guarantees zero edits ever touch `source_repo` or `main`.
    """
    repo_root = Path(source_repo).resolve()
    ensure_clean_checkout(repo_root)

    branch_name = build_fix_branch_name(ticket_id, summary)
    temp_root = Path(tempfile.mkdtemp(prefix=f"fixdesk_{ticket_id}_")).resolve()

    if not prefer_clone:
        # Remove stale local branch with the exact same name if retrying a ticket ID.
        _run_git(repo_root, ["worktree", "prune"])
        wt_res = _run_git(repo_root, ["worktree", "add", "-B", branch_name, str(temp_root), base_branch])
        if wt_res.returncode == 0:
            return IsolatedWorkspace(
                source_repo=repo_root,
                workspace_dir=temp_root,
                branch_name=branch_name,
                base_branch=base_branch,
                mode="worktree",
            )

    # Clean directory and fall back cleanly to isolated shallow clone.
    shutil.rmtree(temp_root, ignore_errors=True)
    clone_res = _run_git(
        repo_root.parent,
        ["clone", "--depth", "1", "--branch", base_branch, f"file://{repo_root}", str(temp_root)],
    )
    if clone_res.returncode != 0:
        shutil.rmtree(temp_root, ignore_errors=True)
        raise RuntimeError(f"Could not create isolated workspace: {redact_secrets(clone_res.stderr)}")

    co_res = _run_git(temp_root, ["checkout", "-b", branch_name])
    if co_res.returncode != 0:
        shutil.rmtree(temp_root, ignore_errors=True)
        raise RuntimeError(f"Could not create branch '{branch_name}': {redact_secrets(co_res.stderr)}")

    # Preserve origin URL if source_repo has an external remote.
    remote_res = _run_git(repo_root, ["remote", "get-url", "origin"])
    if remote_res.returncode == 0 and remote_res.stdout.strip():
        _run_git(temp_root, ["remote", "set-url", "origin", remote_res.stdout.strip()])

    return IsolatedWorkspace(
        source_repo=repo_root,
        workspace_dir=temp_root,
        branch_name=branch_name,
        base_branch=base_branch,
        mode="clone",
    )
