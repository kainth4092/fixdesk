# Technical & Architecture Interview Q&A (`INTERVIEW_QA.md`)

Focused engineering Q&A covering the **Project Init (Secret-Safe Codebase RAG)** architecture and core platform design.

---

### 1. Why store codebase RAG tables in a separate `code_rag` PostgreSQL schema instead of reusing `document_embeddings`?
Because codebase search needs structured code metadata (`symbol_name`, `chunk_kind`, `start_line`, `end_line`, `commit_hash`, `imports` JSONB, `file_metadata` tree, and `skipped_files` audit rows) plus its own HNSW and GIN `tsvector` indexes. Keeping it in `code_rag` prevents policy document queries from accidentally retrieving source code snippets and lets `public.sales` stay isolated.

### 2. How do you guarantee a secret file or hardcoded token never ends up inside pgvector embeddings?
Through defense in depth before embedding ever runs:
1. Path/glob blocking + `.gitignore` matching via `pathspec` skips `.env*`, keys, certs, dumps, and binaries.
2. Pre-index secret scanning (`gitleaks` if installed + built-in regex & Shannon entropy checks) aborts risky files completely before parsing and records only `(file_path, reason, rule)` in `code_rag.skipped_files`.
3. Every chunk undergoes a second-line `check_chunk_security()` check before calling the embedder.
4. Outputs from search, MCP tools, API routes, and LLM synthesis pass through `redact_secrets()` (`[REDACTED]`).

### 3. Why use Tree-sitter instead of fixed character-count splitting for Python and JavaScript/JSX?
Character windows cut functions in half and lose exact symbol boundaries and line numbers. Tree-sitter parses real CST/AST nodes (`function_definition`, `class_definition`, `function_declaration`, `arrow_function`), letting each chunk capture a self-contained symbol (`ClassName.method`), exact 1-based `(start_line, end_line)`, and structured `import` dependencies in the same pass.

### 4. How does incremental re-indexing avoid re-embedding the whole repository and clean up deleted files?
`index_project()` stores per-file `content_hash` in `code_rag.file_metadata` and `last_commit_hash` in `code_rag.projects`. On incremental runs, it checks `git diff --name-status` since `last_commit_hash` alongside current working-tree `content_hash` values. Unchanged files are skipped; modified/added files replace only their own `file_path` chunks; deleted or newly skipped files are purged via `store.delete_file()`.

### 5. How does caching chunk summaries by `content_hash` save tokens?
`code_rag.summary_cache` keys summaries by the SHA-256 hash of each chunk's source text. If a file is touched (or shifted lines during an unrelated edit) and a function's body hash already exists in `summary_cache`, the summary is reused without calling the LLM.

### 6. Why combine `pgvector` HNSW vector similarity with `tsvector` keyword and symbol matching?
Code queries mix conceptual phrasing (*"where are MCP tools registered?"*) with exact identifiers (*"check_chunk_security"*, *"orders_api.py"*). Dense embeddings alone can miss rare identifier tokens, while pure BM25/FTS misses paraphrases. Hybrid scoring (`FULL OUTER JOIN` over HNSW cosine hits and `ts_rank_cd` GIN hits) followed by symbol/path reranking gives strong recall on both.

### 7. How can the system answer structure questions like "which files import `db_client`"?
During AST parsing, `parse_file_to_chunks()` extracts `import`/`from ... import`/`require` targets into `code_rag.file_metadata.imports` (`JSONB` indexed with GIN). When `ask_codebase()` detects an import question, it queries `find_files_importing()` directly instead of hoping a chunk snippet happened to include line 1 imports.

### 8. How do the read-only MCP tools (`search_code`, `get_file_outline`, `find_symbol`, `list_projects`) prevent directory traversal?
Every path argument passes through `resolve_safe_path()` using `os.path.realpath()` and `Path.relative_to(project_root)`. Any `..` escape, external absolute path, or symlink resolving outside the project root raises `PermissionError`, and every path is re-validated against `classify_file()` so `.env` or skipped files cannot be read even via direct path arguments.

### 9. How does `ask_codebase` prevent hallucinated code answers?
1. Retrieved candidates must pass lexical/score relevance gating; otherwise it immediately returns `"not found in the indexed code"`.
2. When an LLM synthesizes the response, the system prompt restricts facts strictly to retrieved chunks and demands inline `file:line` citations, instructing the model to reply `"not found in the indexed code"` if unverified.
3. Offline mode returns only structured chunk citations directly from the retrieved rows.

### 10. How did you test all of this safely without an API key or touching the production database?
`tests/conftest.py` enforces `fixdesk_test` and clears `GOOGLE_API_KEY`. `tests/test_project_init.py` builds a temporary git repo containing fake `.env`, private key, AWS-style key, inline DSNs, `.npmrc`, lockfiles, and multi-language code, uses deterministic 768-D local embeddings + counting LLM callbacks, verifies zero secret values across chunks, store rows, logs, FastAPI JSON, MCP JSON, and answers, and verifies `PostgresCodeStore` SQL statements + live DB isolation.

---

## Hybrid Google Cloud Migration Q&A (BigQuery, GCS, Vertex AI, BigQuery Vector Search)

### 11. Why did Fixdesk choose a Hybrid Laptop + GCP Data/AI architecture instead of deploying everything to Cloud Run or GKE?
Keeping the Next.js frontend, FastAPI backend, LangGraph agents, MCP server, and local PySpark (`master="local[*]"`) on the laptop eliminates all always-on compute costs (Cloud Run, GCE VMs, Cloud SQL, Dataproc clusters, GPUs) while still gaining managed cloud persistence (`GCS`), analytical SQL (`BigQuery`), serverless vector search (`BigQuery Vector Search`), and enterprise IAM-authenticated AI (`Vertex AI Gemini`).

### 12. How do the `backend/cloud/` abstractions keep local and GCP behavior interchangeable?
`backend/cloud/interfaces.py` defines five narrow ABCs (`SalesStore`, `VectorStore`, `FileStore`, `LlmClient`, `EmbeddingClient`). Factory functions in `backend/cloud/factories.py` read independent environment switches (`STORAGE_BACKEND`, `VECTOR_BACKEND`, `FILE_STORE_BACKEND`, `LLM_BACKEND`, `EMBEDDING_BACKEND`) dynamically so any subsystem can run locally or against GCP without changing LangGraph nodes, MCP tools, or FastAPI routes.

### 13. Why does Fixdesk block service-account JSON key files in `backend/cloud/auth.py`?
Downloaded service-account private keys are long-lived static secrets prone to accidental git commits or laptop leakage. `load_adc_credentials()` uses `google.auth.default()` (Application Default Credentials via `gcloud auth application-default login`) and inspects `GOOGLE_APPLICATION_CREDENTIALS` plus credential types to raise `ServiceAccountKeyBlockedError` if a service-account key file is ever supplied.

### 14. How do you prevent runaway BigQuery scan bills from agent-generated SQL?
Every `BigQuerySalesStore.query_sales()` call passes through three gates: (1) `rewrite_sql_for_bigquery()` enforces single-`SELECT`/`WITH`, strips/blocks comments and DDL/DML, clamps `LIMIT <= 100`, and pins table references to `BQ_DATASET` only; (2) a **$0 dry-run** (`QueryJobConfig(dry_run=True, use_query_cache=False)`) rejects queries whose `total_bytes_processed` exceeds `BQ_MAX_BYTES_BILLED` (100 MiB default); and (3) execution sets `maximum_bytes_billed` as a server-side hard stop.

### 15. How does the Support Desk Human-in-the-Loop (HITL) workflow isolate data previews in GCP mode?
When `STORAGE_BACKEND=gcp`, `preview_data_fix()` copies `{project}.{BQ_DATASET}.sales` into `{project}.{BQ_SANDBOX_DATASET}.sales_sandbox` and executes the proposed DML patch strictly in `BQ_SANDBOX_DATASET`, returning before/after counts and sample rows. Production `{BQ_DATASET}.sales` is only modified by `apply_data_fix()` after `mcp_server/support_tools.py` validates the operator's `approval_token` against local PostgreSQL `support_tickets`, while `audit_log` remains transactional and local.

### 16. How does the PySpark ETL pipeline work with GCS and BigQuery without a Dataproc cluster?
`pipelines/clean_sales.py` keeps `SparkSession.builder.master("local[*]")` on the laptop. When `FILE_STORE_BACKEND=gcp`, `GcsFileStore` downloads CSVs from `gs://<bucket>/raw/` to a local staging path, PySpark cleans and writes Parquet locally, `GcsFileStore` uploads Parquet parts to `gs://<bucket>/clean/`, and `BigQuerySalesStore.load_sales_from_parquet()` runs `client.load_table_from_uri(..., SourceFormat.PARQUET)` into `{BQ_DATASET}.sales`, mirrors to `BQ_SANDBOX_DATASET`, and writes `quality_reports` + `schema_metadata`.

### 17. How did you modernize the Gemini SDK and LangChain integration for Vertex AI?
Fixdesk uses `google-genai` (`3.6.x`) with `genai.Client(vertexai=True, project=..., location=...)` and `langchain-google-genai` (`4.5.x`) with `ChatGoogleGenerativeAI(..., vertexai=True, project=..., location=...)` and `GoogleGenerativeAIEmbeddings(..., vertexai=True, project=..., location=...)` authenticated via ADC, replacing deprecated `vertexai.generative_models` and `langchain-google-vertexai`.

### 18. How does `BigQueryVectorStore` implement semantic RAG without paying for dedicated vector index nodes?
`BigQueryVectorStore` stores 768-dimensional embeddings as `ARRAY<FLOAT64>`, issues `CREATE VECTOR INDEX IF NOT EXISTS ... OPTIONS(index_type = 'IVF', distance_type = 'COSINE')` (gracefully deferring if below BigQuery's 5,000-row IVF threshold), and queries with `VECTOR_SEARCH(TABLE ..., 'embedding', (SELECT @query_vec AS embedding), top_k => @top_k, distance_type => 'COSINE')` using parameterized `ArrayQueryParameter` and `maximum_bytes_billed`.

### 19. How do you enforce daily AI cost/quota limits across both Vertex AI and Gemini API mode?
`backend/cloud/budget.py` maintains a thread-safe daily counter in `data/.budget_state.json` tracking requests and estimated/reported tokens against `AI_DAILY_REQUEST_LIMIT` and `AI_DAILY_TOKEN_LIMIT`. Reaching `AI_BUDGET_WARN_RATIO` (default `0.8`) triggers a warning in `GET /status` and renders an amber/seal banner in `WorkbenchApp.jsx`, while reaching `1.0` raises `BudgetExceededError` to pause further cloud calls.

### 20. How does `cloud_index_allowed: false` protect private codebases when cloud backends are enabled?
`projects.yaml` defaults `cloud_index_allowed: false` on every repository. Even when `VECTOR_BACKEND=gcp`, `LLM_BACKEND=vertexai`, or `EMBEDDING_BACKEND=vertexai` is enabled globally, `get_code_store()`, `index_project()`, `ask_codebase()`, and `generate_chunk_summary()` check `cfg.cloud_index_allowed` and refuse to send repository chunks, summaries, or embeddings to BigQuery or Vertex AI unless explicitly opted in (and still apply all 5 secret-filtering layers locally first).

---

### 21. Why does Fixdesk use Telegram long polling (`getUpdates`) instead of webhooks on EC2?
Webhook integrations require exposing a public HTTPS endpoint, SSL certificates, and extra firewall/Nginx rules just to receive chat events. Outbound HTTP long polling (`TelegramAdapter` via `httpx` and `SlackAdapter` Socket Mode) initiates connections from inside the Docker container, works identically on a developer laptop behind NAT or an EC2 Docker Compose stack with zero extra open ports, and keeps all credentials isolated in `.env`.

### 22. How do you prevent LLM hallucination or invalid categories during Support Desk classification?
`classify_node` validates Gemini structured JSON responses against a strict Pydantic schema (`ClassificationDecision`: 7 fixed classes, bounded `confidence` `[0.0, 1.0]`, and `reason`). If validation raises a `ValidationError` or confidence falls below `SUPPORT_TRIAGE_THRESHOLD` (`0.65`), the ticket automatically routes to `triage_queue` with status `needs_triage` rather than guessing an automated fix.

### 23. How do you prevent prompt-injection attacks arriving through Telegram, Slack, or Email?
Every external channel enforces four gates in `backend/support/service.py` and `security.py`: (1) fail-closed allowlists from `.env`, (2) deduplication + per-sender hourly rate limiting, (3) `detect_untrusted_injection()` which wraps untrusted text as data-only and flags injection/SQL-drop/secret-dump/`approve ticket` commands immediately into `status='flagged'` with zero downstream execution, and (4) `sanitize_channel_reply()` which strips tokens, DB URLs, raw SQL, and tracebacks from every reply.

### 24. How are follow-up developer replies handled in Telegram/Email/Slack without duplicate tickets?
Each inbound payload generates both a unique `external_message_id` (used for strict idempotent deduplication via a unique `(channel, external_message_id)` index) and a stable `thread_id` (Slack `channel:thread_ts`, Email `In-Reply-To`/`References` root, or Telegram `chat_id:topic_id` / `reply_to_message_id`, including replies to the bot's own reply IDs stored in `channel_metadata`). Clean follow-up messages append to `thread_followups` and log `THREAD_FOLLOWUP` in `audit_log` under the existing ticket.

---

### 25. What happens if the Coding Agent writes a wrong or broken fix?
First, edits only touch an ephemeral `fix/<ticket-id>-<slug>` git worktree — `main` and the operator's working directory stay untouched. Second, `run_tests` catches failures immediately, feeds the redacted test output back to `edit` for at most `2` retries, and if tests still fail after `2` retries, refuses to mark the PR ready — opening a draft PR explicitly labeled **`tests failing`** so a human sees exact failure logs instead of a silent regression.

### 26. Why does the Coding Agent use git worktrees/temp clones instead of editing the checked-out repository directly?
A shared checkout can contain uncommitted developer work or leave partial edits behind if a crash occurs. `create_isolated_workspace()` verifies `git status --porcelain` is clean, checks out a dedicated `fix/*` branch inside an OS temp folder via `git worktree add`, deletes the temp directory in a `finally` block, and refuses all writes on `main`.

### 27. Why disallow a free bash terminal and restrict the Coding Agent to allowlisted tools?
Free bash access turns any prompt injection inside a ticket, issue comment, or repository file into arbitrary command execution (`cat .env`, `curl`, `rm`). FixDesk provides only path-confined file tools, `shell=False` test commands whitelisted in `projects.yaml`, and scoped `git_*`/`create_pr` wrappers.

### 28. How do you verify a Coding Agent fix actually fixes the reported bug instead of deleting tests?
The LangGraph workflow inserts a **`TestFirst`** node before **`Edit`**: it first finds or adds a failing reproduction test and confirms `baseline_test_passed=False`. Only after observing the baseline failure does it edit the implementation and verify `final_test_passed=True`, reporting both outputs side-by-side in the PR body and UI.

### 29. How do protected files and change-size caps limit blast radius?
`backend/coding_agent/policy.py` blocks reads on `.env*`/keys and blocks writes on `.env*`, CI workflows (`.github/workflows/**`, `.gitlab-ci.yml`), dependency lockfiles (`package-lock.json`, `poetry.lock`), auth/security files, destructive SQL migrations (`DROP`/`TRUNCATE`), and custom `protected_paths`, while `enforce_change_limits()` stops PRs exceeding `max_files_changed` (`4`) or `max_lines_changed` (`120`) as `needs_human`.

### 30. How do you ensure `run_tests` cannot exfiltrate `.env` secrets or mutate production databases?
`AllowlistedCodingTools.run_tests()` invokes only `projects.yaml` `test_commands` via `shlex.split` + `subprocess.run(..., shell=False)` with a freshly constructed environment containing only minimal OS variables (`PATH`, `HOME`, `TMPDIR`, `LANG`, `PYTHONDONTWRITEBYTECODE=1`) and optional `fixdesk_test` DB URL — stripping `GOOGLE_API_KEY`, `GITHUB_TOKEN`, `TELEGRAM_BOT_TOKEN`, and production `DATABASE_URL`.

### 31. How do you verify `GITHUB_TOKEN` has least-privilege scope before running?
`verify_github_token_scope()` queries `GET /repos/{owner}/{repo}` and `GET /user/repos` at preflight: it refuses any token with `permissions.admin=True` / `maintain=True`, refuses missing `push` rights, and refuses tokens accessible across multiple repositories — requiring a fine-grained PAT scoped exclusively to this single allowed repo (`kainth4092/fixdesk`).

### 32. Why can the Coding Agent never merge its own Pull Request?
FixDesk intentionally omits any merge tool or endpoint from `AllowlistedCodingTools` and `GitHubPrClient`, blocks `main` pushes in both `git_commit` and `git_push`, and requires fine-grained PAT scope limited to `Contents: Read/Write` + `Pull requests: Read/Write` on the single allowed repo so human review is mandatory.

### 33. How does Phase 3 prevent unexpected LLM quota exhaustion during retry loops?
Every `plan`, `test_first`, and `edit` step calls `check_budget_available()` before invoking the model and `record_ai_usage()` afterward via `backend/cloud/budget.py`. Once `AI_DAILY_REQUEST_LIMIT` or `AI_DAILY_TOKEN_LIMIT` is hit, execution halts immediately with `status="budget_exceeded"` and displays the exact stop reason in the ticket UI.

### 34. How could you swap in an external CLI coding agent later without rewriting Support Desk?
`backend/coding_agent/adapter.py` defines the narrow `CodingAgentAdapter` interface (`run_ticket(...) -> CodingAgentResult`). Support Desk calls `get_coding_agent_adapter()`, defaulting to `LangGraphCodingAgent`, so any future headless CLI adapter can plug in cleanly while preserving identical audit logging and UI rendering.

---

### 35. How does FixDesk protect the Web UI approval endpoints without adding a heavy user database?
`backend/auth.py` implements single-user operator auth using Python stdlib `hashlib.scrypt` (`ADMIN_PASSWORD_HASH` in `.env`), `HMAC-SHA256`-signed `httpOnly`, `SameSite=Lax` session cookies (`SESSION_SECRET`), a per-session `X-CSRF-Token` header verified on all mutations, and a sliding-window login rate limiter (`429` after 5 failed attempts in 60s), while keeping read-only views accessible.

### 36. Why can a chat channel message or webhook never approve a ticket, even if an admin sends `"approve"` from their verified phone?
Channel messages carry no browser `httpOnly` cookie or CSRF token and are always treated as untrusted input. `detect_untrusted_injection` flags channel `"approve"` commands cleanly without altering ticket state, `POST /support/messages` returns `HTTP 403` for approval actions, and `/support/tickets/{id}/approve` enforces both an authenticated Web UI session and CSRF header—forcing the reviewer to inspect the diff and before/after screenshots before approving.

### 37. How does FixDesk prevent cross-site request forgery (CSRF) on approve/reject actions?
When `/auth/login` or `/auth/me` issues or verifies a session cookie, a cryptographically random per-session `csrf_token` is embedded inside the HMAC-signed session payload. Every mutating request must echo that token in the `X-CSRF-Token` request header (`require_operator_csrf` validates it in constant time with `hmac.compare_digest`, rejecting mismatches with `HTTP 403`).

### 38. How does Phase 4 verify UI fixes before human approval?
`backend/verification/verifier.py` checks out clean temporary worktrees for `base_branch` and `fix/*`, starts both frontends on free ephemeral localhost ports (`TESTING=1`, sanitized environment, test data only), and executes `playwright_runner.mjs` (`playwright` + `@axe-core/playwright`) at `390px` and `1440px` to capture before/after PNGs, console errors, HTTP `>=400`/failed requests, horizontal overflow, and WCAG AA accessibility violations.

### 39. What happens if Playwright or Axe finds a console error or accessibility violation?
The verifier sets `passed = False`, stores the evidence (`console_errors`, `failed_requests`, `axe_violations`, screenshots) under `./data/verifications/<ticket_id>/`, moves the ticket status to **`verification_failed`** (explicitly clearing any `approval_token` so it can never appear as `fix_ready`), logs `VERIFICATION_FAILED` in `audit_log`, and sends a concise failure reply on the original thread.

### 40. Why store screenshots in `./data/verifications/` instead of PostgreSQL/RDS or git?
Binary PNG screenshots bloat git history and relational backups, and keeping large blobs in low-cost RDS adds unnecessary storage/network overhead. Storing PNGs and `report.json` in a git-ignored local directory outside the repository source tree—served read-only with strict filename sanitization (`resolve_evidence_file`)—keeps databases small and clean while surfacing before/after visuals directly in the UI.

### 41. How does Playwright verification avoid leaking `.env` secrets or personal customer data?
Isolated verification servers start with `_sanitized_server_env()`, which strips `GOOGLE_API_KEY`, `GITHUB_TOKEN`, `TELEGRAM_BOT_TOKEN`, `SESSION_SECRET`, and production `DATABASE_URL`, setting `TESTING=1` and pointing only at `fixdesk_test` / synthetic fixture data. Additionally, `playwright_runner.mjs` and `storage.py` run dual secret redaction over all captured errors, logs, and `report.json`.

### 42. How does FixDesk detect when a human merges a PR on GitHub when running on a laptop with no public URL?
`PrPollerWorker` (`backend/coding_agent/pr_poller.py`) polls the GitHub Pulls API every `60` seconds—but queries GitHub **only** while at least one FixDesk ticket still has an open PR (`investigating`, `verification_failed`, `fix_ready`, `approved`). When `merged=True` or `state=closed` is observed, it transitions the ticket to `merged`/`closed`, records `audit_log`, and posts the final channel reply.

### 43. How is the optional `/webhooks/github` handler secured and kept safe in local/EC2 environments?
When `GITHUB_WEBHOOK_SECRET` is unset, `POST /webhooks/github` remains disabled (`HTTP 503`). When configured, it computes the HMAC-SHA256 digest over raw request bytes, compares against `X-Hub-Signature-256` with `hmac.compare_digest` (`403` on mismatch), processes only merge/close state updates, and still forbids webhooks from approving tickets.

### 44. What does `AUTO_MERGE_ON_APPROVAL` do and what is its safe default?
It defaults strictly to **`false`**, meaning Web UI approval marks the PR accepted in GitHub (`post_pr_comment`), updates status to `approved`, and notifies the channel while a human clicks Merge on GitHub. Only if an admin explicitly enables `AUTO_MERGE_ON_APPROVAL=true` in config **and** GitHub check-runs/commit statuses all pass does FixDesk call `merge_pull_request` after human UI approval.

---

## Phase 5: Security, Scaling, Cost & Failure Handling (15 Questions)

### 45. Why did FixDesk adopt the Microsoft 365 Agents SDK pattern instead of the legacy Bot Framework SDK?
Microsoft officially archived the legacy `botbuilder-*` Bot Framework SDK (servicing ended December 31, 2025) and recommends the **Microsoft 365 Agents SDK** (`microsoft-agents-hosting-core`, `microsoft-agents-activity`, `microsoft-agents-authentication-msal`). Our `TeamsAdapter` verifies Entra ID / Bot Connector RS256 JWKS JWTs (`aud`, `iss`, `tid`, `exp`) using `PyJWT` + `cryptography`, enforces fail-closed allowlists, and remains disabled (`503`) unless Teams credentials exist in `.env`.

### 46. How do you ensure the AI Dev Teammate can NEVER deploy code to production?
FixDesk implements three redundant barriers: (1) `projects.yaml` loader (`validate_allowed_deploy_env`) throws a `ValueError` if `"prod"`, `"production"`, or `"live"` is configured; (2) `deploy_agent_node` immediately rejects production deploy messages without issuing an `approval_token`; and (3) `trigger_staging_deploy` / `POST /support/tickets/{id}/approve` raise `ProductionDeployForbiddenError` (`403`) for any target other than `"staging"`, plus default to `STAGING_DEPLOY_DRY_RUN=true`.

### 47. Why use `workflow_dispatch` on a protected GitHub Environment instead of storing SSH keys or cloud credentials inside FixDesk?
Holding SSH keys or deploy secrets inside the support app makes it a high-value lateral-movement target. Dispatching `workflow_dispatch` with a single-repo fine-grained PAT (`Actions` / `Contents` scope, zero admin) delegates the actual deploy to GitHub Actions' `staging` environment where GitHub enforces required human reviewers and environment-scoped OIDC credentials.

### 48. How does FixDesk prevent webhook replay attacks on both GitHub and Microsoft Teams?
Every verified webhook delivery passes through `check_and_record_webhook_delivery` (`backend/hardening.py`). It checks timestamp freshness (`<= 300s` when provided) and atomically inserts `(source, delivery_id)` (`X-GitHub-Delivery` or Teams Activity `id`) into a PostgreSQL primary-key table `webhook_deliveries` (`ON CONFLICT DO NOTHING`), rejecting duplicate deliveries with `409 Conflict`.

### 49. How are multiple repositories isolated from each other in `projects.yaml` and PostgreSQL?
Each entry in `projects.yaml` defines its own `local_path`/`clone_url`, `test_commands`, `protected_paths`, `allowed_channels`, `allowed_senders`, `allowed_deploy_env`, and `github_token_env` (env var name only; raw tokens are rejected at load time). Messages map by channel first and keywords second (flagging ambiguous matches to `needs_triage`), tickets carry `target_project`, Code RAG queries filter `WHERE project = %s`, and `AllowlistedCodingTools` / `resolve_safe_path` confine edits strictly inside the target worktree.

### 50. How does RBAC prevent privilege escalation while keeping Phase 4 UX fast?
Session tokens signed with `HMAC-SHA256` embed `role` (`viewer`, `reviewer`, `admin`). FastAPI's `require_role(...)` dependency always runs `require_operator_csrf` (cookie check + constant-time `X-CSRF-Token` check + API sliding-window rate limiter) before verifying role membership—blocking `viewer` on all mutations (`403`), restricting `reviewer` from changing channels/Kill Switch/repo config (`403`), and recording username + role on every `audit_log` row.

### 51. What happens when a third-party channel delivery or classification crashes unexpectedly?
Rather than silently dropping inbound incidents, `ChannelManager._handle_incoming` and `/api/teams/messages` catch unexpected failures, redact secrets (`redact_secrets`), and insert the payload + error context into the PostgreSQL `dead_letter_queue` table. An `admin` can inspect `/ops/dlq` in the UI and click **Retry** (re-ingesting cleanly once the transient outage clears) or **Dismiss**.

### 52. How does the UI Kill Switch work during an active incident or runaway loop?
Toggling **Kill Switch** (`POST /ops/kill-switch`, `admin` + CSRF) writes `enabled=true` to `system_settings` and logs `KILL_SWITCH_ENABLED` in `audit_log`. Before executing `/chat`, Coding Agent worktrees, Playwright verification, or Staging deploys, `assert_agents_not_paused()` raises `KillSwitchActiveError` (`503`), while `/healthz`, `/readyz`, read-only views, and the admin resume endpoint remain active so operators never lock themselves out.

### 53. How does FixDesk handle Gemini `429 ResourceExhausted` rate limits cleanly without crashing user workflows?
All Gemini Developer API and Vertex AI calls (`local_impl.py`, `gcp_ai.py`, `nodes.py`, `support_nodes.py`) execute inside `retry_with_backoff` (exponential backoff for transient network/429 errors). If quota remains exhausted, `GeminiRateLimitError` is caught cleanly at the agent layer so Support Desk falls back to deterministic heuristic routing/synthesis and surfaces clear status rather than leaking stack traces.

### 54. How do daily request, token, and USD cost budgets work together in `backend/cloud/budget.py`?
Every LLM/embedding call checks `check_budget_available()` first and updates `data/.budget_state.json` via `record_ai_usage()` afterward, computing both token totals and estimated USD cost (`AI_COST_PER_1M_INPUT_TOKENS_USD` / `OUTPUT`). Crossing `AI_BUDGET_WARN_RATIO` (`0.8`) triggers a UI warning banner (`alert_level="warning"`), while exceeding `AI_DAILY_REQUEST_LIMIT`, `AI_DAILY_TOKEN_LIMIT`, or `AI_DAILY_COST_LIMIT_USD` raises `BudgetExceededError` (`alert_level="exceeded"`) and pauses live AI calls until the UTC/local date rolls over.

### 55. Why use structured redacted JSON logs (`JsonRedactingFormatter`) in productionization?
Plain multi-line logs break log aggregators (Cloud Logging, Datadog, CloudWatch) and risk leaking `GITHUB_TOKEN`, Slack tokens, or Postgres URLs from exception messages. `JsonRedactingFormatter` emits single-line structured JSON (`timestamp`, `level`, `logger`, `message`, extra context) while scrubbing every string field with `redact_secrets()`.

### 56. What is the difference between `/healthz` and `/readyz`?
`/healthz` is a zero-dependency process liveness probe returning `200 {"status": "alive"}` so orchestrators only restart hung processes. `/readyz` verifies PostgreSQL connectivity (`503` if DB is down), `pgvector` readiness, daily budget status, and Kill Switch state (`"paused"` when Kill Switch is active) so load balancers stop routing work to unready instances without crashing containers.

### 57. Why are `MemorySaver` checkpoints and `.env` auth hashes flagged as scaling limits in `ROADMAP.md`?
Both are intentionally lightweight for a single-node / laptop workbench: `MemorySaver` stores graph pause state in one Python process's RAM, and `.env` scrypt hashes support a small known operator roster (`viewer`, `reviewer`, `admin`). Scaling to multiple horizontal backend replicas requires PostgreSQL-backed LangGraph checkpoints (`PostgresSaver`) and enterprise OIDC/SSO identity mapping.

### 58. How do you prevent prompt injection or malicious PR diffs from modifying CI/CD or security rules?
Two layers enforce containment: `detect_untrusted_injection` blocks prompt overrides and channel approval commands at intake, and `AllowlistedCodingTools` / `check_protected_write` blocks the Coding Agent from reading `.env*`/keys or writing `.github/workflows/**`, dependency lockfiles, auth/security files, or destructive SQL (`DROP`/`TRUNCATE`) regardless of what the ticket or retrieved code says.

### 59. How do you verify dependency and secret hygiene continuously before releasing?
Frontend dependencies are audited with `npm audit` (resolving `cross-spawn` via `npm audit fix` to `0 vulnerabilities`), Python backend dependencies in `backend/requirements.txt` are verified with `pip-audit` (`No known vulnerabilities found`), and `scripts/secret_scan.py` scans both tracked files and git commit history to ensure zero API keys, PATs, or `.env` files enter version control.
