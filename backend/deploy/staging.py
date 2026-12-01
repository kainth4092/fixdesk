"""
Staging-Only CI Workflow Trigger for FixDesk
---------------------------------------------
Strictly enforces:
1. Only `environment="staging"` may ever be targeted; ANY production environment or workflow is forbidden.
2. Only runs AFTER explicit human UI approval (`approval_token` + `reviewer` or `admin` session + CSRF).
3. Defaults safely to `STAGING_DEPLOY_DRY_RUN=true` (prints & logs exact dispatch plan without network calls).
4. Never holds SSH keys, server passwords, or cloud deploy credentials; triggers GitHub `workflow_dispatch`
   using the repository's scoped env var reference (`cfg.github_token_env`).
5. Always attaches clear manual rollback steps in audit logs and channel replies.
"""

import logging
import os
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional

import httpx

from backend.coding_agent.policy import dual_redact_secrets
from backend.hardening import assert_agents_not_paused, retry_with_backoff
from project_init.config import ProjectConfig, get_project_config

logger = logging.getLogger("fixdesk_staging_deploy")

ALLOWED_DEPLOY_TARGET = "staging"
GITHUB_API_BASE = "https://api.github.com"


class ProductionDeployForbiddenError(PermissionError):
    """Raised whenever an environment other than 'staging' is requested."""


def is_dry_run_enabled() -> bool:
    """Return True unless STAGING_DEPLOY_DRY_RUN is explicitly set to 'false' or '0'."""
    val = os.environ.get("STAGING_DEPLOY_DRY_RUN", "true").strip().lower()
    return val not in ("false", "0", "no", "off")


def build_manual_rollback_instructions(
    github_repo: str,
    workflow_file: str,
    ref: str,
) -> str:
    """Generate human-readable manual rollback instructions for audit logs & channel replies."""
    repo = github_repo or "<owner/repo>"
    wf = workflow_file or "deploy-staging.yml"
    return (
        f"Manual rollback (staging only): 1) Check runs via `gh run list --repo {repo} --workflow {wf}` "
        f"or GitHub Actions -> '{wf}'; 2) Re-run the last healthy staging commit/tag on branch '{ref}' "
        f"or revert the merged PR in GitHub UI and approve the GitHub 'staging' environment gate."
    )


def validate_staging_request(
    *,
    environment: str,
    cfg: ProjectConfig,
    approval_token: str,
) -> None:
    """Fail closed unless explicit approval token exists and target is strictly staging."""
    clean_env = (environment or "").strip().lower()
    if clean_env != ALLOWED_DEPLOY_TARGET:
        raise ProductionDeployForbiddenError(
            f"Refused: FixDesk only permits deployment to '{ALLOWED_DEPLOY_TARGET}'. "
            f"Target '{environment}' is blocked (no production deploy path exists)."
        )
    if cfg.allowed_deploy_env != ALLOWED_DEPLOY_TARGET:
        raise PermissionError(
            f"Refused: repository '{cfg.name}' has allowed_deploy_env='{cfg.allowed_deploy_env}', not 'staging'."
        )
    if not (approval_token or "").strip():
        raise PermissionError("Refused: Human UI approval_token is required before staging dispatch.")


def trigger_staging_deploy(
    *,
    ticket_id: str,
    project_name: str,
    approved_by: str,
    approved_role: str,
    approval_token: str,
    environment: str = "staging",
    git_ref: Optional[str] = None,
    config_path: Optional[str] = None,
    dry_run_override: Optional[bool] = None,
    client_factory: Optional[Callable[[], httpx.Client]] = None,
) -> Dict[str, Any]:
    """
    Dispatch a GitHub Actions `workflow_dispatch` strictly for the `staging` environment.
    Honors Kill Switch, STAGING_DEPLOY_DRY_RUN=true default, timeouts, and retries.
    """
    assert_agents_not_paused()
    cfg = get_project_config(project_name or "fixdesk", config_path=config_path)
    validate_staging_request(environment=environment, cfg=cfg, approval_token=approval_token)

    target_ref = (git_ref or cfg.default_branch or "main").strip()
    workflow_file = (cfg.deploy_workflow or "deploy-staging.yml").strip()
    repo_slug = (cfg.github_repo or "").strip()
    dry_run = is_dry_run_enabled() if dry_run_override is None else bool(dry_run_override)
    rollback_note = build_manual_rollback_instructions(repo_slug, workflow_file, target_ref)
    dispatched_at = datetime.now(timezone.utc).isoformat()

    dispatch_payload = {
        "ref": target_ref,
        "inputs": {
            "environment": ALLOWED_DEPLOY_TARGET,
            "ticket_id": ticket_id,
            "approved_by": approved_by,
            "dry_run": "true" if dry_run else "false",
        },
    }

    if dry_run:
        summary = (
            f"DRY-RUN staging deploy prepared by {approved_by} ({approved_role}): "
            f"would POST workflow_dispatch to {repo_slug or cfg.name}/{workflow_file}@{target_ref} "
            f"(environment=staging)."
        )
        logger.info(summary, extra={"ticket_id": ticket_id, "project": cfg.name, "user": approved_by})
        return {
            "status": "dispatched_dry_run",
            "mode": "dry_run",
            "environment": ALLOWED_DEPLOY_TARGET,
            "project": cfg.name,
            "github_repo": repo_slug,
            "workflow": workflow_file,
            "ref": target_ref,
            "payload": dispatch_payload,
            "approved_by": approved_by,
            "approved_role": approved_role,
            "dispatched_at": dispatched_at,
            "rollback_instructions": rollback_note,
            "summary": summary,
        }

    token = cfg.get_scoped_github_token()
    if not token or not repo_slug or "/" not in repo_slug:
        raise RuntimeError(
            f"Live staging deploy requested (STAGING_DEPLOY_DRY_RUN=false), but repo '{cfg.name}' "
            f"is missing '{cfg.github_token_env}' in .env or 'github_repo' in projects.yaml."
        )

    dispatch_url = f"{GITHUB_API_BASE}/repos/{repo_slug}/actions/workflows/{workflow_file}/dispatches"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    own_client = client_factory() if client_factory else httpx.Client(timeout=15.0)
    try:
        resp = retry_with_backoff(
            lambda: own_client.post(dispatch_url, headers=headers, json=dispatch_payload),
            max_attempts=3,
            base_delay=0.3,
        )
        if resp.status_code not in (200, 201, 204):
            err = dual_redact_secrets(resp.text[:300])
            raise RuntimeError(f"GitHub workflow_dispatch failed (HTTP {resp.status_code}): {err}")

        summary = (
            f"Staging CI workflow '{workflow_file}' dispatched for {repo_slug}@{target_ref} "
            f"by {approved_by} ({approved_role})."
        )
        return {
            "status": "dispatched",
            "mode": "github_workflow_dispatch",
            "environment": ALLOWED_DEPLOY_TARGET,
            "project": cfg.name,
            "github_repo": repo_slug,
            "workflow": workflow_file,
            "ref": target_ref,
            "actions_url": f"https://github.com/{repo_slug}/actions/workflows/{workflow_file}",
            "payload": dispatch_payload,
            "approved_by": approved_by,
            "approved_role": approved_role,
            "dispatched_at": dispatched_at,
            "rollback_instructions": rollback_note,
            "summary": summary,
        }
    finally:
        if not client_factory:
            own_client.close()
