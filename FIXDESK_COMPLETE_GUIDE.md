# FixDesk Complete System, Cloud & Interview Guide (`FIXDESK_COMPLETE_GUIDE.md`)

> **What this document is:** A complete, beginner-friendly yet production-accurate guide to everything built in **FixDesk**—what each cloud & AI piece does, how AWS and GCP connect together for free, exact **RAG** and **LLM (`temperature`, retries, prompts)** details, real production bugs we solved, and **Senior Engineer Interview Questions & Answers**.

---

## 1. The 30-Second Elevator Pitch (What We Built)

**FixDesk** is an **AI Operations & Analytics Workbench** that lets operators:

1. **Ask plain-English questions (`01 Analysis`)** over large datasets (46,105+ rows in BigQuery) and policy documents (RAG in PostgreSQL `pgvector`), showing verified SQL, BigQuery Job IDs, dry-run byte estimates, and citations in an Evidence panel.
2. **Triage & fix data/code issues safely (`02 Support`)** via a **Human-in-the-Loop (HITL)** LangGraph workflow: it investigates issues, tests SQL patches in an isolated **BigQuery Sandbox** (`fixdesk_sandbox.sales_sandbox`), pauses at an approval gate (`approval_token`), and commits to production only after human confirmation—recording every action in `audit_log`.
3. **Audit data quality (`03 Quality`)** via a **PySpark** cleaning pipeline (`reviews.csv` -> Parquet -> BigQuery).
4. **Search documents (`04 Docs`) & codebases (`05 Projects`)** with **Secret-Safe Hybrid RAG** (AST chunking + `pgvector` HNSW + PostgreSQL full-text search).

---

## 2. End-to-End Architecture (How Everything Connects Today)

```mermaid
flowchart LR
    U["User Browser (http://54.159.192.36)"] -->|Port 80| C["Caddy Reverse Proxy (Docker on EC2)"]
    C -->|"/* & /api/chat/stream"| FE["Next.js 16 Frontend (:3000)"]
    C -->|"/backend/*"| BE["FastAPI + LangGraph + MCP (:8000)"]
    FE -->|"/api/chat/stream -> http://backend:8000"| BE

    BE -->|"Tickets, Audit Log, Docs RAG, Code RAG"| RDS[("AWS RDS PostgreSQL 18.3 + pgvector 0.8.1")]
    BE -->|"Analytics SQL & Sandbox CTAS (ADC)"| BQ[("GCP BigQuery Sandbox (fixdesk & fixdesk_sandbox)")]
    BE -->|"LLM & 768-D Embeddings (GOOGLE_API_KEY)"| GEM["Google AI Studio (Gemini 3.5 Flash Lite & Embedding 2)"]
```

### Why Multi-Cloud (AWS + GCP + Google AI Studio)?

Instead of paying for expensive managed services on one cloud, we combined the best **zero-cost / free-credit** pieces of each platform:

| Layer                            | Where It Runs        | Service / Tool Used                                                                                                      | Monthly Out-of-Pocket Cost                                                           |
| :------------------------------- | :------------------- | :----------------------------------------------------------------------------------------------------------------------- | :----------------------------------------------------------------------------------- |
| **Web UI + Reverse Proxy + API** | **AWS**              | **EC2 `t3.micro`** (`Ubuntu 24.04`, `20 GiB gp3`, `2 GiB` swap) running Docker Compose (`Caddy` + `Next.js` + `FastAPI`) | **$0** (covered by AWS Free Tier / `$100–$200` Free Plan credits)                    |
| **Transactional DB & Vectors**   | **AWS**              | **RDS PostgreSQL 18.3** (`db.t3.micro` Single-AZ, `20 GiB gp2`, `pgvector 0.8.1`)                                        | **$0** (covered by AWS Free Tier / credits)                                          |
| **Analytics Data Warehouse**     | **GCP**              | **BigQuery Sandbox** (`project-6b8df428-60c1-4215-b71`, datasets `fixdesk` & `fixdesk_sandbox` in `US`)                  | **$0 forever** (no billing account linked; `10 GB` storage + `1 TB/mo` queries free) |
| **LLM & Embeddings**             | **Google AI Studio** | `gemini-3.5-flash-lite` + `gemini-embedding-2` via `GOOGLE_API_KEY` (`LLM_BACKEND=local`, `EMBEDDING_BACKEND=local`)     | **$0** (Gemini Developer API free tier; avoids Vertex AI billing)                    |
| **Cost Protection**              | **AWS + Code**       | AWS **Zero Spend Budget (`$0.01`)** + FixDesk `budget.py` (`500 req/day`) + BigQuery `dry_run` (`100 MiB` cap)           | **$0** (first 2 AWS Budgets free)                                                    |

---

## 3. AWS & GCP Explained Simply

### What is AWS doing here?

**Amazon Web Services (AWS)** provides our **always-on compute and relational/vector database**:

- **EC2 (`fixdesk-server`, `i-04c6fadaedddc8736`, `us-east-1`):** A Linux virtual server with a public IP (`54.159.192.36`) running 3 Docker containers:
  1. `fixdesk_caddy` (`caddy:2-alpine`): Listens on port `80`. Sends `/backend/*` requests to FastAPI and everything else (`/` and `/api/chat/stream`) to Next.js. Because browser requests all hit the same origin `http://54.159.192.36`, we avoid CORS problems and keep port `8000` closed to the public internet.
  2. `fixdesk_frontend`: Next.js 16 (`standalone` production build).
  3. `fixdesk_backend`: FastAPI + LangGraph + MCP server + PySpark runtime.
- **RDS (`fixdesk-db`, `us-east-1`):** Managed PostgreSQL 18.3 with `pgvector 0.8.1`.
  - **Public access = `No`:** Nobody on the internet can connect to port `5432`. Only our EC2 security group (`launch-wizard-1`) is allowed inbound on `5432` with `sslmode=require`.
  - Stores: `support_tickets`, `audit_log`, `conversations`, `messages`, `document_embeddings` (`vector(768)`), and `code_rag.*` tables.
  - Also has a dedicated read-only PostgreSQL role (`sales_readonly`) initialized by `infra/init.sql`.

### What is GCP doing here, and how does BigQuery run from inside AWS?

**Google Cloud Platform (GCP)** provides our **analytical warehouse (BigQuery)** in Sandbox mode (no billing card attached):

- Why pick **`us-east-1`** on AWS when BigQuery datasets are in **`US`**? Because AWS `us-east-1` (Virginia) is geographically right next to GCP's `US` multi-region, keeping cross-cloud BigQuery API latency very low.
- **How AWS EC2 authenticates to GCP securely (ADC — Zero JSON Key Files):**
  1. Static GCP service-account private key `.json` files are **explicitly blocked** by `backend/cloud/auth.py` (`ServiceAccountKeyBlockedError`) so keys never leak into Git or containers.
  2. On EC2, we ran `gcloud auth application-default login --no-browser` (using `--remote-bootstrap` on the laptop) and `gcloud auth application-default set-quota-project project-6b8df428-60c1-4215-b71`.
  3. In `infra/docker-compose.prod.yml`, `/home/ubuntu/.config/gcloud` is mounted **read-only (`:ro`)** into the backend container at `/home/appuser/.config/gcloud`.
  4. `backend/cloud/auth.py` sets `NO_GCE_CHECK=true` so the Google SDK running inside AWS EC2 doesn't waste 15 seconds trying to ping GCP's `169.254.169.254` metadata server.
- **Why we changed `.env` to `LLM_BACKEND=local` and `EMBEDDING_BACKEND=local`:**
  - Initially, `LLM_BACKEND=auto` saw `GCP_PROJECT_ID` + ADC and tried to route LLM calls to **Vertex AI**, which requires GCP billing.
  - We updated `backend/cloud/config.py` and `backend/cloud/factories.py` so `local` explicitly selects `GeminiApiLlmClient` and `GeminiApiEmbeddingClient` (free Google AI Studio `GOOGLE_API_KEY`) and **never** calls Vertex AI.

### How BigQuery Sandbox Mode Works (Without DML or Streaming)

BigQuery **without billing (Sandbox)** blocks:

- `INSERT`, `UPDATE`, `DELETE`, `MERGE` (DML statements)
- `insert_rows_json` (streaming inserts)

FixDesk works cleanly around every write path in `backend/cloud/gcp_bigquery.py` and `backend/cloud/sql_guard.py`:

1. **PySpark ETL (`pipelines/clean_sales.py`):**
   - Reads `data/reviews.csv` locally (`46,105` logical rows, `multiLine=True, escape='"'`).
   - Cleans data, writes `data/cleaned_sales.parquet` (`TIMESTAMP_MICROS`).
   - `BigQuerySalesStore.load_sales_from_parquet()` uploads Parquet parts via **batch load jobs** (`load_table_from_file`), mirrors to `fixdesk_sandbox.sales_sandbox` via **`copy_table`**, and loads `quality_reports` + `schema_metadata` via **`load_table_from_json`** (batch load, $0, zero streaming).
2. **Support Desk Sandbox Preview & `apply_fix` (`_execute_update_with_sandbox_fallback`):**
   - Attempts the adapted `UPDATE` query first.
   - When BigQuery rejects DML due to no billing, `is_bigquery_sandbox_dml_error()` catches it and `build_ctas_from_update()` rewrites the `UPDATE ... SET ... WHERE ...` into a dry-run-checked **`CREATE OR REPLACE TABLE ... AS SELECT CASE WHEN (...) THEN (...) ELSE ... END ...`** (CTAS) statement.
   - The human **`approval_token`** gate and PostgreSQL **`audit_log`** stay 100% intact.

---

## 4. LLM, Temperature, Prompts & Guardrails (Exact Code Numbers)

### Model Configuration (`backend/cloud/local_impl.py`, `backend/agent/nodes.py`)

- **Chat / Reasoning Model:** `gemini-3.5-flash-lite` (`LLM_MODEL` in `.env`)
- **Embedding Model:** `gemini-embedding-2` (`EMBEDDING_MODEL`, `768` dimensions)
- **LLM Client Settings (`GeminiApiLlmClient.get_chat_model`):**
  - `timeout`: **`25.0` seconds** (`30.0`s on Vertex AI)
  - `max_retries`: **`1`** inside LangChain + up to **3 attempts** with exponential backoff (`0.5s`, `1.0s`) in `invoke_messages()`
  - **Temperature Handling (Crucial Interview Detail!):**
    - `temperature` defaults to **`0.0`** (`0.0 if temperature is None else temperature`) so SQL generation, routing, and grounded checks are **deterministic** rather than creative.
    - **Exception for Gemini 3.x / 4.x:** Look at `backend/cloud/local_impl.py` (line 962):
      ```python
      if not ("gemini-3" in resolved_model or "gemini-4" in resolved_model):
          kwargs["temperature"] = 0.0 if temperature is None else temperature
      ```
      Why? Gemini 3.x/4.x models manage internal reasoning and tool-calling stability best with Google's native default temperature (`1.0`); forcing `temperature=0.0` on Gemini 3.x is explicitly avoided in code, whereas Gemini 2.x / older models get `0.0`.

### Daily AI Cost Guard (`backend/cloud/budget.py`)

- Persists daily counters to `data/.budget_state.json`:
  - `AI_DAILY_REQUEST_LIMIT` = **`500` requests/day**
  - `AI_DAILY_TOKEN_LIMIT` = **`500,000` tokens/day**
  - `AI_BUDGET_WARN_RATIO` = **`0.8`** (`80%` triggers a warning banner in `WorkbenchApp.jsx` via `GET /status`; `100%` raises `BudgetExceededError`).

### LangGraph Workflows

1. **Analysis Graph (`backend/agent/graph.py`):**
   - Flow: `START -> router -> agent (tools) -> answer -> check (groundedness)`
   - **Retry Cap:** If `check_node` detects ungrounded numbers/claims, `route_next_step()` loops back to `agent` up to **`retry_count < 2`** (max 2 retries), then exits cleanly.
   - **Memory:** `MemorySaver()` keyed by `thread_id`.
   - **Deterministic Fallback:** If `GOOGLE_API_KEY` is missing or an LLM call fails, `heuristic_route()` + `execute_sql_for_query()` keep read-only analytics working deterministically without crashing.
2. **Support Desk Graph (`backend/agent/support_graph.py`):**
   - Flow: `classify -> investigate -> propose_fix -> test_fix (retry <= 2) -> await_approval [INTERRUPT] -> apply_fix -> notify -> END`
   - Compiled with **`interrupt_before=["apply_fix"]`** so production mutations **never** execute until an operator explicitly clicks **Approve & Apply Fix → Confirm Apply** with a valid `appr_<hex>` token.

### Security & Cost Guardrails

1. **SQL Safety (`backend/cloud/sql_guard.py`):**
   - Only single **`SELECT`** or **`WITH`** statements allowed (`validate_and_sanitize_sql`).
   - Blocks comments (`--`, `/*`), multi-statement `;`, `EXTERNAL_QUERY`, `INFORMATION_SCHEMA`, and all mutation/DDL keywords (`DROP`, `DELETE`, `UPDATE`, `INSERT`, `CREATE`, `ALTER`, etc.).
   - Forces **`LIMIT <= 100`** (`LIMIT 100` appended automatically if missing).
   - Pins BigQuery tables strictly to `{project}.{BQ_DATASET}.(sales|quality_reports|schema_metadata)`.
   - Runs a **`$0` BigQuery `dry_run`** first (`use_query_cache=False`) and sets server-side **`maximum_bytes_billed`** (`BQ_MAX_BYTES_BILLED = 104,857,600` = 100 MiB).
2. **Channel & Prompt Injection Defense (`backend/support/security.py`):**
   - Scans untrusted support messages (`detect_untrusted_injection`) for prompt overrides (`"ignore all previous rules"`), DDL/DML injection, secret extraction, and fake `/approve` commands—flagging the ticket while preserving audit records.
   - Sanitizes outbound replies (`redact_secrets`) to strip DB DSNs, API keys (`AIza...`, `AQ.A...`), Slack tokens (`xoxb-`, `xapp-`), raw SQL, and stack traces.

---

## 5. RAG Implementation Details (Document RAG + Codebase RAG)

FixDesk actually implements **two specialized RAG systems** in AWS RDS PostgreSQL (`pgvector`), separated by schema so source code never leaks into customer-facing document search:

### A. Document RAG (`04 Docs`, `pipelines/ingest_docs.py` & `backend/rag/retrieval.py`)

1. **Supported Formats:** `.md`, `.txt`, and `.pdf` (extracted page-by-page via `pypdf.PdfReader`).
2. **Semantic + Sliding-Window Chunking (`chunk_sections`):**
   - First splits Markdown by `#`, `##`, `###` headings (`parse_document_sections`) so section context isn't lost.
   - Splits sections larger than **`max_chunk_chars = 600`** with **`overlap = 60` characters** (10% overlap so facts at boundary sentences aren't cut in half).
   - Prepends each section's `title` onto the chunk text (`f"{title}\n{chunk_text}"`) for stronger semantic context.
3. **Embeddings (`backend/rag/embeddings.py`):**
   - Model: **`gemini-embedding-2`** (`768` dimensions, L2-normalized).
   - Offline/Test Mode: `deterministic_fallback_embedding()` uses SHA-256 + MD5 slot hashing to produce unit-normalized 768-D vectors without hitting external APIs.
4. **Vector Storage & Retrieval (`PgVectorStore`):**
   - Table: `public.document_embeddings` (`embedding vector(768)`).
   - Similarity metric: **Cosine distance `<=>`** converted to similarity score:
     `ROUND((1 - (embedding <=> query_vec))::numeric, 4) AS similarity`
   - Default **`top_k = 3`** (clamped `1..20`).

### B. Secret-Safe Codebase RAG (`05 Projects`, `project_init/`)

1. **AST Chunking (`project_init/chunker.py`):**
   - Uses **`tree-sitter`** (`tree-sitter-python`, `tree-sitter-javascript`) to split by real syntax nodes (functions, classes, components) with exact 1-based `(start_line, end_line)` and extracted `imports` JSONB.
   - Falls back to line-based windowing (`overlap = 10` lines) for unsupported files.
2. **4-Layer Secret Protection (`project_init/security.py`):**
   - Path/glob + `.gitignore` filtering (`pathspec`) skips `.env*`, keys, certs, binaries, and files > `512 KB` (`CODE_RAG_MAX_FILE_BYTES=524288`).
   - Regex + Shannon entropy (`CODE_RAG_ENTROPY_THRESHOLD=3.6`) + optional `gitleaks` check blocks risky files before parsing and logs metadata-only rows in `code_rag.skipped_files`.
   - Per-chunk check before embedding + `redact_secrets()` on outputs.
   - **Privacy Guard (`projects.yaml`):** `cloud_index_allowed: false` blocks any project code/summaries from ever being sent to cloud vector/LLM backends unless explicitly enabled.
3. **Hybrid Retrieval (`infra/code_rag_schema.sql` & `project_init/retriever.py`):**
   - Stores chunks in `code_rag.code_chunks` with **both** an **HNSW vector index** (`vector_cosine_ops`) and a **`TSVECTOR` GIN full-text search index** (`to_tsvector('simple', ...)`).
   - `ask_codebase()` fetches hybrid candidates (`limit=max(top_k*2, 12)`), reranks (`_rerank_chunks`), gates lexical/semantic relevance (`score >= 0.42` or token overlap), and returns `"not found in the indexed code"` when ungrounded.

---

## 6. Real Engineering Bugs We Caught & Fixed During Build & Cloud Deploy

1. **Docker Debian Trixie Breaking PySpark Java 17:** `python:3.11-slim` updated to Debian 13 (Trixie), removing `openjdk-17-jre-headless`. Fixed by pinning `infra/Dockerfile.backend` to `python:3.11-slim-bookworm`.
2. **Next.js `t3.micro` OOM / Swap Thrash Freeze:** `t3.micro` has 909 MiB RAM; Next.js 16 Turbopack + parallel workers stalled during `npm run build`. Fixed by adding `2 GiB` `/swapfile` on EC2 + `LOW_MEMORY_BUILD=1` (`cpus: 1`, `workerThreads: false`) + `NODE_OPTIONS="--max-old-space-size=640"` + `--webpack` in `infra/Dockerfile.frontend` and `frontend/next.config.js`.
3. **Caddy Reverse Proxy vs Next.js `/api/chat/stream` Route:** Proxying `/api/*` directly to FastAPI would break Next.js's own `/api/chat/stream` SSE route handler. Fixed by routing **`/backend/*`** (`NEXT_PUBLIC_API_URL=/backend`) to FastAPI (`8000`) via Caddy `handle_path /backend/*`, leaving `/api/chat/stream` on Next.js (`3000`, which calls `BACKEND_URL=http://backend:8000` internally)—zero CORS and strict CSP preserved.
4. **No-Billing `LLM_BACKEND=local` Fallback Bug:** `LLM_BACKEND=local` previously fell back to `auto` -> `VertexLlmClient` when `GCP_PROJECT_ID` was set. Fixed `config.py` and `factories.py` to honor `local` via `GeminiApiLlmClient`.
5. **BigQuery CSV Multi-Line Quoting:** `bq load` failed on embedded newlines/quotes in `data/reviews.csv`; PySpark (`multiLine=True, escape='"'`) + Parquet (`TIMESTAMP_MICROS`) load jobs ingested all `46,105` rows cleanly.

---

## 7. Senior Engineering Interview Questions & Model Answers

### Architecture & Multi-Cloud

**Q1. Why did you split FixDesk across AWS EC2, AWS RDS, GCP BigQuery, and Google AI Studio instead of putting everything on one cloud?**

> Each cloud had a clear cost/capability sweet spot: AWS Free Plan gave us 6 months of `EC2` + managed `RDS PostgreSQL` (with `pgvector 0.8.1`), GCP gave us a zero-billing `BigQuery Sandbox` (`10 GB` storage + `1 TB/mo` analytical queries free), and Google AI Studio gave free-tier Gemini calls without triggering Vertex AI billing. Because `backend/cloud/interfaces.py` defines abstract interfaces (`SalesStore`, `VectorStore`, `FileStore`, `LlmClient`, `EmbeddingClient`), swapping backends is an environment flag change, not a rewrite.

**Q2. How does your AWS EC2 container authenticate to GCP BigQuery without leaking credentials?**

> We forbid downloaded service-account private key files (`ServiceAccountKeyBlockedError` in `backend/cloud/auth.py`). On EC2 we authenticated via `gcloud auth application-default login --no-browser` (`--remote-bootstrap`), mounted `~/.config/gcloud` read-only into the backend container, and set `NO_GCE_CHECK=true` so the Google Auth SDK inside AWS EC2 never wastes 15 seconds probing GCP's metadata IP (`169.254.169.254`).

**Q3. How did you solve cross-origin (CORS) and port exposure when deploying Next.js + FastAPI on one EC2 VM?**

> We put **Caddy** in front on port `80` as a single-origin reverse proxy. FastAPI is never exposed on port `8000` publicly; the browser calls `/backend/*` on the same origin (`Caddy` strips `/backend` and proxies to `backend:8000`), while `/api/chat/stream` still goes to Next.js (`frontend:3000`), which streams SSE from `http://backend:8000` over the internal Docker bridge network.

---

### BigQuery Sandbox & Data Engineering

**Q4. BigQuery Sandbox rejects `UPDATE`/`INSERT`/`DELETE` DML and streaming inserts. How do your ETL and Support Desk still work?**

> Pipeline writes (`load_sales_from_parquet`) use Parquet batch load jobs (`load_table_from_file`), `copy_table` for the sandbox mirror, and `load_table_from_json` for `quality_reports` and `schema_metadata`—zero DML or streaming. For Support Desk data patches, `_execute_update_with_sandbox_fallback` catches Sandbox DML rejection (`is_bigquery_sandbox_dml_error`) and translates `UPDATE ... SET ... WHERE ...` into a dry-run-checked `CREATE OR REPLACE TABLE ... AS SELECT CASE WHEN ...` (CTAS) rebuild, returning the job ID and a clear UI notice while keeping the `approval_token` gate intact.

**Q5. Why didn't `bq load` on raw `reviews.csv` work directly, and how did PySpark fix it?**

> `reviews.csv` contains multi-line quoted review text that tripped `bq load` CSV quote parsing. PySpark (`master="local[*]"`) reads with `multiLine=True, escape='"'`, normalizes schema types, writes `TIMESTAMP_MICROS` Parquet, and loads strongly-typed Parquet parts into BigQuery—producing exact parity (`46,105` rows in local metadata, `fixdesk.sales`, and `fixdesk_sandbox.sales_sandbox`).

**Q6. How do you stop an LLM agent from generating an expensive or destructive BigQuery SQL query?**

> Three defense layers in `sql_guard.py` and `gcp_bigquery.py`:
>
> 1. **AST/Regex Guard (`rewrite_sql_for_bigquery`):** Allows only single `SELECT`/`WITH`, blocks comments, semicolon chaining, `INFORMATION_SCHEMA`, and all DDL/DML; clamps `LIMIT <= 100`; rewrites bare table names strictly to `{project}.{BQ_DATASET}.<table>`.
> 2. **Cost Dry-Run Gate:** Runs `QueryJobConfig(dry_run=True, use_query_cache=False)` first and rejects any query whose estimated `total_bytes_processed` exceeds `BQ_MAX_BYTES_BILLED` (`100 MiB`).
> 3. **Server-Side Cap:** Sets `maximum_bytes_billed` on execution too, so BigQuery itself aborts oversized scans.

---

### LLM, Temperature & LangGraph Agents

**Q7. What model and temperature do you use, and why do you skip setting `temperature=0.0` on Gemini 3.5?**

> We use `gemini-3.5-flash-lite` for routing, tool calling, synthesis, and groundedness checking. Our `LlmClient` abstraction defaults to `temperature=0.0` for older Gemini models to keep SQL and facts deterministic, **but explicitly omits `temperature` for `gemini-3` and `gemini-4` models** (`local_impl.py` / `gcp_ai.py`) because Gemini 3.x reasoning and tool-calling stability rely on keeping the model's default temperature (`1.0`).

**Q8. How do you prevent LLM hallucinations in analytics answers?**

> 1. The agent never guesses numbers—it executes read-only SQL (`query_sales`) or vector search (`search_docs`) tools and attaches the raw rows, SQL, BigQuery `job_id`, and `dry_run_bytes` to `sources` (rendered in the Evidence Margin panel).
> 2. `check_node` evaluates groundedness; if ungrounded, `route_next_step` retries `agent` up to `retry_count < 2`.
> 3. If the LLM quota is exceeded (`budget.py`) or offline, deterministic fallback routing + SQL synthesis still execute safely.

**Q9. How does Human-in-the-Loop work in the Support Desk agent so an AI can never silently alter production data?**

> `create_support_graph()` compiles LangGraph with `interrupt_before=["apply_fix"]` and `MemorySaver`. After `test_fix` runs the patch only in `fixdesk_sandbox.sales_sandbox`, `await_approval` creates an `appr_<hex>` token in RDS `support_tickets` and pauses. `apply_fix()` in `mcp_server/support_tools.py` rejects execution unless the operator supplies the matching token, and wraps the production status update + before/after counts + BigQuery job ID in `audit_log`.

**Q10. How do you defend against prompt injection in Support Desk tickets (Slack/Email/Web)?**

> `backend/support/security.py` runs `detect_untrusted_injection()` before agent triage—detecting instruction overrides, `DROP/TRUNCATE/DELETE`, secret-extraction prompts, and spoofed `/approve` commands. Flagged tickets are quarantined from auto-remediation while preserved for audit, and all outbound replies pass through `redact_secrets()`.

---

### RAG & DevOps Troubleshooting

**Q11. Why did you choose `max_chunk_chars=600` and `overlap=60` for Document RAG, and Tree-sitter AST for Codebase RAG?**

> Policy docs (`Markdown`/`PDF`) have short rules; splitting by Markdown headings first (`parse_document_sections`) and windowing to `600` chars with `60`-char overlap keeps individual policy clauses self-contained in `top_k=3` retrieval without losing sentences across boundaries, and prepending section titles boosts cosine matching. For source code, fixed character windows break functions and lose line numbers, so `tree-sitter` parses real Python/JS AST symbols (`start_line`–`end_line`) into a separate `code_rag` schema with hybrid `HNSW` vector + `TSVECTOR` GIN search.

**Q12. How do you guarantee no `.env` secret or API key is ever indexed into RAG or leaked to cloud APIs?**

> Defense in depth: `pathspec` + `.gitignore` excludes `.env*`/keys/binaries; pre-parse secret scanning (regex + Shannon entropy `>= 3.6`) logs only filenames/rules to `code_rag.skipped_files`; `check_chunk_security()` scans every chunk before embedding; `redact_secrets()` scrubs outputs; and `cloud_index_allowed: false` in `projects.yaml` enforces `CloudPrivacyError` if a cloud backend is ever active.

**Q13. What happened when building Docker on AWS EC2 `t3.micro` (`909 MiB` RAM), and how did you debug and fix it?**

> Checking `free -h` showed `Swap: 0B` and `554Mi` available RAM, so Next.js 16 Turbopack stalled/froze the VM during `next build`. Adding a persistent `2 GiB` `/swapfile` plus configuring `next.config.js` (`experimental: { cpus: 1, workerThreads: false }` when `LOW_MEMORY_BUILD=1`) and `Dockerfile.frontend` (`--webpack` + `NODE_OPTIONS="--max-old-space-size=640"` + `RAYON_NUM_THREADS=1`) resolved the memory spike cleanly.

**Q14. How do you keep automated tests fast, deterministic, and offline (`86 passed`)?**

> `tests/conftest.py` forces `fixdesk_test` locally and resets backend flags (`STORAGE_BACKEND=local`, `VECTOR_BACKEND=local`, `LLM_BACKEND=gemini_api`, clearing `GOOGLE_API_KEY`) unless `RUN_LIVE_GCP_TESTS=1` is set. Contract tests in `tests/test_gcp_migration.py` use lightweight in-memory BigQuery/GCS test doubles to verify SQL guardrails, dry-run byte limits, CTAS fallback, ADC blocking, and daily AI budget enforcement in seconds.
