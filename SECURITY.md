# FixDesk Security Architecture & Threat Model (`SECURITY.md`)

FixDesk is designed with defense-in-depth for autonomous code/data triage and human-in-the-loop operations. Every threat below maps directly to concrete code controls and automated offline tests.

---

## 1. Threat Model & Verification Matrix

| Threat | Mitigation & Code Controls | Automated Test Proof |
| :--- | :--- | :--- |
| **1. Prompt Injection** | Untrusted messages, code snippets, and PR bodies are wrapped in `<untrusted_message>` / `<untrusted_data>` tags (`backend/coding_agent/policy.py::wrap_untrusted_text`). Inbound channel messages pass through `detect_untrusted_injection` (`backend/support/security.py`) which flags instruction overrides, destructive SQL DDL, secret extraction, and channel approval commands into `is_flagged=True` without agent execution. Structured queries run strictly via `sales_readonly`. | `tests/test_support_channels.py::test_prompt_injection_drops_nothing_and_flags_ticket`, `tests/test_support_channels.py::test_approval_cannot_be_triggered_from_channel_message`, `tests/test_phase4_hitl.py::test_channels_cannot_approve_and_rejection_reason_required` |
| **2. Secret Leakage** | `.env*` files are git-ignored; `project_init/security.py` skips secret/credential files & high-entropy blobs before indexing; `dual_redact_secrets`, `sanitize_channel_reply`, and `JsonRedactingFormatter` (`backend/hardening.py`) scrub tokens, API keys, and DB URLs from logs, UI, PRs, DLQ entries, and thread replies. `projects.yaml` accepts env var **names** only (`validate_token_env_reference`), test runners strip secrets (`TESTING=1`), and `scripts/secret_scan.py` audits tracked files + git history. | `tests/test_project_init.py`, `tests/test_coding_agent.py`, `tests/test_support_channels.py::test_reply_routing_across_lifecycle_and_sanitization`, `tests/test_phase5_prod.py::test_hardening_logs_readiness_dlq_killswitch_budget_and_backoff`, `scripts/secret_scan.py` |
| **3. Token Over-Permission & RBAC Bypass** | `verify_github_token_scope` (`backend/coding_agent/github_client.py`) rejects classic OAuth tokens, admin/branch-protection access, and multi-repo tokens. Each repo reads only its scoped `github_token_env`. Web UI enforces `scrypt:` hashes + `httpOnly` HMAC cookies + `X-CSRF-Token` + sliding-window login/API rate limiting + strict `viewer` / `reviewer` / `admin` RBAC (`require_role` in `backend/auth.py`). Teams validates RS256 JWKS JWTs (`aud`/`iss`/`tid`/`exp`) + fail-closed allowlists. | `tests/test_coding_agent.py`, `tests/test_phase4_hitl.py::test_auth_login_rate_limit_csrf_and_readonly_access`, `tests/test_phase5_prod.py::test_teams_disabled_when_unconfigured_and_jwt_hmac_verified`, `tests/test_phase5_prod.py::test_rbac_roles_csrf_and_api_rate_limiting` |
| **4. Malicious PR Content & Unsafe Deployments** | Coding Agent executes strictly inside ephemeral isolated git worktrees/clones on `fix/*` branches (never `main`/`master`), refuses dirty checkouts, blocks `.env*`/workflows/lockfiles/auth/security/destructive migrations (`check_protected_write`), caps changes (`max_files_changed=4`, `max_lines_changed=120`), requires test-first + Playwright/Axe/API verification before `fix_ready`, defaults `AUTO_MERGE_ON_APPROVAL=false`, and blocks all production deploy paths (`ProductionDeployForbiddenError`, `STAGING_DEPLOY_DRY_RUN=true`). | `tests/test_coding_agent.py`, `tests/test_phase4_hitl.py`, `tests/test_phase5_prod.py::test_staging_deploy_requires_approval_dry_run_default_and_blocks_production` |
| **5. Replay of Webhooks** | GitHub webhooks require constant-time `X-Hub-Signature-256` HMAC (`verify_github_webhook_signature`); Teams requires Entra RS256 Bearer JWT or Outgoing Webhook HMAC (`verify_teams_hmac_signature`). `check_and_record_webhook_delivery` (`backend/hardening.py`) enforces `<= 300s` timestamp freshness and atomic `(source, delivery_id)` uniqueness in `webhook_deliveries`, returning `409 Conflict` on replayed IDs. | `tests/test_phase4_hitl.py::test_github_webhook_signature_and_pr_poller_transitions`, `tests/test_phase5_prod.py::test_teams_disabled_when_unconfigured_and_jwt_hmac_verified`, `tests/test_phase5_prod.py::test_hardening_logs_readiness_dlq_killswitch_budget_and_backoff` |
| **6. Path Traversal & Cross-Repo Escape** | `resolve_safe_path` (`project_init/config.py`) resolves symlinks via `os.path.realpath` and rejects `..` or outside-root escapes. Evidence downloads (`backend/verification/storage.py::resolve_evidence_file`) restrict paths strictly inside `VERIFICATION_STORAGE_DIR/<ticket_id>/`. Multi-repo `allowed_channels`, `allowed_senders`, and `target_project` queries enforce strict repo isolation. | `tests/test_project_init.py`, `tests/test_coding_agent.py`, `tests/test_phase4_hitl.py`, `tests/test_phase5_prod.py::test_multi_repo_routing_ambiguity_and_isolation` |
| **7. Dependency & Supply-Chain Risks** | Dependency lockfiles are protected from autonomous edits (`check_protected_write`). Containers run as non-root (`appuser` / `nextjs`). Security audits run via `npm audit` (resolved `cross-spawn` finding -> `0 vulnerabilities`) and `pip-audit` (`No known vulnerabilities found` in `backend/requirements.txt`). | `cd frontend && npm audit` (`0 vulnerabilities`), `.venv/bin/python3 -m pip_audit -r backend/requirements.txt` (`No known vulnerabilities found`), `tests/test_coding_agent.py` |

---

## 2. Operational Controls Summary

- **Kill Switch (`POST /ops/kill-switch`, Admin + CSRF)**: Immediately halts Coding Agent runs, Playwright/API verification, Staging CI dispatch, and `/chat` queries (`503 Service Unavailable`) while keeping `/healthz`, `/readyz`, and resume controls operational.
- **No Production Deploy Path**: `validate_allowed_deploy_env` and `validate_staging_request` forbid `"prod"` / `"production"` / `"live"` across YAML parsing, LangGraph `deploy_agent_node`, REST APIs, and CI `workflow_dispatch`.
- **Daily Cost & Token Safety (`backend/cloud/budget.py`)**: Enforces `AI_DAILY_REQUEST_LIMIT`, `AI_DAILY_TOKEN_LIMIT`, and `AI_DAILY_COST_LIMIT_USD` before LLM/embedding execution.

---

## 3. Audit Verification Record

- **Secret Scan (`scripts/secret_scan.py`)**: `0` real secrets in tracked working-tree files or recent commit history.
- **Frontend Audit (`npm audit`)**: `0` vulnerabilities after running `npm audit fix`.
- **Backend Audit (`pip_audit -r backend/requirements.txt`)**: `No known vulnerabilities found`.
