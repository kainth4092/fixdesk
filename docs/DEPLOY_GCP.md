# Google Cloud Platform (GCP) Readiness Guide (`docs/DEPLOY_GCP.md`)

> **Local-Only Notice:** This guide documents a production-ready GCP architecture for reference only. Nothing is deployed to GCP, and no paid GCP resources are provisioned during laptop verification.

---

## Component Mapping Table

| FixDesk Component | Local Laptop Runtime | Recommended GCP Equivalent | Free-Tier / Cost & Notes |
| :--- | :--- | :--- | :--- |
| **Next.js Frontend (`frontend/`)** | `npm run dev` / Docker `frontend` | **Cloud Run** (`min-instances=0`) | Scales to zero when idle; HTTPS TLS built in |
| **FastAPI Backend (`backend/`)** | `uvicorn` / Docker `backend` | **Cloud Run** (with `/healthz` + `/readyz`) | Hosts REST APIs, Support Desk, Teams webhook (`/api/teams/messages`), GitHub webhook |
| **Database + Vectors** | Docker `pgvector/pgvector:pg16` (`sales`, `support_tickets`, `code_rag`, `document_embeddings`) | **Cloud SQL for PostgreSQL 16 (with `pgvector`)** *or* **Compute Engine Postgres + BigQuery Vector Search** | Cloud SQL has no always-free tier (~small instance cost); BigQuery Sandbox covers analytical tables/vectors with bytes caps |
| **Raw / Clean Parquet & Docs** | Local `./data` + `./docs` | **Cloud Storage (GCS)** (`raw/`, `clean/`, `docs/`) | Multi-region US bucket; gated behind billing |
| **LLM & Embeddings** | `GOOGLE_API_KEY` (`gemini-3.5-flash-lite`, `gemini-embedding-2`) | **Vertex AI Gemini + Text Embeddings** via ADC (`LLM_BACKEND=vertexai`) | Uses Application Default Credentials (no static JSON keys) + `backend/cloud/budget.py` daily request/token/USD limits |
| **Secrets & Credentials** | Local git-ignored `.env` (`scrypt:` hashes, `SESSION_SECRET`, `GITHUB_TOKEN`, `TEAMS_APP_SECRET`) | **Google Cloud Secret Manager** | Mount secrets via Cloud Run `--set-secrets`; never bake into images |
| **CI/CD & Staging Deploy** | GitHub Actions (`STAGING_DEPLOY_DRY_RUN=true`) | **GitHub Actions -> Artifact Registry -> Cloud Run (`staging`)** | Workload Identity Federation (keyless OIDC) + protected `staging` GitHub Environment |
| **Coding Agent + Playwright** | **Laptop / Dedicated Ephemeral Runner** | Dedicated CI runner or Cloud Run Job (>= 2–4 GB RAM) | Keep off tiny <1 GB instances to avoid Chromium OOM |

---

## Security & Cost Controls on GCP

1. **Application Default Credentials (ADC) Only**: Authenticate Cloud Run via a least-privilege Service Account (`roles/run.invoker`, `roles/secretmanager.secretAccessor`, `roles/bigquery.dataViewer`, `roles/aiplatform.user`) — never download static JSON service account key files.
2. **HTTPS + Secure Cookies**: Set `SESSION_COOKIE_SECURE=1` and `ALLOWED_ORIGINS=https://<your-cloud-run-url>`.
3. **Budget Caps & Kill Switch**: Keep `AI_DAILY_REQUEST_LIMIT`, `AI_DAILY_TOKEN_LIMIT`, `AI_DAILY_COST_LIMIT_USD`, and `BQ_MAX_BYTES_BILLED=104857600` active alongside the UI **Kill Switch**.
4. **Zero Production Deploy Path**: FixDesk's Deploy agent remains locked strictly to `environment="staging"` with `STAGING_DEPLOY_DRY_RUN=true` default.
