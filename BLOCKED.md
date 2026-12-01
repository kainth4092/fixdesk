# System Readiness & Billing-Gated / Blocked Items (`BLOCKED.md`)

## Core Platform Status: Operational in BigQuery Sandbox Hybrid Mode

- **BigQuery Sandbox (`STORAGE_BACKEND=gcp`, `GCP_PROJECT_ID=project-6b8df428-60c1-4215-b71`)**: Live and verified (`46,105` rows loaded via Parquet batch jobs, read-only SQL queries verified in `01 Analysis` Evidence panel, Support Desk Sandbox preview + approval verified via `CREATE OR REPLACE TABLE ... AS SELECT` CTAS fallback).
- **Local Components**: FastAPI backend (`:8000`), Next.js frontend (`:3000`), PostgreSQL + `pgvector` (`support_tickets`, `audit_log`, `conversations`, `code_rag`), local PySpark ETL, `FILE_STORE_BACKEND=local`, `VECTOR_BACKEND=local`, `LLM_BACKEND=local` (`gemini_api`), and `EMBEDDING_BACKEND=local` (`gemini_api`).

---

## Services & Features Blocked by No-Billing GCP Project (`project-6b8df428-60c1-4215-b71`)

Because `project-6b8df428-60c1-4215-b71` has **no billing account enabled**, the following GCP features require billing and are **not enabled or used** in this configuration:

1. **BigQuery DML (`INSERT`, `UPDATE`, `DELETE`, `MERGE`) and Streaming Inserts (`insert_rows_json`)**
   - **Why blocked**: BigQuery Sandbox (free tier without billing) rejects DML statements and streaming inserts.
   - **Current handling**: Fixdesk automatically uses Parquet/JSON batch load jobs (`load_table_from_file`, `load_table_from_json`, `copy_table`) for pipeline loads/metadata and falls back gracefully to `CREATE OR REPLACE TABLE ... AS SELECT` (CTAS) for Support Desk sandbox preview and `apply_fix`, displaying a clear Sandbox fallback notice in the UI.
2. **Cloud Storage (`GCS_BUCKET` / `FILE_STORE_BACKEND=gcp`)**
   - **Why blocked**: Creating and writing to GCS buckets requires an active Cloud Billing account on the project.
   - **Current handling**: Kept `FILE_STORE_BACKEND=local` (`LocalFileStore` under `./data` and `./docs`).
3. **Vertex AI Gemini & Embeddings (`LLM_BACKEND=vertexai`, `EMBEDDING_BACKEND=vertexai`) & Vertex RAG Engine (`DOCUMENT_RAG_BACKEND=vertex_rag_engine`)**
   - **Why blocked**: Enabling `aiplatform.googleapis.com` and calling Vertex AI endpoints requires a billing-linked GCP project.
   - **Current handling**: Kept `LLM_BACKEND=local` and `EMBEDDING_BACKEND=local`, routing via free-tier Gemini Developer API (`GOOGLE_API_KEY`) instead of Vertex AI.
4. **BigQuery Vector Search (`VECTOR_BACKEND=gcp` / `fixdesk_vectors`)**
   - **Why blocked**: Kept local per no-billing Sandbox scope (and large-scale vector index management / optional Vertex embedding pipelines target paid billing tiers).
   - **Current handling**: Kept `VECTOR_BACKEND=local` (`PgVectorStore` on local PostgreSQL `pgvector`).
5. **Cloud Compute / Managed Infra (Secret Manager, Dataproc, Cloud Run, GCE VMs, Cloud SQL)**
   - **Why blocked**: All require GCP billing and are excluded by Fixdesk's laptop-runtime hybrid design.

### 2. Live External Support Channels (Unconfigured `.env` Credentials)

Real channel listeners are implemented and ready to start automatically with the backend (or via `make channels`), **but cannot connect to live external services yet because credentials are not configured in `.env`**:

| Channel | Current UI Status | Missing `.env` Credentials / Action Needed | Setup Guide |
| :--- | :--- | :--- | :--- |
| **Telegram (Primary Live)** | `Not configured` | Set `TELEGRAM_BOT_TOKEN` (from `@BotFather`) and `TELEGRAM_ALLOWED_USERS` (numeric user ID or `@username`) in `.env` | [docs/CHANNELS_SETUP.md](docs/CHANNELS_SETUP.md#telegram) |
| **Email (IMAP/SMTP)** | `Not configured` | Set `IMAP_HOST`, `IMAP_USER`, `IMAP_APP_PASSWORD` (Gmail App Password), `SMTP_HOST`, `SMTP_PORT`, and `EMAIL_ALLOWED_SENDERS` in `.env` | [docs/CHANNELS_SETUP.md](docs/CHANNELS_SETUP.md) |
| **Slack (Socket Mode)** | `Not configured` | Set `SLACK_BOT_TOKEN` (`xoxb-...`), `SLACK_APP_TOKEN` (`xapp-...`), and `SLACK_ALLOWED_CHANNELS` in `.env` | [docs/CHANNELS_SETUP.md](docs/CHANNELS_SETUP.md) |
| **Microsoft Teams** | `Not configured` (Disabled by default) | Microsoft 365 Agents SDK adapter implemented (`backend/support/channels/teams.py`); disabled (`503`) until IT/M365 admin provisions Entra App + Azure Bot (`TEAMS_APP_ID`, `TEAMS_APP_SECRET`, `TEAMS_TENANT_ID`, `TEAMS_ALLOWED_*`) and public HTTPS endpoint (`/api/teams/messages`) | [docs/TEAMS_SETUP.md](docs/TEAMS_SETUP.md) |

---

## Optional Gemini API Key Note

- `.env` already contains an active `GOOGLE_API_KEY` configured with `LLM_MODEL=gemini-3.5-flash-lite` and `EMBEDDING_MODEL=gemini-embedding-2`.
- Keep `.env` strictly untracked (ignored by `.gitignore`) so credentials are never committed to Git.

---

### 3. Live GCP Verification (ADC, `GCP_PROJECT_ID`, `GCS_BUCKET`, and Billing Not Configured)
- **What is blocked**: Neither `gcloud` CLI nor `~/.config/gcloud/application_default_credentials.json` is present in this environment, and `GCP_PROJECT_ID` / `GCS_BUCKET` are unset in `.env`. As a result, live calls to Cloud Storage, BigQuery, BigQuery Vector Search, and Vertex AI Gemini could not be executed here.
- **What still works & is verified**: All GCP adapters (`backend/cloud/auth.py`, `backend/cloud/budget.py`, `backend/cloud/gcp_storage.py`, `backend/cloud/gcp_bigquery.py`, `backend/cloud/gcp_ai.py`, `backend/cloud/gcp_vector.py`), `google-cloud-bigquery==3.47.0`, `google-cloud-storage==3.17.2`, `google-genai==3.6.1`, `langchain-google-genai==4.5.1`, `google-auth==2.62.2`, contract tests, SQL/cost safety tests, privacy guard tests, and print-only setup/inventory scripts are implemented and verified offline.
- **Exact commands for user to unblock live GCP mode**:
  ```bash
  # 1. Authenticate via ADC (never download service-account JSON key files)
  gcloud auth login
  gcloud config set project YOUR_GCP_PROJECT_ID
  gcloud auth application-default login
  gcloud auth application-default set-quota-project YOUR_GCP_PROJECT_ID

  # 2. Generate & run provisioning commands (reviews APIs, US bucket, and BigQuery datasets)
  .venv/bin/python scripts/gcp_setup.py --project-id YOUR_GCP_PROJECT_ID --bucket YOUR_UNIQUE_BUCKET

  # 3. Set GCP_PROJECT_ID, GCS_BUCKET, and *_BACKEND=gcp in .env, then verify read-only inventory
  .venv/bin/python scripts/gcp_inventory.py
  ```
  See [scripts/gcp_setup.md](scripts/gcp_setup.md), [COST_NOTES.md](COST_NOTES.md), and [CLEANUP.md](CLEANUP.md).

---

### 4. Phase 3 Live GitHub PR Verification (`GITHUB_TOKEN` Not Configured in `.env`)
- **What is blocked**: `GITHUB_TOKEN` is unset in `.env`, so pushing a live `fix/*` branch and creating a real PR on `kainth4092/fixdesk` was verified offline using a local bare git remote + offline local PR recorder + `httpx.MockTransport` instead of live `api.github.com`.
- **What still works & is verified**: Full Phase 3 LangGraph workflow (`tests/test_coding_agent.py`), isolated git worktree creation & cleanup, clean shared checkout enforcement, path traversal & symlink blocks, protected file blocks, change limits, test-first baseline fail -> pass, 2-retry `"tests failing"` draft PR labeling, daily AI budget stop (`budget.py`), fine-grained token scope validation, secret redaction, prompt-injection defense, and Web UI trace/PR rendering.
- **`fixdesk` Allowed Repo Setup (What You Must Do to Go Live on GitHub):**
  1. `projects.yaml` already configures `fixdesk` as your single allowed repo (`is_practice_repo: true`, `allowed_repo: true`, `github_repo: "kainth4092/fixdesk"`).
  2. In GitHub -> **Settings -> Developer settings -> Personal access tokens -> Fine-grained tokens**, create a token scoped **ONLY to `kainth4092/fixdesk`** with **Contents: Read and write** and **Pull requests: Read and write** (NO Administration permissions).
  3. Add `GITHUB_TOKEN=<your_token>` and `GITHUB_ALLOWED_REPO=kainth4092/fixdesk` (or `GITHUB_PRACTICE_REPO=kainth4092/fixdesk`) to your laptop `.env`.
  4. Ensure your local `fixdesk` working tree has **no uncommitted changes** (`git status` clean) before sending a ticket.

---

### 5. Phase 4 Operator Password & Optional EC2 Webhook Secret
- **Local Operator Login (`ADMIN_PASSWORD_HASH`, `SESSION_SECRET`)**: Auth hashing, cookies, CSRF, rate limiting, Playwright/API verification, PR polling, and optional webhooks are 100% implemented and verified offline (`tests/test_phase4_hitl.py` & `frontend/tests/phase4_hitl.spec.mjs`). Before logging into the Web UI locally (or on EC2), run once to set your password cleanly in `.env`:
  ```bash
  .venv/bin/python3 -m backend.auth --set-password --username admin
  ```
- **Optional Inbound GitHub Webhook (`GITHUB_WEBHOOK_SECRET`)**: Your laptop has no public inbound URL, so PR merge/close detection runs cleanly via 60s outbound GitHub API polling (`PR_POLL_INTERVAL_SECONDS=60`). `/webhooks/github` remains intentionally disabled (`503`) unless you configure `GITHUB_WEBHOOK_SECRET` in an environment with a public HTTPS URL (such as EC2 behind TLS).

---

### 6. Phase 5 Items Blocked / Gated by External Admin Access or Cloud-Free Policy
1. **Live Microsoft Teams End-to-End Tenant Delivery (`TEAMS_APP_ID`, `TEAMS_APP_SECRET`, Public HTTPS Endpoint)**:
   - **What cannot be tested live**: Real Microsoft Teams chat -> Azure Bot Connector -> Entra ID JWKS fetch -> `/api/teams/messages` delivery and live Microsoft Entra OAuth2 reply calls require a company Microsoft 365 / Azure tenant administrator to approve the Azure Bot app registration, upload the custom Teams manifest, and configure a public HTTPS URL.
   - **What is built & verified offline**: Full `TeamsAdapter` (`JWT` RS256 verification + `tid`/`aud`/`iss` checks, Outgoing Webhook `HMAC` verification, `<at>` mention stripping, fail-closed allowlists, replay protection, outbound reply payload, disabled `503` default) verified in `tests/test_phase5_prod.py` using ephemeral RSA keys and `httpx.MockTransport`. See [docs/TEAMS_SETUP.md](docs/TEAMS_SETUP.md).
2. **Live GitHub Actions Staging Workflow Dispatch (`STAGING_DEPLOY_DRY_RUN=true`)**:
   - **What is dry-run by default**: FixDesk defaults `STAGING_DEPLOY_DRY_RUN=true` so staging deploy approvals print and log the exact `workflow_dispatch` payload (`environment: "staging"`) without mutating GitHub Actions runs on your personal repo. Sample CI workflow lives solely in [docs/examples/github-actions-staging.yml](docs/examples/github-actions-staging.yml).
   - **Live test note**: Non-dry-run `workflow_dispatch` HTTP call structure is verified offline via `httpx.MockTransport` in `tests/test_phase5_prod.py`.
3. **Cloud Deployments & Extra Repos (`docs/DEPLOY_GCP.md`, `docs/DEPLOY_AWS.md`)**:
   - Built & verified strictly on the laptop (`fixdesk_test` DB + isolated fixture git repos in `tmp_path`); no cloud deployments or paid API calls were executed.
