# System Architecture & Technical Specifications (ARCHITECTURE.md)

This document details the complete end-to-end architecture of the **Fixdesk** platform.

---

## 1. System Overview Architecture

```mermaid
flowchart TD
    subgraph Client Layer
        Browser[User Browser]
        NextJS[Next.js App Router Frontend:3000]
        Browser <--> NextJS
    end

    subgraph API & Orchestration Layer
        FastAPI[FastAPI Backend Server:8000]
        NextJS <-->|REST: /chat, /health, /data-quality| FastAPI
    end

    subgraph Agentic LangGraph Engine
        RouterNode[1. Router Node: Classify Intent]
        AgentNode[2. Agent Node: Autonomous Tool Calling]
        AnswerNode[3. Answer Node: Synthesize Response]
        CheckNode{4. Check Node: Grounded?}

        FastAPI --> RouterNode
        RouterNode --> AgentNode
        AgentNode --> AnswerNode
        AnswerNode --> CheckNode
        CheckNode -- "Not Grounded & retries < 2" --> AgentNode
        CheckNode -- "Grounded or retries >= 2" --> Output[Final Answer + Trace]
    end

    subgraph MCP Tool Layer
        MCPServer[MCP Server: Python Tools]
        AgentNode <--> MCPServer
        ToolSQL[query_sales: Read-Only SQL]
        ToolRAG[search_docs: pgvector Retrieval]
        ToolDQ[get_data_quality_report]
        MCPServer --> ToolSQL
        MCPServer --> ToolRAG
        MCPServer --> ToolDQ
    end

    subgraph Storage & Database Layer
        Postgres[(PostgreSQL 16 + pgvector:5434)]
        TableSales[(sales Table: 1500 records)]
        TableEmbeddings[(document_embeddings Table: 21 chunks)]
        Parquet[(data/cleaned_sales.parquet)]
        DQFile[(data/data_quality_report.json)]

        ToolSQL -->|sales_readonly SELECT only| TableSales
        ToolRAG -->|Cosine Distance <=> search| TableEmbeddings
        ToolDQ --> DQFile
    end

    subgraph Data Engineering ETL
        RawCSV[data/BigMart_Sales.csv] --> PySparkJob[pipelines/clean_sales.py]
        PySparkJob --> Parquet
        PySparkJob --> DQFile
        PySparkJob -->|JDBC Batch Load| TableSales

        RawDocs[docs/*.md] --> IngestJob[pipelines/ingest_docs.py]
        IngestJob -->|768-dim Embeddings| TableEmbeddings
    end
```

---

## 2. Agentic Workflow Sequence Diagram

```mermaid
sequenceDiagram
    autonumber
    actor User as User / Client
    participant UI as Next.js Frontend
    participant API as FastAPI Backend
    participant Graph as LangGraph Agent
    participant MCP as MCP Tools
    participant DB as PostgreSQL (sales & pgvector)
    participant LLM as Google Gemini LLM

    User->>UI: Submits question ("Which outlet has highest dairy sales + what promotion applies?")
    UI->>API: POST /chat {query, thread_id}
    API->>Graph: invoke(initial_state, config={thread_id})
    
    rect rgb(240, 245, 255)
        Note over Graph,LLM: Step 1: Routing
        Graph->>LLM: Prompt Router (query)
        LLM-->>Graph: Route = "both"
    end

    rect rgb(240, 255, 245)
        Note over Graph,MCP: Step 2: Tool Execution
        Graph->>MCP: query_sales_tool(SELECT outlet_type, sum(sales) WHERE item_type='Dairy')
        MCP->>DB: Execute SELECT as 'sales_readonly' with LIMIT
        DB-->>MCP: Structured sales rows
        MCP-->>Graph: Sales data payload

        Graph->>MCP: search_docs_tool("Dairy promotions and return policy")
        MCP->>DB: Cosine similarity search on document_embeddings
        DB-->>MCP: Top relevant chunks ([promotion_policy.md], [return_policy.md])
        MCP-->>Graph: Policy snippets payload
    end

    rect rgb(255, 250, 240)
        Note over Graph,LLM: Step 3: Synthesis & Verification
        Graph->>LLM: Answer Node: Synthesize response with citations
        LLM-->>Graph: Draft answer text
        Graph->>LLM: Check Node: Evaluate factual groundedness
        LLM-->>Graph: is_grounded = true, feedback = "All facts verified"
    end

    Graph-->>API: final_answer + trace (route, tools_called, retries: 0)
    API-->>UI: 200 OK JSON response
    UI-->>User: Renders message card + "How I Answered" trace panel
```

---

## 3. Security Architecture & Threat Model

```mermaid
flowchart LR
    subgraph Agent Input
        AgentSQL[Agent Generated SQL Query]
    end

    subgraph Defense Level 1: Application Sanitizer
        Sanitizer{validate_and_sanitize_sql}
        AgentSQL --> Sanitizer
        Sanitizer -- Comments / Semicolons / Non-SELECT / DDL --> Reject[Reject with Security Violation]
        Sanitizer -- Valid SELECT --> EnforceLimit[Enforce LIMIT <= 100]
    end

    subgraph Defense Level 2: Database Role Isolation
        DBSession[PostgreSQL Session: sales_readonly]
        EnforceLimit --> DBSession
        DBSession --> KernelCheck{Kernel Permissions}
        KernelCheck -- SELECT on public.sales --> Permitted[Execute Query]
        KernelCheck -- Mutation / DDL / Sequences --> KernelDeny[PostgreSQL ERROR: Permission Denied]
    end
```

### Key Security Controls:
1. **Zero Secret Hardcoding**: All credentials (`GOOGLE_API_KEY`, `DATABASE_URL`, `READONLY_DATABASE_URL`) are read strictly from environment variables.
2. **Read-Only Database Role**: The `sales_readonly` role is explicitly granted `SELECT` privileges only on `sales` and `document_embeddings`. All mutation privileges (`INSERT`, `UPDATE`, `DELETE`, `TRUNCATE`, `DROP`) are permanently revoked at the PostgreSQL catalog level.
3. **Application SQL Sanitizer**: Semicolons, comments, and non-SELECT keywords are stripped and blocked before opening a database connection.
4. **Mandatory Query Pagination**: Queries lacking a `LIMIT` clause automatically have `LIMIT 100` appended to prevent denial-of-service through memory exhaustion.

---

## 4. PySpark Data Cleaning Pipeline Architecture

```
Raw CSV (/data/BigMart_Sales.csv)
  │
  ├──► Initial Profile: 1,530 rows, 30 duplicates, 226 Item_Weight nulls, 621 Outlet_Size nulls
  │
  ├──► Transformation 1: dropDuplicates() [1,530 -> 1,500 rows]
  │
  ├──► Transformation 2: Label Standardization
  │      Item_Fat_Content: ['LF', 'low fat', ' Regular '] -> ['Low Fat', 'Regular']
  │
  ├──► Transformation 3: Window Imputation
  │      Item_Weight: mean(Item_Weight) over (Window.partitionBy('Item_Identifier'))
  │      coalesce with global mean (12.85 kg)
  │
  ├──► Transformation 4: Domain Mode Imputation
  │      Outlet_Size: imputed based on Outlet_Type (Grocery -> Small, Supermarket -> Medium)
  │
  ├──► Transformation 5: Visibility Imputation (0.0 -> item average visibility)
  │
  ├──► Action 1: Export Parquet (data/cleaned_sales.parquet)
  ├──► Action 2: Export Data Quality Audit (data/data_quality_report.json)
  └──► Action 3: JDBC Write to PostgreSQL 'sales' Table
```

---

## 5. RAG Vector Pipeline Architecture

```
Company Markdown Documents (/docs)
  ├── return_policy.md
  ├── faq.md
  ├── promotion_policy.md
  ├── outlet_guidelines.md
  └── pricing_policy.md
         │
         ▼
  Semantic Section Parser (splits by '##' headers)
         │
         ▼
  Sliding Window Chunker (600 characters, 60 char overlap) -> 21 total chunks
         │
         ▼
  Embedding Generator (Gemini text-embedding-004 / 768-dim vector)
         │
         ▼
  PostgreSQL pgvector Table ('document_embeddings')
         │
         ▼
  Cosine Distance Search (<=>) with 1 - (embedding <=> query_vec) as similarity score
```


---

## 6. Autonomous Support Desk & Safe Remediation Architecture

### LangGraph `support_graph` Workflow

```mermaid
flowchart TD
    Start(["Channel Message: Telegram Polling / Simulate / Email / Slack"]) --> Safety{"Allowlist · Dedupe · Rate Limit · Injection Guard"}
    Safety -- "Unauthorized / Limit" --> Reject["Reject & Log"]
    Safety -- "Prompt Injection / Channel Approve Attempt" --> Flagged["Status: flagged · Zero Execution"]
    Safety -- "Clean + Same Thread" --> Group["Append to thread_followups & Audit Log"]
    Safety -- "Clean New Message" --> Normalize["Normalize HTML Strip · Cap Length · Target Project"]

    Normalize --> Classify["1. Classify Node: Gemini JSON Schema + Confidence Check"]
    Classify -- "confidence < 0.65 or other" --> TriageNode["Triage Queue: needs_triage"]
    Classify -- "frontend_bug" --> FrontendAgent["Frontend Agent (Code RAG)"]
    Classify -- "backend_bug / api_issue" --> BackendAgent["Backend/API Agent (Code RAG)"]
    Classify -- "code_bug (demo_target)" --> BackendAgent
    Classify -- "data_issue" --> DataAgent["Data Agent (DQ Checks)"]
    Classify -- "deploy_request" --> DeployAgent["Deploy Agent (Record Only -> queued)"]
    Classify -- "question" --> QuestionAgent["Question Agent (Docs RAG + Code RAG)"]

    DataAgent --> Propose["3. Propose Fix Node: SQL or Unified Diff"]
    BackendAgent -- "legacy demo_target" --> Propose
    QuestionAgent --> Propose
    Propose --> TestFix["4. Test Fix Node: Execute on Sandbox (retries <= 2)"]
    TestFix --> AwaitApproval["5. Await Approval Node: Web UI HITL Gate"]

    AwaitApproval -.->|interrupt_before apply_fix| MemorySaver[("MemorySaver Checkpointer")]
    Operator(["Logged-In Operator (Web UI Only)"]) -->|POST /support/tickets/:id/approve| ResumeAPI["Resume with approval_token"]
    ResumeAPI --> ApplyFix["6. Apply Fix Node -> Write audit_log"]
    ApplyFix --> Notify
    FrontendAgent --> Notify["7. Notify Node: Plain-Text File Paths + Next State"]
    BackendAgent -- "repo api_issue / backend_bug" --> Notify
    DeployAgent --> Notify
    TriageNode --> Notify
    Notify --> Done(["Reply Sent in Original Channel & Thread"])
```

### Support Desk Sequence Diagram (Human-in-the-Loop)

```mermaid
sequenceDiagram
    autonumber
    actor Client as Client (Slack / Teams / Webhook)
    participant API as FastAPI /support/messages
    participant Graph as LangGraph support_graph
    participant Sandbox as PostgreSQL sales_sandbox
    participant Checkpoint as MemorySaver Checkpointer
    actor Human as Human Operator (Next.js UI)
    participant ProdDB as PostgreSQL Production sales
    participant Audit as PostgreSQL audit_log

    Client->>API: Sends Problem Statement
    API->>Graph: invoke(state)
    Note over Graph: Node 1: Classifies issue & confidence
    Note over Graph: Node 2: Queries schema & finds anomalies
    Note over Graph: Node 3: Synthesizes SQL / Code Patch
    Graph->>Sandbox: Node 4: Runs preview_fix on sales_sandbox
    Sandbox-->>Graph: Before/After Counts & Diff
    Note over Graph: Node 5: Generates approval_token
    Graph->>Checkpoint: State paused (interrupt_before=['apply_fix'])
    Graph-->>API: Returns Ticket (Status: 'fix_ready')
    API-->>Client: Returns Ticket ID & Status
    
    Note over Human,ProdDB: Safe Human-in-the-Loop Gate
    Human->>API: GET /support/tickets/:id (Inspects sandbox diff & SQL)
    Human->>API: POST /support/tickets/:id/approve {operator_name}
    API->>Graph: Resume graph (approval_token validated)
    Graph->>ProdDB: Node 6: apply_fix executes on production sales
    Graph->>Audit: Inserts immutable entry (actor, diff, timestamp)
    Graph->>Client: Node 7: Dispatches formatted resolution notice
```

---

## 7. Project Init (Codebase RAG) Architecture

See [PHASE1_DESIGN.md](PHASE1_DESIGN.md) for the complete schema, AST chunking pipeline, incremental git-diff + content-hash tracker, defense-in-depth secret exclusion rules, hybrid pgvector HNSW + `tsvector` retrieval, read-only MCP tools (`list_projects`, `search_code`, `get_file_outline`, `find_symbol`), and FastAPI `/projects/*` endpoints stored cleanly inside the isolated `code_rag` PostgreSQL schema.

---

## 8. Hybrid Local / GCP Cloud Abstraction Layer (`backend/cloud/`)

Fixdesk separates laptop application runtime (Next.js, FastAPI, LangGraph, MCP, local PySpark) from pluggable data, file, AI, and vector backends via narrow interfaces in `backend/cloud/interfaces.py`:

| Interface | Local Implementation (`*_BACKEND=local`) | GCP Implementation (`*_BACKEND=gcp`) | Switching Env Flag |
| :--- | :--- | :--- | :--- |
| `SalesStore` | `PostgresSalesStore` (`sales`, `sales_sandbox`) | `BigQuerySalesStore` (`BQ_DATASET`, `BQ_SANDBOX_DATASET`) | `STORAGE_BACKEND` |
| `VectorStore` | `PgVectorStore` (`document_embeddings`) | `BigQueryVectorStore` (`ARRAY<FLOAT64>`, `VECTOR_SEARCH`) | `VECTOR_BACKEND` |
| `FileStore` | `LocalFileStore` (`data/`, `docs/`) | `GcsFileStore` (`gs://<GCS_BUCKET>/raw\|clean\|docs`) | `FILE_STORE_BACKEND` |
| `LlmClient` | `GeminiApiLlmClient` (`GOOGLE_API_KEY`) | `VertexLlmClient` (`vertexai=True` + ADC) | `LLM_BACKEND` |
| `EmbeddingClient` | `GeminiApiEmbeddingClient` (768-D + local fallback) | `VertexEmbeddingClient` (768-D via ADC) | `EMBEDDING_BACKEND` |

- **Operational State**: `support_tickets`, `audit_log`, `conversations`, and `messages` remain in local PostgreSQL for zero-cost transactional HITL locking.
- **Codebase Privacy Guard**: `projects.yaml` defaults `cloud_index_allowed: false` so repositories stay in local `PostgresCodeStore` unless explicitly opted in.
- **Cost & Security**: ADC-only auth (`backend/cloud/auth.py` blocks service-account JSON key files), BigQuery dry-run byte gating (`BQ_MAX_BYTES_BILLED`), and daily AI request/token budget enforcement (`backend/cloud/budget.py`). See [GCP_MIGRATION_PLAN.md](GCP_MIGRATION_PLAN.md) and [COST_NOTES.md](COST_NOTES.md).

---

## 9. Phase 3 Autonomous Coding Agent (`backend/coding_agent/`)

See [PHASE3_DESIGN.md](PHASE3_DESIGN.md) for the complete LangGraph workflow diagram (`Plan -> Retrieve -> TestFirst -> Edit -> Test (<= 2 retries) -> Commit -> Open PR -> Report`), `MemorySaver` checkpointer, isolated temporary git worktrees (`fix/<ticket-id>-<slug>`), allowlisted toolbelt (zero shell access), protected-file/change-limit policies, fine-grained single-repo `GITHUB_TOKEN` scope verification, and `backend/cloud/budget.py` daily cap enforcement.

---

## 10. Phase 4 Complete Human-in-the-Loop Flow (Message -> PR -> Verification -> Approval -> Merged)

```mermaid
flowchart TD
    Msg["Client Phone / Channel (Telegram / Slack / Email / Simulator)"] -->|"Normalized + Injection Check"| Ingest["Support Desk Ingest + LangGraph Triage + Code RAG"]
    Ingest -->|"approve command from channel"| Block["SECURITY_FLAGGED / HTTP 403 (Never Approves)"]
    Ingest -->|"frontend_bug / backend_bug / api_issue"| Coding["Phase 3 Coding Agent (Isolated fix/* Worktree, Test-First, <=2 Retries)"]
    Coding -->|"Opens PR + Runs Phase 4 Verifier"| Verify{"Frontend: Playwright 390px/1440px + Axe<br/>Backend: API Tests + Before/After Server"}
    Verify -->|"Console / Network / Axe / API Fail"| Fail["Status: verification_failed -> Show Evidence + Notify Thread"]
    Verify -->|"All Checks Pass"| Ready["Status: fix_ready + approval_token + ./data/verifications/ PNGs + PR Comment + Thread Reply"]
    Ready -->|"Web UI Operator Sign-In (httpOnly Cookie + X-CSRF-Token + scrypt)"| Gate{"Human Review Gate"}
    Gate -->|"Reject (Reason Required)"| Reject["Status: rejected + audit_log(operator, reason) + Thread Reply"]
    Gate -->|"Approve (2-Step Confirm)"| Approved["Status: approved + audit_log(operator) + PR Comment + Thread Reply (Default: No Auto-Merge)"]
    Approved -->|"Human Merges PR on GitHub"| Poll["60s GitHub PR Poller (or Optional Signed /webhooks/github)"]
    Poll -->|"PR merged=True"| Merged["Status: merged + audit_log(PR_MERGED_BY_HUMAN) + Final Thread Reply"]
```

- **Auth & CSRF (`backend/auth.py`)**: Single-user login uses `hashlib.scrypt` (`ADMIN_PASSWORD_HASH`), `HMAC-SHA256` signed `httpOnly` cookie (`SESSION_SECRET`), sliding-window login rate limiter, and mandatory `X-CSRF-Token` verification on all mutating endpoints.
- **Local Evidence Storage (`backend/verification/storage.py`)**: Screenshots and `report.json` live under git-ignored `./data/verifications/<ticket_id>/` on local disk (excluded from git and PostgreSQL/RDS) and load safely via `GET /support/tickets/{id}/evidence/{file}` (and Next.js `/api/evidence/...` proxy).

---

## 11. Phase 5 Productionization Architecture (Teams, Staging CI, Multi-Repo, RBAC & Hardening)

```mermaid
flowchart LR
    Teams["Teams Webhook (/api/teams/messages)"] -->|"M365 Agents RS256 JWT / HMAC + Replay Guard"| Router["Multi-Repo Router (Channel -> Keyword -> Ambiguity Check)"]
    Channels["Telegram / Slack / Email / UI Simulator"] --> Router
    Router -->|"Unexpected Error"| DLQ["PostgreSQL dead_letter_queue (Admin Retry / Dismiss)"]
    Router -->|"Permission & Repo Isolation"| Gate["RBAC + Kill Switch + Daily USD/Token Budget"]
    Gate -->|"deploy_request (staging only)"| StagingPlan["fix_ready Staging Proposal (No Prod Path)"]
    StagingPlan -->|"UI Reviewer/Admin + CSRF"| StagingCI["workflow_dispatch -> staging (DRY-RUN Default) + Rollback Reply"]
```

- **Teams (`backend/support/channels/teams.py`)**: Follows the **Microsoft 365 Agents SDK** security model (`microsoft-agents-hosting-core`, `microsoft-agents-activity`, `microsoft-agents-authentication-msal`), validating RS256 JWKS Bearer JWTs or HMAC Outgoing Webhooks cleanly while remaining disabled (`503`) unless env vars exist.
- **RBAC (`backend/auth.py`)**: Enforces `viewer` (read-only), `reviewer` (approve/reject/verify/coding-agent/staging-deploy), and `admin` (reviewer + settings/kill-switch/channels/repo-config/DLQ/uploads) via `require_role`, `X-CSRF-Token`, and sliding-window API rate limits.
- **Hardening (`backend/hardening.py`, `backend/cloud/budget.py`)**: Emits redacted JSON logs (`JsonRedactingFormatter`), serves `/healthz` + `/readyz`, retries Gemini/GitHub calls with exponential backoff (`retry_with_backoff`) & graceful Gemini 429 handling, enforces `webhook_deliveries` replay protection, persists the UI Kill Switch in `system_settings`, and enforces daily token + USD cost caps. See [`SECURITY.md`](SECURITY.md).
