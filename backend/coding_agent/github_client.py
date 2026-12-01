"""
GitHub Pull Request Client & Fine-Grained Token Scope Verifier
-------------------------------------------------------------
Strictly scopes operations to ONE configured practice repository:
- Verifies token has zero admin permissions and accesses ONLY the single practice repo.
- Never merges, never pushes to `main`, never force-pushes.
- Uses an isolated offline local PR record when live GitHub credentials are absent/disabled.
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx

from backend.coding_agent.policy import dual_redact_secrets

logger = logging.getLogger("coding_agent_github")

GITHUB_API_BASE = "https://api.github.com"


class TokenScopeError(PermissionError):
    """Raised when GITHUB_TOKEN has admin rights, wrong repo access, or overly broad scope."""


def verify_github_token_scope(
    token: str,
    practice_repo: str,
    client_factory: Optional[Callable[[], httpx.Client]] = None,
) -> Dict[str, Any]:
    """
    Verify at startup / preflight that GITHUB_TOKEN is valid for ONLY `practice_repo` (the single allowed repo)
    and has no admin / merge-all privileges.
    """
    tok = (token or "").strip()
    repo_slug = (practice_repo or "").strip()
    if not tok or not repo_slug or "/" not in repo_slug:
        raise TokenScopeError("GITHUB_TOKEN and allowed repo slug ('owner/repo') must both be set.")

    headers = {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    own_client = client_factory() if client_factory else httpx.Client(timeout=15.0)
    try:
        repo_resp = own_client.get(f"{GITHUB_API_BASE}/repos/{repo_slug}", headers=headers)
        if repo_resp.status_code != 200:
            raise TokenScopeError(
                f"GITHUB_TOKEN cannot access allowed repository '{repo_slug}' (HTTP {repo_resp.status_code})."
            )
        repo_data = repo_resp.json() or {}
        perms = repo_data.get("permissions") or {}
        default_branch = str(repo_data.get("default_branch") or "main")

        # Classic PATs return non-empty X-OAuth-Scopes; reject broad classic scopes.
        oauth_scopes = (repo_resp.headers.get("x-oauth-scopes") or "").strip()
        if oauth_scopes:
            raise TokenScopeError(
                f"Refused: GITHUB_TOKEN is a classic token (scopes: {oauth_scopes}). "
                "Use a fine-grained PAT scoped ONLY to this single allowed repository."
            )

        if perms.get("push") is False:
            raise TokenScopeError(
                "Refused: GITHUB_TOKEN lacks write (`push`) permission on the allowed repository."
            )

        # On GitHub, `permissions.admin` reflects the user account's role, even for a fine-grained PAT.
        # Verify true token-level Administration=No access via `/branches/{branch}/protection` (403 = blocked).
        prot_resp = own_client.get(
            f"{GITHUB_API_BASE}/repos/{repo_slug}/branches/{default_branch}/protection",
            headers=headers,
        )
        is_fine_grained = tok.startswith("github_pat_")
        if prot_resp.status_code == 200:
            raise TokenScopeError(
                "Refused: GITHUB_TOKEN has admin/branch-protection access. "
                "Create a fine-grained token with Administration: No access."
            )
        if prot_resp.status_code != 403 and (perms.get("admin") is True or perms.get("maintain") is True):
            raise TokenScopeError(
                "Refused: GITHUB_TOKEN has admin/maintain permissions. "
                "Create a fine-grained token with ONLY Contents: Read/Write and Pull requests: Read/Write."
            )
        if is_fine_grained and prot_resp.status_code == 403:
            pass  # Confirmed fine-grained token has Administration: No access

        # Ensure the token does not hold token-level metadata/write access to other repositories.
        list_resp = own_client.get(
            f"{GITHUB_API_BASE}/user/repos",
            params={"per_page": 10},
            headers=headers,
        )
        if list_resp.status_code == 200:
            repos = list_resp.json() or []
            full_names = [str(r.get("full_name") or "").lower() for r in repos if isinstance(r, dict)]
            other_repos = [name for name in full_names if name and name != repo_slug.lower()]
            for other_repo in other_repos[:5]:
                collab_resp = own_client.get(
                    f"{GITHUB_API_BASE}/repos/{other_repo}/collaborators",
                    headers=headers,
                )
                # GitHub returns 403 on /collaborators for public repos NOT included in a fine-grained PAT.
                if collab_resp.status_code != 403:
                    raise TokenScopeError(
                        "Refused: GITHUB_TOKEN has access to multiple repositories. "
                        "Scope the fine-grained PAT strictly to this single allowed repository."
                    )

        return {
            "ok": True,
            "repo": repo_slug,
            "fine_grained": is_fine_grained,
            "administration_blocked": prot_resp.status_code == 403,
            "permissions": {k: bool(v) for k, v in perms.items()},
        }
    finally:
        if not client_factory:
            own_client.close()


class GitHubPrClient:
    """Pull-request-only client (zero merge/admin methods) with offline local recorder mode."""

    def __init__(
        self,
        token: Optional[str] = None,
        practice_repo: Optional[str] = None,
        offline_store_path: Optional[Path] = None,
        client_factory: Optional[Callable[[], httpx.Client]] = None,
    ) -> None:
        raw_tok = token if token is not None else os.environ.get("GITHUB_TOKEN", "")
        self.token = "" if raw_tok.strip().startswith(("your_", "placeholder_")) else raw_tok.strip()
        env_repo = os.environ.get("GITHUB_ALLOWED_REPO", "") or os.environ.get("GITHUB_PRACTICE_REPO", "")
        self.practice_repo = (
            practice_repo if practice_repo is not None else env_repo
        ).strip()
        self.offline_store_path = offline_store_path
        self.client_factory = client_factory

    def is_live_configured(self) -> bool:
        return bool(self.token and self.practice_repo and "/" in self.practice_repo)

    def verify_scope(self) -> Dict[str, Any]:
        if not self.is_live_configured():
            return {"ok": True, "mode": "local_recorder", "repo": self.practice_repo}
        return verify_github_token_scope(
            token=self.token,
            practice_repo=self.practice_repo,
            client_factory=self.client_factory,
        )

    def create_pull_request(
        self,
        *,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
        draft: bool = False,
        labels: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Open a pull request targeting `base_branch` from `head_branch`.
        Never touches `main` directly and never merges.
        """
        if not head_branch.startswith("fix/"):
            raise ValueError(f"Refused: PR head branch must start with 'fix/', got '{head_branch}'.")
        if head_branch in ("main", "master"):
            raise ValueError("Refused: cannot open PR from main/master.")

        safe_title = dual_redact_secrets(title)[:240]
        safe_body = dual_redact_secrets(body)
        safe_labels = [dual_redact_secrets(lbl) for lbl in (labels or []) if lbl]

        if not self.is_live_configured():
            pr_number = abs(hash((head_branch, datetime.now(timezone.utc).isoformat()))) % 9000 + 100
            repo_label = self.practice_repo or "local/practice-repo"
            record = {
                "mode": "local_recorder",
                "pr_number": pr_number,
                "pr_url": f"local-pr://{repo_label}/pull/{pr_number}",
                "head_branch": head_branch,
                "base_branch": base_branch,
                "title": safe_title,
                "body": safe_body,
                "draft": bool(draft),
                "labels": safe_labels,
                "merged": False,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            if self.offline_store_path:
                self.offline_store_path.parent.mkdir(parents=True, exist_ok=True)
                self.offline_store_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
            return record

        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        own_client = self.client_factory() if self.client_factory else httpx.Client(timeout=20.0)
        try:
            resp = own_client.post(
                f"{GITHUB_API_BASE}/repos/{self.practice_repo}/pulls",
                headers=headers,
                json={
                    "title": safe_title,
                    "head": head_branch,
                    "base": base_branch,
                    "body": safe_body,
                    "draft": bool(draft),
                },
            )
            if resp.status_code not in (200, 201):
                err = dual_redact_secrets(resp.text[:300])
                raise RuntimeError(f"GitHub create PR failed (HTTP {resp.status_code}): {err}")
            data = resp.json() or {}
            pr_num = data.get("number")
            pr_url = str(data.get("html_url") or "")

            if safe_labels and pr_num:
                try:
                    own_client.post(
                        f"{GITHUB_API_BASE}/repos/{self.practice_repo}/issues/{pr_num}/labels",
                        headers=headers,
                        json={"labels": safe_labels},
                    )
                except Exception as exc:
                    logger.warning(f"Could not attach labels to PR #{pr_num}: {dual_redact_secrets(str(exc))}")

            return {
                "mode": "github_live",
                "pr_number": pr_num,
                "pr_url": pr_url,
                "head_branch": head_branch,
                "base_branch": base_branch,
                "title": safe_title,
                "body": safe_body,
                "draft": bool(draft),
                "labels": safe_labels,
                "merged": False,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        finally:
            if not self.client_factory:
                own_client.close()
