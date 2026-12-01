"""
Isolated Git Worktree / Shallow Clone Lifecycle for Phase 3 Coding Agent
------------------------------------------------------------------------
Creates an ephemeral workspace on a dedicated `fix/<ticket_id>-<short-slug>` branch
in a temporary directory, refuses dirty shared checkouts, never modifies `main`,
and removes the temporary workspace after execution.
"""

import base64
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


def _remote_branch_names(repo_root: Path, prefix: str, github_token: str = "") -> set[str]:
    """Return remote head branch names under `origin` starting with `prefix` without leaking credentials."""
    remote_res = _run_git(repo_root, ["remote", "get-url", "origin"], timeout=5)
    if remote_res.returncode != 0 or not remote_res.stdout.strip():
        return set()

    remote_url = remote_res.stdout.strip()
    cmd = ["git"]
    tok = (github_token or "").strip()
    if tok and remote_url.startswith("https://github.com/"):
        basic = base64.b64encode(f"x-access-token:{tok}".encode("utf-8")).decode("ascii")
        cmd.extend(["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"])
    cmd.extend(["ls-remote", "--heads", "origin", f"{prefix}*"])

    try:
        res = subprocess.run(cmd, cwd=str(repo_root), capture_output=True, text=True, timeout=10)
        if res.returncode != 0:
            return set()
        existing: set[str] = set()
        for line in res.stdout.splitlines():
            parts = line.split("\t", 1)
            if len(parts) == 2 and parts[1].startswith("refs/heads/"):
                existing.add(parts[1][len("refs/heads/"):].strip())
        return existing
    except Exception:
        return set()


def _resolve_unique_fix_branch(
    repo_root: Path,
    base_branch_name: str,
    github_token: str = "",
) -> str:
    """Append `-r2`, `-r3`, ... only if `base_branch_name` already exists on `origin`."""
    prefix = base_branch_name[:58].rstrip("-")
    remote_heads = _remote_branch_names(repo_root, prefix, github_token=github_token)
    if base_branch_name not in remote_heads:
        return base_branch_name

    for idx in range(2, 50):
        candidate = f"{prefix}-r{idx}"
        if candidate not in remote_heads:
            return candidate
    raise RuntimeError(f"Too many existing retry branches on origin for '{base_branch_name}'.")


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
    source_repo: Optional[Path] = None,
    ticket_id: str = "ticket",
    summary: str = "bugfix",
    base_branch: str = "main",
    prefer_clone: bool = False,
    github_token: str = "",
    clone_url: str = "",
) -> IsolatedWorkspace:
    """
    Create an isolated temporary git worktree (or shallow clone from local_path / clone_url)
    on `fix/<ticket_id>-<slug>`. Guarantees zero edits ever touch `source_repo` or `main`.
    """
    has_local = bool(source_repo and Path(source_repo).exists() and (Path(source_repo) / ".git").exists())
    if not has_local and clone_url:
        temp_root = Path(tempfile.mkdtemp(prefix=f"fixdesk_{ticket_id}_")).resolve()
        branch_name = build_fix_branch_name(ticket_id, summary)
        cmd = ["git"]
        tok = (github_token or "").strip()
        if tok and clone_url.startswith("https://github.com/"):
            basic = base64.b64encode(f"x-access-token:{tok}".encode("utf-8")).decode("ascii")
            cmd.extend(["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"])
        cmd.extend(["clone", "--depth", "1", "--branch", base_branch, clone_url, str(temp_root)])
        clone_res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if clone_res.returncode != 0:
            shutil.rmtree(temp_root, ignore_errors=True)
            raise RuntimeError(f"Could not clone repository: {redact_secrets(clone_res.stderr)}")
        co_res = _run_git(temp_root, ["checkout", "-b", branch_name])
        if co_res.returncode != 0:
            shutil.rmtree(temp_root, ignore_errors=True)
            raise RuntimeError(f"Could not create branch '{branch_name}': {redact_secrets(co_res.stderr)}")
        return IsolatedWorkspace(
            source_repo=temp_root,
            workspace_dir=temp_root,
            branch_name=branch_name,
            base_branch=base_branch,
            mode="clone",
        )

    repo_root = Path(source_repo).resolve()
    ensure_clean_checkout(repo_root)

    base_fix_branch = build_fix_branch_name(ticket_id, summary)
    branch_name = _resolve_unique_fix_branch(repo_root, base_fix_branch, github_token=github_token)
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
