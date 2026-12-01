# FixDesk Roadmap & Honest Limits (`ROADMAP.md`)

## Implemented Through Phase 5
- **Phase 1**: Project-aware Codebase RAG (`code_rag` HNSW + keyword hybrid retrieval, secret exclusion, MCP read-only code tools, `05 Projects` UI) + Hybrid GCP optional adapters.
- **Phase 2**: Multi-channel intake (`Telegram`, `Slack`, `Email`, `Simulated`/`Webhook`), structured classification + low-confidence triage, specialist LangGraph agents, and thread grouping.
- **Phase 3**: Autonomous Coding Agent on isolated `fix/*` worktrees, test-first bug reproduction with `<= 2` retries, allowlisted tools, daily budget stop, and PR creation (never touching `main`).
- **Phase 4**: Operator auth (`scrypt` + `httpOnly` cookie + CSRF + login rate limit), Playwright + Axe visual verification & backend API before/after checks, local git-ignored screenshot storage, and 60s GitHub PR merge polling + signed webhook.
- **Phase 5**: Microsoft Teams adapter (M365 Agents SDK JWT/HMAC + allowlists, disabled by default), staging-only CI `workflow_dispatch` trigger (`STAGING_DEPLOY_DRY_RUN=true` default, zero production path), multi-repo isolation (`projects.yaml` env-var token refs + channel/keyword routing + ambiguity prompt), RBAC (`viewer` / `reviewer` / `admin`), operational hardening (redacted JSON logs, `/healthz` + `/readyz`, backoff + Gemini 429 handling, DLQ, UI Kill Switch, replay protection, daily USD cost cap), `SECURITY.md`, dependency/secret audits, and Docker health checks / cloud reference docs.

---

## Honest Current Limits
1. **Microsoft Teams Requires IT Tenant Approval**: Cannot be tested end-to-end against live Microsoft 365 without Entra ID App Registration, Azure Bot resource, Teams Admin Center custom app upload, and a public HTTPS URL.
2. **Coding Agent & Playwright Verification Stay on Laptop / Ephemeral Runners**: Free-tier `< 1 GB` RAM VMs (such as EC2 `t3.micro`) lack enough memory for concurrent Chromium + isolated Node/FastAPI test servers and will OOM if Playwright runs there.
3. **Auth User Store Uses `.env` Scrypt Hashes**: Designed for small teams / personal operation (`ADMIN_*`, `REVIEWER_*`, `VIEWER_*`, or `FIXDESK_USERS_JSON`). Larger organizations should swap in OIDC / SSO (Entra ID, Google Identity, or Auth0) in front of `OperatorSession`.
4. **In-Memory Checkpointer (`MemorySaver`) for LangGraph Pause/Resume**: Multi-worker or multi-replica deployments should swap `MemorySaver` for PostgreSQL-backed LangGraph checkpointing (`langgraph-checkpoint-postgres`).
5. **Multi-Repo Token Isolation Assumes Dedicated Env Vars**: To isolate two live GitHub repos cleanly, create separate fine-grained PATs in GitHub and point each repo's `github_token_env` in `projects.yaml` to its own env var name.

---

## Practical Next Steps (If Scaling Further)
1. **Persistent LangGraph Checkpoints (`PostgresSaver`)** so interrupted HITL workflows survive backend restarts across multiple workers.
2. **Enterprise OIDC / SSO (`Auth` Provider Swap)** mapping Entra ID / Okta groups directly to `viewer`, `reviewer`, and `admin` roles.
3. **Ephemeral CI Worker Pool** running Coding Agent + Playwright verification inside isolated disposable containers (`>= 4 GB` RAM) rather than the developer laptop.
4. **Live M365 Tenant Onboarding** following `docs/TEAMS_SETUP.md` once IT approves the Azure Bot + Teams app manifest.
5. **OpenTelemetry + Prometheus Export** wiring FixDesk's structured JSON logs, budget counters, and DLQ depth to Grafana / Cloud Monitoring.
