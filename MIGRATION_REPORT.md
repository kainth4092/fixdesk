# Hybrid Google Cloud Migration Report (`MIGRATION_REPORT.md`)

**Date**: 2026-11-30  
**Architecture Mode**: BigQuery Sandbox Hybrid (No-Billing GCP Project `project-6b8df428-60c1-4215-b71`) — Laptop Runtime (Next.js frontend, FastAPI backend, LangGraph agents, MCP server, local PySpark ETL, PostgreSQL + `pgvector` for tickets/audit log/docs/code RAG, local file store, Gemini Developer API via `GOOGLE_API_KEY`) + BigQuery Sandbox (`fixdesk`, `fixdesk_sandbox`). Zero Cloud Storage, Vertex AI, Secret Manager, Dataproc, Cloud Run, GCE VMs, or billing-enabled services.

---

## 1. Installed & Verified SDK Matrix

| Package | Installed Version | Role |
| :--- | :--- | :--- |
| `google-genai` | `3.6.1` | Unified Gemini SDK (`genai.Client(vertexai=True, project=..., location=...)`) |
| `langchain-google-genai` | `4.5.1` | `ChatGoogleGenerativeAI(..., vertexai=True)` & `GoogleGenerativeAIEmbeddings(..., vertexai=True)` |
| `google-cloud-bigquery` | `3.47.0` | BigQuery dry-run, `maximum_bytes_billed`, parameterized queries, Parquet load jobs, `VECTOR_SEARCH` |
| `google-cloud-storage` | `3.17.2` | Cloud Storage `raw/`, `clean/`, `docs/` bucket object operations via ADC |
| `google-auth` | `2.62.2` | `google.auth.default()` ADC credential detection without service-account JSON key files |

---

## 2. Stages Completed

- **Stage 1 — Dependency Install & Abstraction Layer**:
  - Updated `backend/requirements.txt` and `requirements.txt`; installed `google-cloud-bigquery==3.47.0` and `google-cloud-storage==3.17.2`.
  - Created `backend/cloud/` (`config.py`, `interfaces.py`, `sql_guard.py`, `local_impl.py`, `factories.py`, `__init__.py`) defining `SalesStore`, `VectorStore`, `FileStore`, `LlmClient`, and `EmbeddingClient`.
- **Stage 2 — ADC-Only Auth**:
  - Implemented `backend/cloud/auth.py` (`load_adc_credentials`, `check_adc_status`) enforcing `google.auth.default()` and blocking static service-account JSON key files (`ServiceAccountKeyBlockedError`).
- **Stage 3 — GCS `FileStore`**:
  - Implemented `backend/cloud/gcp_storage.py` (`GcsFileStore`) for `raw/`, `clean/`, and `docs/` prefixes, including PySpark Parquet folder uploads (skipping `_SUCCESS`) and local staging downloads.
- **Stage 4 — Laptop PySpark ETL -> GCS Parquet -> BigQuery Load**:
  - Updated `pipelines/clean_sales.py` to keep `master="local[*]"`, read CSVs and upload cleaned Parquet via `FileStore`, and load `sales`, `sales_sandbox`, `quality_reports`, and `schema_metadata` via `SalesStore`.
- **Stage 5 — BigQuery `SalesStore` & Support Sandbox Isolation**:
  - Implemented `backend/cloud/gcp_bigquery.py` (`BigQuerySalesStore`) enforcing single-`SELECT` validation, `LIMIT <= 100`, dataset pinning (`BQ_DATASET`), `$0` dry-run byte gating (`BQ_MAX_BYTES_BILLED=104857600`), `maximum_bytes_billed`, and `BQ_SANDBOX_DATASET` Support Desk previews while keeping `support_tickets` and `audit_log` in local PostgreSQL (`mcp_server/support_tools.py`, `mcp_server/tools.py`).
  - Added BigQuery Standard SQL dialect adaptation in `backend/agent/nodes.py` and `backend/agent/support_nodes.py`.
- **Stage 6 — Vertex AI LLM/Embeddings & Daily Budget Guard**:
  - Implemented `backend/cloud/gcp_ai.py` (`VertexLlmClient`, `VertexEmbeddingClient`) with ADC, retry/backoff, and timeouts.
  - Implemented `backend/cloud/budget.py` persisting daily request/token counters to `data/.budget_state.json`, exposed in `GET /status` (`backend/main.py`) and rendered as an amber/seal warning banner in `frontend/components/WorkbenchApp.jsx`.
- **Stage 7 — BigQuery Vector Search**:
  - Implemented `backend/cloud/gcp_vector.py` (`BigQueryVectorStore` & `BigQueryCodeVectorStore`) using 768-D `ARRAY<FLOAT64>`, `CREATE VECTOR INDEX ... OPTIONS(index_type = 'IVF', distance_type = 'COSINE')`, and `VECTOR_SEARCH(...)`, plus optional `DOCUMENT_RAG_BACKEND=vertex_rag_engine` hook, wired into `pipelines/ingest_docs.py` and `backend/rag/retrieval.py`.
- **Stage 8 — Codebase Privacy Guard**:
  - Set `cloud_index_allowed: false` in `projects.yaml` and `project_init/config.py`; enforced cloud refusal in `backend/cloud/factories.py`, `backend/cloud/config.py` (`cloud_allowed_scope`), `backend/rag/embeddings.py`, `project_init/indexer.py`, `project_init/retriever.py`, `project_init/summarizer.py`, `mcp_server/code_tools.py`, and `backend/main.py`.
- **Stage 9 & 10 — Cost Safety, Cleanup & Documentation**:
  - Created `COST_NOTES.md`, `CLEANUP.md`, `scripts/gcp_inventory.py`, `scripts/gcp_setup.md`, and `scripts/gcp_setup.py`.
  - Updated `.env.example`, `USAGE.md`, `ARCHITECTURE.md`, `EXPLAIN.md`, and `INTERVIEW_QA.md` (10 GCP Q&As added).
- **Stage 11 — Automated Verification**:
  - Added `tests/test_gcp_migration.py` covering factory switching, `FileStore` local/GCS contracts, ADC & service-account key blocking, BigQuery SQL/dry-run/bytes caps, Parquet load & `BQ_SANDBOX_DATASET` isolation, `BigQueryVectorStore`, AI daily budget warning/blocking, `cloud_index_allowed: false` privacy enforcement, and print-only scripts.

---

## 3. Active No-Billing Configuration & Sandbox Fixes

- **`.env` Active Backend Flags**:
  - `GCP_PROJECT_ID=project-6b8df428-60c1-4215-b71`
  - `STORAGE_BACKEND=gcp` (`BigQuerySalesStore` targeting `fixdesk` and `fixdesk_sandbox` in `US`)
  - `FILE_STORE_BACKEND=local` (`LocalFileStore`)
  - `VECTOR_BACKEND=local` (`PgVectorStore`)
  - `LLM_BACKEND=local` (`GeminiApiLlmClient` via `GOOGLE_API_KEY`, zero Vertex AI)
  - `EMBEDDING_BACKEND=local` (`GeminiApiEmbeddingClient` via `GOOGLE_API_KEY`, zero Vertex AI)
- **BigQuery Sandbox (No-Billing) Write-Path Hardening**:
  - **Pipeline Loads**: `BigQuerySalesStore.load_sales_from_parquet()` writes `fixdesk.sales` via `load_table_from_file` (Parquet batch load jobs), mirrors `fixdesk_sandbox.sales_sandbox` via `copy_table`, and writes `fixdesk.quality_reports` + `fixdesk.schema_metadata` via `load_table_from_json` batch load jobs (zero DML, zero streaming).
  - **Sandbox Preview & Approved `apply_fix`**: `BigQuerySalesStore._execute_update_with_sandbox_fallback()` detects Sandbox DML rejection (`is_bigquery_sandbox_dml_error`) and rebuilds the target table via dry-run-checked `CREATE OR REPLACE TABLE ... AS SELECT` (`ctas_sandbox_fallback`), displaying the fallback note in Support Desk UI (`TicketDetail.jsx`) while preserving the human `approval_token` gate and PostgreSQL `audit_log`.
  - **Evidence Panel & Job Telemetry**: `BigQuerySalesStore.query_sales()`, `backend/agent/nodes.py`, and `frontend/components/Margin.jsx` propagate and render BigQuery SQL queries, `job_id`, `dry_run_bytes`, and result tables in the Evidence margin panel.
  - **Fix Applied**: Updated `backend/cloud/config.py` and `backend/cloud/factories.py` so `LLM_BACKEND=local` and `EMBEDDING_BACKEND=local` explicitly use local/Gemini Developer API instead of defaulting to `auto` -> Vertex AI when `GCP_PROJECT_ID` + ADC are present.

---

## 4. Live BigQuery Sandbox Verification Evidence (`project-6b8df428-60c1-4215-b71`)

### Dataset & Row Count Parity (`data/reviews.csv`)
| Target | Dataset Location | Verified Row Count | Parity Check |
| :--- | :--- | :--- | :--- |
| Cleaned Parquet / `data/schema_metadata.json` | Local | `46,105` | Source count |
| `project-6b8df428-60c1-4215-b71.fixdesk.sales` | `US` | `46,105` | Matches cleaned data (`100%`) |
| `project-6b8df428-60c1-4215-b71.fixdesk_sandbox.sales_sandbox` | `US` | `46,105` | Matches cleaned data (`100%`) |
| `project-6b8df428-60c1-4215-b71.fixdesk.quality_reports` | `US` | `2` | Appended via batch load job |
| `project-6b8df428-60c1-4215-b71.fixdesk.schema_metadata` | `US` | `2` | Appended via batch load job |

### BigQuery Job IDs & Dry-Run Bytes
| Operation | Target / Query | BigQuery Job ID | Status | Bytes Processed / Dry-Run |
| :--- | :--- | :--- | :--- | :--- |
| PySpark Parquet load (`load_table_from_file`, part 0) | `fixdesk.sales` | `95555632-6209-4611-a5e0-92593bdb2f6f` | `DONE` | Batch load job (`$0`) |
| PySpark Parquet load (`load_table_from_file`, part 1) | `fixdesk.sales` | `69d45d29-6bb8-440e-8617-95b4d997b4a2` | `DONE` | Batch load job (`$0`) |
| PySpark Parquet load (`load_table_from_file`, part 2) | `fixdesk.sales` | `e9db8c18-a419-4927-95b0-ee888313dfb9` | `DONE` | Batch load job (`$0`) |
| PySpark Parquet load (`load_table_from_file`, part 3) | `fixdesk.sales` | `3c312d9a-ce2d-4234-9436-4dbfa39018d9` | `DONE` | Batch load job (`$0`) |
| Sandbox mirror copy (`copy_table`) | `fixdesk_sandbox.sales_sandbox` | `425d301b-aebd-4ff6-bf02-46e09b2a6c7c` | `DONE` | Batch copy job (`$0`) |
| Quality report load (`load_table_from_json`) | `fixdesk.quality_reports` | `312035ce-b33f-408a-98ce-7fa7f0aec45d` | `DONE` | Batch load job (`$0`) |
| Schema metadata load (`load_table_from_json`) | `fixdesk.schema_metadata` | `048c4ba4-5e1a-4f71-8e20-8f84f72b9b2d` | `DONE` | Batch load job (`$0`) |
| Python row count check (`SELECT COUNT(*)`) | `fixdesk.sales` | `ba02d9ab-460c-413f-8393-0b117b3a708c` | `DONE` | `0` bytes |
| UI `01 Analysis` query (`playstation-5` score & count) | `SELECT SUM(score) AS total_score, COUNT(*) AS count FROM \`project-6b8df428-60c1-4215-b71.fixdesk.sales\` WHERE LOWER(platform) LIKE '%playstation-5%' LIMIT 100` | `a6ebf277-5271-4111-a585-c4954a83b0b7` | `DONE` | `1,060,415` bytes (`Total Score: 206,427.0`, `Count: 41,607`; verified in Evidence Margin panel) |
| UI `02 Support` sandbox preview CTAS (`tick_d0fd57f42f8b`, `audit_log` id `6`) | `CREATE OR REPLACE TABLE ...sales_sandbox` (`46,105` rows standardized) | `7ad416ae-15f8-417d-a6cd-58d22f7f2aee` | `DONE` | `24,650,184` bytes (`sandbox_mode_fallback` note shown in Ticket Detail UI) |
| UI `02 Support` approved `apply_fix` CTAS (`tick_d0fd57f42f8b`, token `appr_8b6d23c9c79447b7`, `audit_log` id `7`–`8`) | `CREATE OR REPLACE TABLE ...fixdesk.sales` (`46,105` rows updated) | `b7725717-4059-4972-a100-0a574741d7bf` | `DONE` | `24,650,184` bytes CTAS (`25,341,759` total dry-run bytes across count + CTAS in `audit_log`) |

---

## 5. Offline Verification Results

| Check | Command | Observed Result |
| :--- | :--- | :--- |
| Full offline pytest suite | `.venv/bin/python -m pytest -v` | **86 passed** (0 failed, offline defaults enforced via `tests/conftest.py`) |
| Production code zero-forbidden-word check | `tests/test_zero_mock_guardrails.py::test_no_forbidden_patterns_in_production_code` | **Passed** |
| Frontend lint & build | `cd frontend && npm run lint && npm run build` | **Passed** (`eslint`: 0 errors; `next build`: compiled) |
| Live UI E2E (Analysis Evidence + Support Sandbox Preview & Approval) | Browser verification at `http://localhost:3000` | **Passed** (`46,105` rows; BigQuery SQL + Job ID + Dry-run bytes in Evidence panel; `tick_d0fd57f42f8b` sandbox preview + approval + `audit_log` verified) |
