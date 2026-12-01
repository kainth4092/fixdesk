"""Safe Staging-Only CI Workflow Trigger Package (Zero Production Path)."""

from backend.deploy.staging import (
    ALLOWED_DEPLOY_TARGET,
    ProductionDeployForbiddenError,
    build_manual_rollback_instructions,
    is_dry_run_enabled,
    trigger_staging_deploy,
)

__all__ = [
    "ALLOWED_DEPLOY_TARGET",
    "ProductionDeployForbiddenError",
    "build_manual_rollback_instructions",
    "is_dry_run_enabled",
    "trigger_staging_deploy",
]
