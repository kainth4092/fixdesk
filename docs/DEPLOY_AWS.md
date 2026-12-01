# Amazon Web Services (AWS) Readiness Guide (`docs/DEPLOY_AWS.md`)

> **Local-Only Notice:** This guide documents a production-ready AWS architecture for reference only. Do not deploy or create paid AWS resources during offline laptop development.

---

## Component Mapping Table

| FixDesk Component | Local Laptop Runtime | Recommended AWS Equivalent | Cost & Operational Notes |
| :--- | :--- | :--- | :--- |
| **Next.js Frontend (`frontend/`)** | `npm run dev` / Docker `frontend` | **ECS Fargate (behind ALB)** or **AWS App Runner** | ALB terminates HTTPS TLS; keep lightweight standalone image (`Dockerfile.frontend`) |
| **FastAPI Backend (`backend/`)** | `uvicorn` / Docker `backend` | **ECS Fargate** (recommended for long-running pollers) or **AWS Lambda + Mangum** (HTTP-only webhooks) | Uses `/healthz` + `/readyz` health checks; Fargate supports Telegram/Email/Slack background workers |
| **Relational + Vector Store** | Docker `pgvector/pgvector:pg16` | **Amazon RDS for PostgreSQL 16 (with `pgvector`)** or **Aurora PostgreSQL** | Restrict Security Group ingress strictly to ECS/EC2 backend (`sales_readonly` role for SELECT queries) |
| **Files & Verification Evidence** | `./data`, `./docs`, `./data/verifications` | **Amazon S3** (CSVs/docs/artifacts) or **EFS** | Never store screenshots inside RDS; keep ephemeral evidence git-ignored / lifecycle-expired |
| **Secrets & Tokens** | Local git-ignored `.env` | **AWS Secrets Manager** + IAM Task Role | Inject secrets into ECS Task Definition at runtime; rotate `SESSION_SECRET` & PATs regularly |
| **LLM Option** | Gemini Developer API (`GOOGLE_API_KEY`) | **Amazon Bedrock** (Claude / Nova / Titan Embeddings behind `LlmClient` interface) *or* external Gemini Secret | Abstracted via `backend/cloud/interfaces.py` (`LlmClient` / `EmbeddingClient`) |
| **TLS & Reverse Proxy** | Caddy (`infra/Caddyfile`) | **Application Load Balancer (ALB) + ACM TLS Certificate** | Enables `SESSION_COOKIE_SECURE=1` and public `/api/teams/messages` + `/webhooks/github` HTTPS endpoints |
| **Coding Agent + Playwright** | **Laptop / GitHub Actions Ephemeral Runner** | Self-hosted/ephemeral ECS task or GitHub Actions (`ubuntu-latest`) | Do **not** run Chromium/Playwright on `< 1 GB` RAM (`t3.micro`/`t2.micro`) EC2 instances |

---

## Staging CI Workflow Example (Keyless OIDC)

1. Configure GitHub OIDC -> AWS IAM Role restricted exclusively to staging ECR/ECS resources.
2. Require manual environment reviewers on the GitHub `staging` environment (`docs/examples/github-actions-staging.yml`).
3. Keep `STAGING_DEPLOY_DRY_RUN=true` until CI staging smoke checks pass; FixDesk itself never holds AWS deployment keys or production targets.
