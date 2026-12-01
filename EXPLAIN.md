# Fixdesk — Plain-English Architecture Guide (`EXPLAIN.md`)

## 1. What Fixdesk Does

**Fixdesk** is an internal AI operations control room with three core capabilities backed by PostgreSQL (`pgvector`), PySpark, LangGraph, FastAPI, MCP, and Next.js:

1. **Analytics & Policy Workbench (`01 Analysis`, `03 Quality`, `04 Docs`)**:
   - Analysts upload any CSV dataset (cleaned via PySpark) and policy files (`.md`, `.txt`, `.pdf` chunked into 768-D embeddings).
   - A LangGraph agent classifies whether each question needs read-only SQL (`DATA`), semantic policy retrieval (`DOCS`), or `BOTH`, checks groundedness (`max 2` retries), and streams execution steps + citations into the UI.
2. **Support Desk & Safe Remediation (`02 Support`)**:
   - Receives client issues from Slack (Socket Mode), Email (IMAP/SMTP), Webhook, or UI intake.
   - Investigates and tests proposed SQL/code patches against isolated sandboxes (`sales_sandbox`), then pauses at a LangGraph Human-in-the-Loop checkpoint (`interrupt_before=["apply_fix"]`) until an operator approves or rejects with an audit entry in `audit_log`.
3. **Project Init — Codebase RAG (`05 Projects`)**:
   - Indexes configured git repositories from `projects.yaml` into a dedicated `code_rag` PostgreSQL schema so engineers can ask *"where is feature X implemented?"* or *"which files import module Y?"* with exact `file:line` citations while strictly blocking secrets.

---

## 2. How Project Init Keeps Secrets Out

Project Init applies **five independent layers of defense**:

1. **Path Confinement (`project_init/config.py`)**: Every path resolves via `os.path.realpath()` and fails immediately with `PermissionError` if it escapes the registered project root.
2. **`.gitignore` + Mandatory Skip Rules (`project_init/security.py`)**: Compiles repository `.gitignore` with `pathspec` and unconditionally excludes `.env`, `.env.*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_rsa*`, `*.kdbx`, `credentials*`, `secrets*`, `service-account*.json`, `.npmrc`/`.pypirc` with credentials, `*.tfstate*`, database dumps, `node_modules`, build folders, virtualenvs, `.git`, binaries, and files larger than `CODE_RAG_MAX_FILE_BYTES`. Lockfiles (`package-lock.json`, `poetry.lock`, etc.) emit only a minimal package-count summary.
3. **Pre-Index Secret Scanner (`scan_file_for_secrets`)**: Runs `gitleaks` (when installed) plus built-in high-precision regex rules (private keys, AWS/Google/GitHub/Slack/Stripe/JWT keys, external DSNs) and Shannon entropy assignment checks *before* any chunk is created. Files with findings go straight to `code_rag.skipped_files` (filenames and rules only — never secret values).
4. **Chunk-Level Second Line of Defense (`check_chunk_security`)**: Scans every individual chunk again before summarizing or embedding; any chunk matching a secret pattern or high-entropy credential assignment (including local connection strings) is dropped.
5. **Output Filter (`redact_secrets`)**: Runs on every search snippet, MCP tool JSON payload, API error/response, and LLM answer, replacing any secret-looking substring with `[REDACTED]`.

---

## 3. AST Chunking, Caching & Hybrid Retrieval

- **AST Chunking (`project_init/chunker.py`)**:
  - Python & JS/JSX use `tree-sitter` to split classes, methods (`ClassName.method`), functions, and top-level exports, while extracting structured `imports` lists and symbol tables.
  - SQL uses `sqlparse` to split tables, views, CTEs, and statements with exact line ranges.
  - Markdown splits on headings (`#`–`######`); config/text files use a 60-line overlapping sliding window.
- **Content-Hash Summary Caching & Incremental Diff (`project_init/indexer.py`, `project_init/summarizer.py`)**:
  - Summaries are cached in `code_rag.summary_cache` keyed by SHA-256 `content_hash`.
  - `project-init reindex <name>` compares `git diff` plus stored per-file `content_hash` values so only modified or added files are re-chunked/re-embedded, while deleted or newly sensitive files are purged from `code_rag.code_chunks` and `code_rag.file_metadata`.
- **Hybrid Search & Grounded Answers (`project_init/retriever.py`)**:
  - Queries combine `pgvector` HNSW cosine similarity (`<=>`) with PostgreSQL `tsvector` full-text ranking, path/symbol reranking, and structured `imports` JSONB queries.
  - `ask_codebase` answers strictly from retrieved chunks with `file_path:start_line-end_line` citations, or returns `"not found in the indexed code"` when unsupported.

---

## 4. Hybrid Cloud Mode (Laptop Compute + GCP Data, AI & Vector Services)

Fixdesk keeps all interactive compute (Next.js UI, FastAPI, LangGraph, MCP tools, and local PySpark `master="local[*]"`) on the laptop while allowing each external dependency to switch independently to GCP via `backend/cloud/`:
- **Files (`FILE_STORE_BACKEND=gcp`)**: `GcsFileStore` uploads/downloads CSVs (`raw/`), cleaned Parquet (`clean/`), and policy docs (`docs/`) in a US Cloud Storage bucket.
- **Analytics & Support Sandbox (`STORAGE_BACKEND=gcp`)**: `BigQuerySalesStore` loads Parquet into `fixdesk.sales`, isolates Support Desk previews inside `fixdesk_sandbox.sales_sandbox`, enforces single-`SELECT` + `LIMIT <= 100` + dry-run byte checks + `BQ_MAX_BYTES_BILLED`, and keeps `support_tickets`/`audit_log` safely in local PostgreSQL.
- **AI & Embeddings (`LLM_BACKEND=vertexai`, `EMBEDDING_BACKEND=vertexai`)**: Authenticates strictly via ADC (`google.auth.default()`, blocking service-account JSON key files), applies exponential backoff retries, and enforces daily request/token limits in `data/.budget_state.json`.
- **Vector Search & Codebase Privacy (`VECTOR_BACKEND=gcp`)**: `BigQueryVectorStore` stores 768-D `ARRAY<FLOAT64>` vectors and queries with `VECTOR_SEARCH(..., distance_type => 'COSINE')`, while `cloud_index_allowed: false` in `projects.yaml` guarantees private codebases never leave the laptop unless explicitly enabled.

---

## 5. Phase 2: Developer Channel Intake & Specialist Router

Support Desk now turns incoming messages from **Telegram (outbound long polling via `getUpdates`)**, optional **Slack Socket Mode**, **Email (IMAP/SMTP)**, or the **`+ Simulate Client`** modal into structured, code-aware tickets:

1. **Normalization (`backend/support/adapters.py`)**: Strips HTML/script tags safely while saving the untouched `raw_message` for auditability, extracts attachment metadata, caps message length (`MAX_CHANNEL_MESSAGE_CHARS`), and maps the message to a registered codebase (`target_project`) from `projects.yaml`.
2. **Structured Classification (`backend/agent/support_nodes.py`)**: Uses Pydantic-validated JSON schema output (`ClassificationDecision`) to label tickets as `frontend_bug`, `backend_bug`, `api_issue`, `data_issue`, `deploy_request`, `question`, or `other` with a confidence score and 1-sentence reason. Any uncertain score (`< 0.65`) or malformed output moves safely to `needs_triage` instead of guessing fixes.
3. **Specialist Routing & Phase 1 Code RAG (`backend/agent/support_rag.py`)**: Routes tickets to scoped specialist LangGraph nodes (`frontend_agent`, `backend_api_agent`, `data_agent`, `deploy_agent`, `question_agent`) and attaches top cited `file:line` chunks plus a suspected-area summary from `project_init.retriever` (respecting both `STORAGE_BACKEND=local` and `gcp`).
4. **Thread Grouping & Channel Security (`backend/support/service.py`, `security.py`)**: Deduplicates by `(channel, external_message_id)`, groups clean follow-up replies in the same thread (`thread_followups`), blocks prompt-injection / `.env` extraction / channel-approval commands (`approve ticket ...`), redacts Telegram/Slack/API tokens and raw SQL from all replies, and locks fix approvals strictly inside the Web UI.

---

## 6. Phase 3: Safe Autonomous Coding Agent (`backend/coding_agent/`)

FixDesk's Coding Agent resolves routed `frontend_bug`, `backend_bug`, and `api_issue` tickets cleanly on your laptop against your single allowed codebase (`fixdesk` with `allowed_repo: true` / `is_practice_repo: true` in `projects.yaml`):

1. **Isolated Git Worktrees (`workspace.py`)**: Instead of touching your working copy or `main`, FixDesk creates an ephemeral `git worktree` (or shallow clone) in a temp folder checked out onto `fix/<ticket-id>-<slug>` and deletes the temp folder immediately after finishing. Dirty shared checkouts are rejected upfront.
2. **Allowlisted Tools — Why No Free Terminal (`tools.py`)**: Arbitrary shell tools let prompt injections run `rm -rf`, read `.env`, or curl secrets out. Restricting the agent to `read_file`, `search_code`, `write_file`, `apply_patch`, `run_tests` (`shell=False`, allowlisted commands from `projects.yaml`, stripped environment), `git_status`, `git_diff`, `git_commit`, `git_push`, and `create_pr` eliminates shell injection by design.
3. **Why PR + Human Review (`github_client.py`)**: The agent verifies `GITHUB_TOKEN` has zero admin rights and accesses only the single allowed repository (`kainth4092/fixdesk`), pushes only `fix/*`, and opens a PR detailing root cause, test-first failure, final passing output, and diff — leaving merging strictly to a human reviewer (or opening a draft PR labeled `"tests failing"` after 2 failed retries).

---

## 7. Phase 4: Human-in-the-Loop Approval, Why Channels Cannot Approve, and Visual Verification

Think of FixDesk Phase 4 like a **hospital surgical checklist**:

1. **Why Channels Cannot Approve (The Cockpit Door Rule):**
   - Anyone on a team chat or spoofed webhook could type `"approve"` in Telegram or Slack. FixDesk treats every inbound channel message as **untrusted passenger mail**, never an engineering command.
   - Approvals work **only** through `POST /support/tickets/{id}/approve` inside the Web UI when an operator has BOTH a valid `httpOnly` session cookie (verified with `scrypt` password hash + `HMAC-SHA256` `SESSION_SECRET`) AND a matching per-session `X-CSRF-Token` header. Any channel message saying `"approve"` gets flagged (`SECURITY_FLAGGED`) and any webhook trying to pass an approval action receives `HTTP 403`.
   - Rejecting requires typing an explicit **reason**, and every approve/reject/verification action writes the signed-in operator's username into `audit_log`.

2. **How Playwright Visual & API Verification Works Safely (`backend/verification/`):**
   - Before marking a PR **`fix_ready`**, FixDesk builds temporary isolated test servers on free localhost ports using sanitized test environments (`TESTING=1`, zero `.env` secrets, test-only data).
   - For **`frontend_bug`** tickets, Playwright + `@axe-core/playwright` open the base branch (`before`) and fix branch (`after`) at **390px (mobile)** and **1440px (desktop)**, capture before/after PNG screenshots into local git-ignored storage (`./data/verifications/`), and assert **0 console errors**, **0 failed network requests**, **0 horizontal overflow**, and **0 accessibility violations**.
   - For **`backend_bug` / `api_issue`** tickets, FixDesk runs the API test suite and compares HTTP requests against ephemeral before/after test servers.
   - If anything fails, the ticket stops as **`verification_failed`** (never presented as ready) and notifies the channel immediately.

3. **Laptop Merge Detection Without Public Ports (`pr_poller.py`):**
   - Because your laptop has no public inbound URL for GitHub webhooks, FixDesk checks GitHub's PR API every **60 seconds** *only while open PRs exist*. As soon as you click **Merge** in GitHub, FixDesk marks the ticket **`merged`**, records it in `audit_log`, and replies in the original chat thread. An optional HMAC-SHA256 verified `/webhooks/github` endpoint stays dormant until `GITHUB_WEBHOOK_SECRET` is configured.

---

## What Changed in Phase 5? (Teams, Staging Deploy, Multiple Repos, Roles & Hardening)

1. **Microsoft Teams Adapter (Locked Until IT Approves):**
   - Just like Slack and Telegram, Teams can now open tickets and receive replies — except Microsoft requires Azure Bot registration, IT approval, and a public HTTPS URL. FixDesk validates Microsoft's security signatures (using the modern Microsoft 365 Agents SDK approach) and stays turned off by default until your company IT team supplies those credentials.
2. **Staging-Only Deploy Trigger (With Dry-Run Safety Belt):**
   - Think of **Staging** as a rehearsal stage and **Production** as the live show. FixDesk can *never* deploy to the live show (there is literally no production deploy code path!). After a human **Reviewer** or **Admin** clicks **Approve Staging Deploy**, FixDesk prepares a safe **DRY-RUN** (or triggers your GitHub Actions `staging` workflow) and posts step-by-step manual rollback notes in the chat thread.
3. **Multiple Repositories Without Cross-Contamination:**
   - Think of each repo in `projects.yaml` as its own sealed filing cabinet: each repo can have its own allowed channels, allowed senders, GitHub token env-variable name (never the password itself!), test commands, and tickets. If a message doesn't clearly specify which repo it means, FixDesk stops and asks instead of guessing.
4. **Roles (`Viewer`, `Reviewer`, `Admin`) + Hardening (`Kill Switch` & `DLQ`):**
   - **Viewer** can watch safely without changing anything. **Reviewer** can inspect and approve/reject fixes or staging deploys. **Admin** (you) holds the master controls: channels, settings, repo config, **Dead-Letter Queue** retries for failed messages, and the **Kill Switch** emergency stop button that freezes all agent runs immediately.
