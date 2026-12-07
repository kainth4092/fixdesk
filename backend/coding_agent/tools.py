"""
Allowlisted Tools for FixDesk Phase 3 Coding Agent
--------------------------------------------------
Exposes strictly scoped, path-confined tools — zero free terminal and zero arbitrary shell:
- read_file
- search_code
- write_file
- apply_patch
- run_tests
- git_status
- git_diff
- git_commit
- git_push
- create_pr
"""

import base64
import logging
import os
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from backend.coding_agent.github_client import GitHubPrClient
from backend.coding_agent.policy import (
    ProtectedFileError,
    check_protected_write,
    dual_redact_secrets,
    enforce_change_limits,
    is_secret_read_blocked,
)
from backend.coding_agent.workspace import IsolatedWorkspace, PROTECTED_BRANCHES
from project_init.config import ProjectConfig, resolve_safe_path
from project_init.security import check_chunk_security

logger = logging.getLogger("coding_agent_tools")

DEFAULT_TEST_TIMEOUT_SECONDS = int(os.environ.get("CODING_AGENT_TEST_TIMEOUT", "60") or "60")


class AllowlistedCodingTools:
    """Path-confined, audited toolbelt bound strictly to one IsolatedWorkspace."""

    ALLOWED_TOOL_NAMES = (
        "read_file",
        "search_code",
        "write_file",
        "apply_patch",
        "run_tests",
        "git_status",
        "git_diff",
        "git_commit",
        "git_push",
        "create_pr",
    )

    def __init__(
        self,
        *,
        ticket_id: str,
        workspace: IsolatedWorkspace,
        project_cfg: ProjectConfig,
        github_client: Optional[GitHubPrClient] = None,
        allow_protected_paths: bool = False,
        audit_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.ticket_id = ticket_id
        self.workspace = workspace
        self.workspace_root = workspace.workspace_dir.resolve()
        self.project_cfg = project_cfg
        self.github_client = github_client or GitHubPrClient(
            practice_repo=project_cfg.github_repo,
            token_env=project_cfg.github_token_env,
        )
        self.allow_protected_paths = bool(allow_protected_paths)
        self.audit_callback = audit_callback
        self.audit_events: List[Dict[str, Any]] = []
        self.files_read: List[str] = []
        self.files_written: List[str] = []

    def _record_audit(self, tool: str, files: List[str], result: str, details: Optional[Dict[str, Any]] = None) -> None:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "who": "coding_agent",
            "tool": tool,
            "files": list(files),
            "result": dual_redact_secrets(result)[:400],
            "details": details or {},
        }
        self.audit_events.append(entry)
        if self.audit_callback:
            try:
                self.audit_callback(entry)
            except Exception as exc:
                logger.warning(f"Audit callback error: {dual_redact_secrets(str(exc))}")

    def _confine(self, rel_path: str) -> Path:
        return resolve_safe_path(self.workspace_root, rel_path)

    def read_file(self, rel_path: str, max_chars: int = 12000) -> str:
        """Read a single file strictly inside workspace_root; blocks .env & key files."""
        target = self._confine(rel_path)
        rel_posix = target.relative_to(self.workspace_root).as_posix()

        blocked = is_secret_read_blocked(rel_posix)
        if blocked:
            self._record_audit("read_file", [rel_posix], f"BLOCKED: {blocked}")
            raise ProtectedFileError(blocked)

        if not target.exists() or not target.is_file():
            self._record_audit("read_file", [rel_posix], "NOT_FOUND")
            raise FileNotFoundError(f"File '{rel_posix}' does not exist in workspace.")

        raw = target.read_text(encoding="utf-8", errors="replace")[:max_chars]
        safe_content = dual_redact_secrets(raw)
        if rel_posix not in self.files_read:
            self.files_read.append(rel_posix)
        self._record_audit("read_file", [rel_posix], f"OK ({len(safe_content)} chars)")
        return safe_content

    def search_code(self, query: str, top_k: int = 5, code_only: bool = True) -> List[Dict[str, Any]]:
        """
        Query Phase 1 Codebase RAG when indexed for this project (preferring source code over docs),
        plus safe lexical search over non-secret text files inside workspace_root.
        """
        results: List[Dict[str, Any]] = []
        clean_q = dual_redact_secrets((query or "").strip())
        if not clean_q:
            return results

        from project_init.retriever import is_code_file_path

        try:
            from project_init.retriever import search_codebase
            rag_hits = search_codebase(
                project=self.project_cfg.name,
                query=clean_q,
                top_k=top_k,
                code_only=code_only,
            )
            for item in rag_hits:
                fp = dual_redact_secrets(str(item.get("file_path") or ""))
                if code_only and not is_code_file_path(fp):
                    continue
                results.append(
                    {
                        "file_path": fp,
                        "start_line": int(item.get("start_line") or 1),
                        "end_line": int(item.get("end_line") or 1),
                        "symbol_name": dual_redact_secrets(str(item.get("symbol_name") or "")),
                        "snippet": dual_redact_secrets(str(item.get("snippet") or "")),
                        "score": float(item.get("score") or 0.0),
                    }
                )
        except Exception:
            pass

        if not results:
            # Lexical fallback inside workspace for isolated/unindexed practice repositories.
            tokens = [t.lower() for t in clean_q.replace("/", " ").split() if len(t) >= 3]
            fallback_docs: List[Dict[str, Any]] = []
            for file_path in sorted(self.workspace_root.rglob("*")):
                if not file_path.is_file():
                    continue
                if any(part in (".git", "node_modules", ".venv", "__pycache__", ".pytest_cache") for part in file_path.parts):
                    continue
                rel_posix = file_path.relative_to(self.workspace_root).as_posix()
                if is_secret_read_blocked(rel_posix):
                    continue
                try:
                    text = file_path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                low = text.lower()
                score = sum(1 for tok in tokens if tok in low or tok in rel_posix.lower())
                if score > 0:
                    lines = text.splitlines()
                    hit = {
                        "file_path": rel_posix,
                        "start_line": 1,
                        "end_line": min(len(lines), 40),
                        "symbol_name": "",
                        "snippet": dual_redact_secrets("\n".join(lines[:40])),
                        "score": float(score),
                    }
                    if code_only and not is_code_file_path(rel_posix):
                        fallback_docs.append(hit)
                    else:
                        results.append(hit)
            if not results and fallback_docs:
                results = fallback_docs
            results.sort(key=lambda r: r["score"], reverse=True)
            results = results[:top_k]

        self._record_audit(
            "search_code",
            [r["file_path"] for r in results],
            f"Found {len(results)} code match(es)",
        )
        return results

    def write_file(self, rel_path: str, content: str) -> Dict[str, Any]:
        """Write file strictly inside workspace_root after checking protected-path & secret rules."""
        target = self._confine(rel_path)
        rel_posix = target.relative_to(self.workspace_root).as_posix()

        reason = check_protected_write(
            rel_posix,
            new_content=content,
            extra_globs=self.project_cfg.protected_paths,
            allow_protected=self.allow_protected_paths,
        )
        if reason:
            self._record_audit("write_file", [rel_posix], f"BLOCKED: {reason}")
            raise ProtectedFileError(reason)

        sec_rule = check_chunk_security(content)
        if sec_rule:
            self._record_audit("write_file", [rel_posix], f"BLOCKED_SECRET: {sec_rule}")
            raise ProtectedFileError(f"Secret pattern detected in write content ({sec_rule}); write blocked.")

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        if rel_posix not in self.files_written:
            self.files_written.append(rel_posix)
        self._record_audit("write_file", [rel_posix], f"Wrote {len(content.splitlines())} lines")
        return {"file_path": rel_posix, "lines": len(content.splitlines())}

    def apply_patch(self, rel_path: str, old_text: str, new_text: str) -> Dict[str, Any]:
        """Replace an exact snippet inside a single confined, non-protected file."""
        target = self._confine(rel_path)
        rel_posix = target.relative_to(self.workspace_root).as_posix()

        reason = check_protected_write(
            rel_posix,
            new_content=new_text,
            extra_globs=self.project_cfg.protected_paths,
            allow_protected=self.allow_protected_paths,
        )
        if reason:
            self._record_audit("apply_patch", [rel_posix], f"BLOCKED: {reason}")
            raise ProtectedFileError(reason)

        sec_rule = check_chunk_security(new_text)
        if sec_rule:
            self._record_audit("apply_patch", [rel_posix], f"BLOCKED_SECRET: {sec_rule}")
            raise ProtectedFileError(f"Secret pattern detected in patch ({sec_rule}); patch blocked.")

        if not target.exists():
            raise FileNotFoundError(f"File '{rel_posix}' does not exist in workspace.")
        existing = target.read_text(encoding="utf-8")
        if old_text in existing:
            updated = existing.replace(old_text, new_text, 1)
        else:
            # Fallback: allow exact single-block line match ignoring CRLF or trailing whitespace differences
            norm_existing = existing.replace("\r\n", "\n")
            existing_lines = norm_existing.splitlines()
            old_lines = [ln.rstrip() for ln in old_text.replace("\r\n", "\n").splitlines()]
            if not old_lines or not any(old_lines):
                raise ValueError(f"Target snippet not found in '{rel_posix}'.")
            stripped_existing = [ln.rstrip() for ln in existing_lines]
            win = len(old_lines)
            matches = [
                idx
                for idx in range(0, len(stripped_existing) - win + 1)
                if stripped_existing[idx : idx + win] == old_lines
            ]
            if len(matches) != 1:
                # Secondary fallback: single-unique match ignoring leading/internal whitespace differences
                ws_old = [" ".join(ln.split()) for ln in old_lines]
                non_empty = [ln for ln in ws_old if ln]
                if len(non_empty) >= 2 or (len(non_empty) == 1 and len(non_empty[0]) >= 16):
                    ws_existing = [" ".join(ln.split()) for ln in existing_lines]
                    ws_matches = [
                        idx
                        for idx in range(0, len(ws_existing) - win + 1)
                        if ws_existing[idx : idx + win] == ws_old
                    ]
                    if len(ws_matches) == 1:
                        matches = ws_matches
            if len(matches) != 1:
                raise ValueError(f"Target snippet not found in '{rel_posix}'.")
            hit_idx = matches[0]
            new_lines = new_text.replace("\r\n", "\n").splitlines()
            replaced_lines = existing_lines[:hit_idx] + new_lines + existing_lines[hit_idx + win :]
            updated = "\n".join(replaced_lines) + ("\n" if norm_existing.endswith("\n") else "")
        target.write_text(updated, encoding="utf-8")
        if rel_posix not in self.files_written:
            self.files_written.append(rel_posix)
        self._record_audit("apply_patch", [rel_posix], "Patched 1 occurrence")
        return {"file_path": rel_posix, "patched": True}

    def run_tests(self, timeout_seconds: int = DEFAULT_TEST_TIMEOUT_SECONDS) -> Dict[str, Any]:
        """
        Execute ONLY the exact test commands defined in projects.yaml (`shell=False`),
        using a sanitized test-only environment without .env secrets or production DB URLs.
        """
        commands = list(self.project_cfg.test_commands or ["pytest -q"])
        # Keep the virtualenv bin directory intact (do not resolve symlinks away from .venv/bin)
        venv_bin = str(Path(sys.executable).parent)
        base_path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
        clean_env: Dict[str, str] = {
            "PATH": f"{venv_bin}{os.pathsep}{base_path}" if venv_bin not in base_path else base_path,
            "HOME": str(self.workspace_root),
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "TESTING": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD", ""),
        }
        test_db_url = os.environ.get("CODING_AGENT_TEST_DATABASE_URL", "").strip()
        if test_db_url and "fixdesk_test" in test_db_url:
            clean_env["DATABASE_URL"] = test_db_url

        outputs: List[str] = []
        all_passed = True
        for cmd_str in commands:
            argv = shlex.split(cmd_str)
            if not argv:
                continue
            if argv[0] in ("python", "python3"):
                argv[0] = sys.executable
            elif argv[0] == "pytest":
                argv = [sys.executable, "-m", "pytest", *argv[1:]]
            try:
                res = subprocess.run(
                    argv,
                    cwd=str(self.workspace_root),
                    env=clean_env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                    shell=False,
                )
                combined = dual_redact_secrets((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()
                outputs.append(f"$ {cmd_str} (exit={res.returncode})\n{combined}")
                if res.returncode != 0:
                    all_passed = False
                    break
            except subprocess.TimeoutExpired:
                all_passed = False
                outputs.append(f"$ {cmd_str} timed out after {timeout_seconds}s")
                break
            except Exception as exc:
                all_passed = False
                outputs.append(f"$ {cmd_str} execution failed: {dual_redact_secrets(str(exc))}")
                break

        summary_output = dual_redact_secrets("\n\n".join(outputs))[-4000:]
        self._record_audit(
            "run_tests",
            [],
            f"{'PASSED' if all_passed else 'FAILED'} ({len(commands)} command(s))",
        )
        return {
            "passed": all_passed,
            "commands": commands,
            "output": summary_output,
        }

    def git_status(self) -> Dict[str, Any]:
        """Inspect modified and untracked files inside the isolated workspace."""
        res = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(self.workspace_root),
            capture_output=True,
            text=True,
            timeout=15,
        )
        lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
        files = [ln[3:].strip() for ln in lines]
        self._record_audit("git_status", files, f"{len(files)} changed file(s)")
        return {"dirty": bool(lines), "files": files, "raw": res.stdout.strip()}

    def _purge_test_caches(self) -> None:
        """Remove untracked pytest/python cache directories so git diffs stay clean."""
        for cache_name in (".pytest_cache", "__pycache__"):
            for found in self.workspace_root.rglob(cache_name):
                if found.is_dir() and ".git" not in found.parts:
                    shutil.rmtree(found, ignore_errors=True)

    def git_diff(self) -> Dict[str, Any]:
        """Return redacted diff text plus changed file and line counts against HEAD."""
        self._purge_test_caches()
        subprocess.run(["git", "add", "-N", "."], cwd=str(self.workspace_root), capture_output=True, timeout=15)
        diff_res = subprocess.run(
            ["git", "diff", "HEAD"],
            cwd=str(self.workspace_root),
            capture_output=True,
            text=True,
            timeout=15,
        )
        stat_res = subprocess.run(
            ["git", "diff", "--numstat", "HEAD"],
            cwd=str(self.workspace_root),
            capture_output=True,
            text=True,
            timeout=15,
        )
        changed_files: List[str] = []
        total_lines = 0
        for row in stat_res.stdout.splitlines():
            parts = row.split("\t")
            if len(parts) < 3:
                continue
            adds = int(parts[0]) if parts[0].isdigit() else 0
            dels = int(parts[1]) if parts[1].isdigit() else 0
            changed_files.append(parts[2].strip())
            total_lines += adds + dels

        redacted_diff = dual_redact_secrets(diff_res.stdout)[:12000]
        self._record_audit(
            "git_diff",
            changed_files,
            f"{len(changed_files)} file(s), {total_lines} line(s) changed",
        )
        return {
            "diff": redacted_diff,
            "changed_files": changed_files,
            "file_count": len(changed_files),
            "line_count": total_lines,
        }

    def check_diff_within_limits(self) -> Dict[str, Any]:
        """Compute diff stats and enforce configured max_files_changed & max_lines_changed."""
        stats = self.git_diff()
        for rel_file in stats["changed_files"]:
            reason = check_protected_write(
                rel_file,
                new_content=stats["diff"],
                extra_globs=self.project_cfg.protected_paths,
                allow_protected=self.allow_protected_paths,
            )
            if reason:
                raise ProtectedFileError(reason)
        enforce_change_limits(
            changed_files=stats["file_count"],
            changed_lines=stats["line_count"],
            max_files=self.project_cfg.max_files_changed,
            max_lines=self.project_cfg.max_lines_changed,
        )
        return stats

    def git_commit(self, message: str) -> Dict[str, Any]:
        """Commit staged workspace changes strictly on the `fix/*` branch."""
        branch_res = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(self.workspace_root),
            capture_output=True,
            text=True,
            timeout=10,
        )
        active_branch = branch_res.stdout.strip()
        if active_branch in PROTECTED_BRANCHES or not active_branch.startswith("fix/"):
            raise PermissionError(f"Refused: cannot commit to branch '{active_branch}'.")

        self.check_diff_within_limits()
        subprocess.run(["git", "add", "-A"], cwd=str(self.workspace_root), check=True, timeout=15)
        safe_msg = dual_redact_secrets(message or f"fix({self.ticket_id}): automated coding agent patch")[:200]
        commit_res = subprocess.run(
            [
                "git",
                "-c",
                "user.name=FixDesk Coding Agent",
                "-c",
                "user.email=fixdesk-bot@users.noreply.github.com",
                "commit",
                "-m",
                safe_msg,
            ],
            cwd=str(self.workspace_root),
            capture_output=True,
            text=True,
            timeout=15,
        )
        if commit_res.returncode != 0:
            raise RuntimeError(f"git commit failed: {dual_redact_secrets(commit_res.stderr)}")
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(self.workspace_root),
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        self._record_audit("git_commit", [], f"Committed {sha} on {active_branch}")
        return {"commit_sha": sha, "branch": active_branch, "message": safe_msg}

    def git_push(self) -> Dict[str, Any]:
        """Push ONLY the `fix/*` branch without force-push; skips remote when offline/unconfigured."""
        branch = self.workspace.branch_name
        if branch in PROTECTED_BRANCHES or not branch.startswith("fix/"):
            raise PermissionError(f"Refused: git_push allows only `fix/*` branches, got '{branch}'.")

        if not self.github_client.is_live_configured():
            self._record_audit("git_push", [], f"Skipped remote push in local recorder mode ({branch})")
            return {"pushed": False, "mode": "local_recorder", "branch": branch}

        token = self.github_client.token
        basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
        push_res = subprocess.run(
            [
                "git",
                "-c",
                f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}",
                "push",
                "origin",
                f"{branch}:{branch}",
            ],
            cwd=str(self.workspace_root),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if push_res.returncode != 0:
            err = dual_redact_secrets(push_res.stderr)
            raise RuntimeError(f"git push failed: {err}")

        self._record_audit("git_push", [], f"Pushed {branch} to origin")
        return {"pushed": True, "mode": "github_live", "branch": branch}

    def create_pr(
        self,
        *,
        title: str,
        body: str,
        draft: bool = False,
        labels: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Create a pull request targeting `base_branch` (never merges)."""
        pr = self.github_client.create_pull_request(
            head_branch=self.workspace.branch_name,
            base_branch=self.project_cfg.default_branch or "main",
            title=title,
            body=body,
            draft=draft,
            labels=labels,
        )
        self._record_audit(
            "create_pr",
            [],
            f"PR #{pr.get('pr_number')} ({'draft / tests failing' if draft else 'open'})",
            details={"pr_url": pr.get("pr_url"), "labels": pr.get("labels")},
        )
        return pr
