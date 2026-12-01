# Fixdesk — Complete User & Operator Guide (USAGE.md)

The **Fixdesk** is an enterprise-grade autonomous analyst workbench powered by FastAPI, LangGraph, Model Context Protocol (MCP), PySpark, and PostgreSQL 16 with `pgvector`, paired with a Next.js App Router frontend.

The platform is completely **data-agnostic**: you can provide **ANY CSV** dataset and any policy or procedure documents (`.md`, `.txt`, `.pdf`). The assistant will automatically discover the schema, clean the dataset with PySpark, build semantic vector indexes, and allow you to ask natural language questions across structured data, policy documents, or both.

---

## 1. Quick Start: Uploading New Data & Running the Project

You can upload your data and documents through the **Web UI** or directly via the **Command Line**.

### Option A: Upload & Ingest via the Web UI (Recommended)
1. Open the workbench in your browser at **[http://localhost:3000](http://localhost:3000)**.
2. In the First-Run Onboarding screen (or by clicking the **"Add Data"** button in the top navigation bar):
   - **Upload CSV**: Click or drag your `.csv` dataset file into the Dataset box and click **"Upload CSV"**.
   - **Upload Docs**: Click or drag your `.md`, `.txt`, or `.pdf` policy files into the Documents box and click **"Upload Docs"**.
3. Click **"Run PySpark Pipeline & Ingestion"**.
   - The PySpark pipeline will automatically profile the columns, clean nulls/duplicates, create the PostgreSQL table, and index vector embeddings.
4. The workbench will transition immediately to the active analysis screen with dynamic starter investigation questions.

---

### Option B: Upload & Ingest via Command Line
1. **Stage your CSV**: Place your CSV file in the `data/` directory:
   ```bash
   cp /path/to/your_dataset.csv data/
   ```
2. **Stage your Documents**: Place your policy or guidelines documents (`.md`, `.txt`, or `.pdf`) in the `docs/` directory:
   ```bash
   cp /path/to/your_policies/*.md docs/
   ```
3. **Execute the Universal Pipelines**:
   ```bash
   # 1. Run the PySpark Universal Data Cleaning Pipeline
   .venv/bin/python pipelines/clean_sales.py

   # 2. Run the Multi-Format Document Ingestion Pipeline
   .venv/bin/python pipelines/ingest_docs.py
   ```

---

## 2. Resetting the Project to a Clean Slate

To wipe all data, reset all database tables, and start fresh with zero records:

```bash
# 1. Stop and remove Docker containers and volumes
docker compose -f infra/docker-compose.yml down -v

# 2. Wipe temporary pipeline outputs and caches
rm -rf data/*.parquet data/*.json .pytest_cache frontend/.next

# 3. Bring up a fresh PostgreSQL container
docker compose -f infra/docker-compose.yml up -d

# 4. Remove staged files in data/ and docs/ (keeping README.md files)
find data/ -type f ! -name "README.md" -delete
find docs/ -type f ! -name "README.md" -delete
```

All 9 database tables (`sales`, `document_embeddings`, `quality_reports`, `conversations`, `messages`, `support_tickets`, `audit_log`, `sales_sandbox`, `schema_metadata`) will start with exactly **0 rows**.

---

## 3. Starting the Services

**Terminal 1 — Backend (FastAPI)**:
```bash
.venv/bin/python -m uvicorn backend.main:app --host 0.0.0.0 --port 8000
```
*(Verify by checking `http://localhost:8000/status`)*

**Terminal 2 — Frontend (Next.js)**:
```bash
cd frontend
npm run dev
```
*(Open [http://localhost:3000](http://localhost:3000))*

---

## 4. Testing the Three Kinds of Questions

Once your CSV and documents are ingested, you can ask queries through the chat composer or by clicking the generated starters:

### 1. Data-Only Query (SQL)
- **What it does**: Translates your natural language into read-only SQL, executes it against the PostgreSQL table matching your discovered schema, and presents the tabular metrics.
- **Example**: *"What are the total and average values for [Your Metric Column] grouped by [Your Category Column]?"*
- **What to look for**:
  - Route badge displays **`DATA (SQL)`**.
  - Evidence Panel shows the generated sanitized `SELECT` statement and the returned rows table.

### 2. Docs-Only Query (Vector RAG)
- **What it does**: Performs cosine similarity search over your vectorized documents in `pgvector` and produces a grounded response with verifiable citations.
- **Example**: *"What standard procedures or policies apply to [Topic from your documents]?"*
- **What to look for**:
  - Route badge displays **`DOCS (RAG)`**.
  - Citations (e.g., `[policy_name.md#...]`) appear in the text and can be inspected in the Evidence Panel.

### 3. Hybrid Query (Data + Docs)
- **What it does**: Queries the SQL database for real quantitative figures and simultaneously retrieves relevant policy sections, synthesizing both into a unified answer.
- **Example**: *"What were our total metrics for [Top Category], and what operational guidelines apply to it?"*
- **What to look for**:
  - Route badge displays **`BOTH`**.
  - Output combines exact SQL numbers with policy rules from documentation.
  - Evidence Panel displays both SQL trace and vector sources.

---

## 5. Support Desk Channels & Specialist Routing (Phase 2)

The Support Desk accepts developer and client messages from the **`+ Simulate Client`** modal (where you can type any message and choose **Telegram**, **Slack**, **Email**, **Simulated**, **Webhook**, or a custom channel label) and from live communication workers configured in `.env`:

| Channel | Transport | Required `.env` Variables |
| :--- | :--- | :--- |
| **Telegram** *(Primary Live)* | Outbound HTTP Long Polling (`getUpdates`, no inbound port needed) | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USERS` (and optional `TELEGRAM_ALLOWED_CHATS`) |
| **Email** *(Optional)* | IMAP Polling (30s) + SMTP Reply | `IMAP_HOST`, `IMAP_USER`, `IMAP_APP_PASSWORD`, `SMTP_HOST`, `SMTP_PORT`, `EMAIL_ALLOWED_SENDERS` |
| **Slack** *(Optional)* | Socket Mode (no public URL) | `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `SLACK_ALLOWED_CHANNELS` |
| **Microsoft Teams** | Stub (Admin setup required) | See [TEAMS_SETUP.md](docs/TEAMS_SETUP.md) |

- **Automatic Specialist Routing & Codebase RAG**: Inbound messages are normalized (HTML stripped, length capped, `target_project` resolved from `projects.yaml`), classified via structured schema (`frontend_bug`, `backend_bug`, `api_issue`, `data_issue`, `deploy_request`, `question`, `other`), routed to the matching specialist agent, enriched with `file:line` citations from Phase 1 Code RAG, grouped cleanly by thread ID on follow-up replies, and answered directly in the originating thread. Low-confidence tickets pause in `needs_triage`.

- **Automatic Startup**: Running the FastAPI backend (`uvicorn backend.main:app --host 0.0.0.0 --port 8000` or `make start-backend`) automatically starts workers for configured channels and logs `"skipped"` for unconfigured ones.
- **Standalone Channels Worker Command**: You can also start the background listeners independently with:
  ```bash
  make channels
  ```
- **UI Controls & Safety**:
  - Open **Support** in [http://localhost:3000](http://localhost:3000) to inspect each channel's live status (`Connected`, `Not configured`, `Paused`, `Error`), last received message timestamp, and toggle listeners On/Off.
  - All inbound messages pass strict `.env` allowlists, deduplication, hourly per-sender rate limits (`SUPPORT_RATE_LIMIT_PER_HOUR=10`), and untrusted prompt-injection scanning.
  - **Human approval is mandatory**: approvals/rejections can only be executed by a logged-in operator in the Web UI, never via a chat message.
  - See [CHANNELS_SETUP.md](docs/CHANNELS_SETUP.md) for beginner step-by-step setup instructions.

---

## 6. Project Init (Codebase RAG) Operations

1. Register repositories in `projects.yaml` (`name`, `local_path`, `default_branch`, `include`, `exclude`).
2. Index or watch from the CLI:
   ```bash
   ./.venv/bin/project-init list
   ./.venv/bin/project-init index fixdesk
   ./.venv/bin/project-init reindex fixdesk
   ./.venv/bin/project-init index fixdesk --watch
   ```
3. Or open the **`05 Projects`** tab (shortcut `5`) in [http://localhost:3000](http://localhost:3000) to inspect file/chunk counts, commit hash, the **Skipped Files** security audit report, click **Re-Index Incremental**, and ask plain-English codebase questions with clickable `file:line` citations.

---

## 7. Running Tests & Guardrails

The project includes strict test isolation preventing any test from modifying production data:

- Tests run against an isolated test database: `fixdesk_test`.
- Safety guards in `tests/conftest.py` ensure tests fail immediately if pointed to `fixdesk`.

```bash
# Run the complete automated test suite (53 tests)
.venv/bin/python -m pytest tests/

# Run frontend linting & production build
cd frontend && npm run lint && npm run build
```
Expected output: **100% PASS** with zero warnings and zero mock data.

---

## 8. Hybrid Google Cloud Mode (BigQuery, GCS, Vertex AI, BigQuery Vector Search)

Fixdesk runs all application compute on your laptop while optionally delegating data, files, AI inference, and vector search to GCP:

1. **Authenticate with ADC (no service-account JSON key files)**:
   ```bash
   gcloud auth application-default login
   gcloud auth application-default set-quota-project YOUR_GCP_PROJECT_ID
   ```
2. **Generate print-only setup commands & inspect readiness**:
   ```bash
   .venv/bin/python scripts/gcp_setup.py --project-id YOUR_GCP_PROJECT_ID --bucket YOUR_BUCKET
   .venv/bin/python scripts/gcp_inventory.py
   ```
3. **Configure `.env` switches**:
   Set `STORAGE_BACKEND=gcp`, `VECTOR_BACKEND=gcp`, `FILE_STORE_BACKEND=gcp`, `LLM_BACKEND=vertexai`, `EMBEDDING_BACKEND=vertexai` (or keep any subset on `local`).
4. **Cost & Privacy Protections**:
   - BigQuery dry-run byte estimation + `BQ_MAX_BYTES_BILLED` (100 MiB default cap)
   - Daily AI request/token budget tracking (`data/.budget_state.json`) surfaced in `/status` and UI banner
   - `cloud_index_allowed: false` default in `projects.yaml` keeping private codebases local-only
   - See [scripts/gcp_setup.md](scripts/gcp_setup.md), [COST_NOTES.md](COST_NOTES.md), and [CLEANUP.md](CLEANUP.md).

---

## 9. Phase 3 Coding Agent (Laptop Only, Allowed Repo: `fixdesk`)

Run the autonomous Coding Agent locally on your laptop (never on `< 1 GB` RAM EC2) against your single allowed repository (`fixdesk` in `projects.yaml` with `is_practice_repo: true` / `allowed_repo: true` and `github_repo: "kainth4092/fixdesk"`):

1. Ensure your local `fixdesk` working checkout is clean (`git status --porcelain` empty — the agent refuses dirty checkouts).
2. Add a fine-grained `GITHUB_TOKEN` scoped **only** to `kainth4092/fixdesk` (`Contents: Read and write`, `Pull requests: Read and write`, **zero Administration**) plus `GITHUB_ALLOWED_REPO=kainth4092/fixdesk` to your laptop `.env`. *(Update local git remote if needed: `git remote set-url origin https://github.com/kainth4092/fixdesk.git`.)*
3. Index the repo (`./.venv/bin/python3 -m project_init index fixdesk`), then send a bug ticket via Telegram or `+ Simulate Client` (Target Project: `fixdesk`) or click **Run Coding Agent** in `02 Support` -> Ticket Detail.
4. Inspect the isolated `fix/<ticket-id>-...` temporary worktree run, test-first baseline failure, final test pass, diff, tool audit log, daily AI budget guard, and PR link (`main` stays untouched and PR is never auto-merged). See [PHASE3_DESIGN.md](PHASE3_DESIGN.md).

---

## 10. Phase 4 Operator Login, Playwright/API Verification & PR Merge Loop

1. **Configure Single-User Operator Login (One-Time Setup on Laptop or EC2)**:
   Run the CLI helper to write `ADMIN_USERNAME`, `ADMIN_PASSWORD_HASH` (`scrypt`), and `SESSION_SECRET` (`HMAC-SHA256`) directly into `.env` without printing secrets:
   ```bash
   .venv/bin/python3 -m backend.auth --set-password --username admin
   ```
   - Read-only views work without login; **Approve, Reject, Run Coding Agent, Verify, PR Sync, Channel Toggle, Upload, Pipeline, and Project Index** strictly require a signed-in operator `httpOnly` cookie + `X-CSRF-Token`.
   - Failed logins are rate-limited (`5` failed attempts per `60s` window -> HTTP `429`).
2. **Playwright & Backend Verification Evidence**:
   - Frontend tickets (`frontend_bug`) spin up isolated base vs fix test servers on free loopback ports (`TESTING=1`, test data only), capture **Before / After screenshots at `390px` and `1440px`**, check console errors, HTTP `>=400`/network failures, and `@axe-core/playwright` accessibility rules, storing evidence on local git-ignored disk under `VERIFICATION_STORAGE_DIR=./data/verifications/<ticket_id>/` (never in git or RDS).
   - Backend/API tickets (`backend_bug`, `api_issue`) run API tests + before/after endpoint requests against ephemeral test servers.
   - A redacted summary + FixDesk ticket UI link is posted as a comment on the GitHub PR.
   - Any verification failure sets ticket status to **`verification_failed`** (never `fix_ready`) and notifies the originating channel thread.
3. **Human Approval & GitHub Merge Detection**:
   - Sign in using **Sign In** in the FixDesk header, inspect the diff and Before/After evidence in `02 Support`, and click **Approve PR for Merge** (2-step confirmation) or **Reject** (non-empty reason required).
   - Approving leaves the PR unmerged for human merge in GitHub (`AUTO_MERGE_ON_APPROVAL=false` default).
   - **Laptop PR Polling**: `PrPollerWorker` polls GitHub every `60s` (`PR_POLL_INTERVAL_SECONDS=60`) while at least one FixDesk PR is open, detects when you merge or close the PR in GitHub, updates ticket status (`merged` / `closed`), writes `audit_log`, and sends the final thread reply.
   - **Optional EC2 Signed Webhook**: When deploying somewhere with a public HTTPS URL, set `GITHUB_WEBHOOK_SECRET` in `.env` to enable `POST /webhooks/github` (`X-Hub-Signature-256` verified). When unset, `/webhooks/github` stays disabled cleanly (`HTTP 503`).

---

## 9. Phase 5: Teams, Staging Deploy, Multi-Repo, Roles & Hardening

1. **Roles (`viewer`, `reviewer`, `admin`)**:
   - Create hashed role passwords locally without printing secrets:
     ```bash
     .venv/bin/python3 -m backend.auth --set-password --username admin --role admin
     .venv/bin/python3 -m backend.auth --set-password --username reviewer --role reviewer
     .venv/bin/python3 -m backend.auth --set-password --username viewer --role viewer
     ```
   - `viewer` is read-only; `reviewer` can approve/reject PRs, run Coding Agent, verify, and trigger staging deploys; `admin` manages settings, Kill Switch, channels, DLQ retries, and repo configs.
2. **Staging-Only Deploy (`STAGING_DEPLOY_DRY_RUN=true`)**:
   - Deploy requests stage a plan (`deploy-staging.yml` on `staging` only — zero production path exists).
   - Approving in the Web UI as `reviewer` or `admin` prints a dry-run CI `workflow_dispatch` plan by default (`STAGING_DEPLOY_DRY_RUN=true`), logs `STAGING_DEPLOY_DISPATCHED`, and posts manual rollback instructions in the thread.
   - Sample workflow lives in [`docs/examples/github-actions-staging.yml`](docs/examples/github-actions-staging.yml) (not `.github/workflows/`).
3. **Microsoft Teams (Microsoft 365 Agents SDK Pattern)**:
   - Disabled (`503`) by default unless `TEAMS_APP_ID`/`TEAMS_APP_SECRET` (or `TEAMS_WEBHOOK_HMAC_SECRET`) are set. See [`docs/TEAMS_SETUP.md`](docs/TEAMS_SETUP.md).
4. **Multi-Repo Configuration (`projects.yaml`)**:
   - Configure multiple entries with `local_path` or `clone_url`, `default_branch`, `test_commands`, `protected_paths`, `allowed_channels`, `allowed_senders`, `allowed_deploy_env` (`staging` or `none`), and `github_token_env` (env var **name** only, never raw token).
5. **Hardening, Kill Switch & Audits**:
   - Toggle **Kill Switch** in Support Desk (`admin` only) to pause all agent/deploy actions; check `/healthz` and `/readyz`, inspect `Dead-Letter Queue (DLQ)`, monitor daily AI token + USD cost budgets, and run `scripts/secret_scan.py`.
   - Security threat model & cloud architecture guides: [`SECURITY.md`](SECURITY.md), [`docs/DEPLOY_GCP.md`](docs/DEPLOY_GCP.md), [`docs/DEPLOY_AWS.md`](docs/DEPLOY_AWS.md), and [`ROADMAP.md`](ROADMAP.md).
