# Microsoft Teams Integration Guide (`docs/TEAMS_SETUP.md`)

FixDesk implements the Microsoft Teams adapter in [`backend/support/channels/teams.py`](../backend/support/channels/teams.py) following Microsoft's current **Microsoft 365 Agents SDK** architecture.

> **Important SDK Update:** The legacy Microsoft Bot Framework SDK (`botbuilder-*`) is **archived** and servicing ended on **December 31, 2025**. Microsoft's recommended replacement is the **Microsoft 365 Agents SDK** (`microsoft-agents-hosting-core==1.9.0`, `microsoft-agents-activity==1.10.0`, `microsoft-agents-authentication-msal==1.9.0`).

By default, Teams stays **disabled** (`not_configured`, webhook returns `503 Service Unavailable`) unless Teams environment variables exist in `.env`.

---

## What Needs Company IT / M365 Admin Approval

A developer cannot unilaterally activate a Teams bot inside a company Microsoft 365 tenant. Ask your M365 / Azure Administrator for:

1. **Microsoft Entra ID App Registration + Azure Bot Resource**:
   - Single-tenant (recommended) or User-Assigned Managed Identity Azure Bot in Azure Portal.
   - Generate an **Application (Client) ID** and a **Client Secret** (plus the **Directory / Tenant ID**).
2. **Microsoft Teams Channel & Graph/Bot Connector Permissions**:
   - Enable the **Microsoft Teams** channel inside the Azure Bot resource.
   - Admin approval for custom app sideloading or organization catalog upload in **Microsoft Teams Admin Center** (*Teams apps -> Manage apps*).
3. **Public HTTPS Messaging Endpoint**:
   - Unlike Slack Socket Mode or Telegram long polling, Microsoft Teams pushes HTTP `POST` Activity JSON requests to your server.
   - Set the Azure Bot **Messaging endpoint** to:
     ```text
     https://<your-public-domain>/api/teams/messages
     ```
     *(On a laptop, you need an authenticated HTTPS tunnel; in production/staging, place behind Caddy TLS / ALB / Cloud Run).*

---

## What to Ask IT For (Checklist)

Send this short checklist to IT:
- [ ] **Client / App ID** (`TEAMS_APP_ID` or `CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTID`)
- [ ] **Client Secret** (`TEAMS_APP_SECRET` or `CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTSECRET`)
- [ ] **Tenant ID** (`TEAMS_TENANT_ID` or `CONNECTIONS__SERVICE_CONNECTION__SETTINGS__TENANTID`)
- [ ] **Allowed Team / Channel IDs** and approved user list (`TEAMS_ALLOWED_TENANTS`, `TEAMS_ALLOWED_TEAMS`, `TEAMS_ALLOWED_CHANNELS`, `TEAMS_ALLOWED_USERS`)
- [ ] Approval to upload the custom Teams App Manifest pointing to `https://<your-domain>/api/teams/messages`

---

## Environment Variables (`.env`)

Either standard FixDesk keys or Microsoft 365 Agents SDK connection keys are supported:

```env
TEAMS_APP_ID=
TEAMS_APP_SECRET=
TEAMS_TENANT_ID=
TEAMS_ALLOWED_TENANTS=
TEAMS_ALLOWED_TEAMS=
TEAMS_ALLOWED_CHANNELS=
TEAMS_ALLOWED_USERS=
# Optional alternative: Teams Outgoing Webhook HMAC secret (Base64) + Workflow async reply URL
TEAMS_WEBHOOK_HMAC_SECRET=
TEAMS_CHANNEL_WEBHOOK_URL=
TEAMS_OUTGOING_WAIT_SECONDS=3.5
```

### Zero-Azure Async Replies via Teams Workflows (Optional)
When using an Outgoing Webhook (`TEAMS_WEBHOOK_HMAC_SECRET`) without an Azure Bot, Teams replies synchronously within 5s (FixDesk returns a `PROCESSING` acknowledgement if LLM triage takes >`3.5s`). To also receive delayed async updates (**Coding Agent PR links, Verification results, Human Approve/Reject, Staging Deploy**) in that channel:
1. In your Teams channel, click **`...` -> Workflows -> "Post to a channel when a webhook request is received"**.
2. Copy the generated `https://...` Workflow URL into `TEAMS_CHANNEL_WEBHOOK_URL=` in `.env`.
3. FixDesk validates the HTTPS host (rejecting private/local SSRF targets) and posts sanitized Adaptive Card updates there automatically.

---

## Security & Verification Behavior

- **Inbound JWT Validation**: `POST /api/teams/messages` verifies RS256 signatures against Microsoft OpenID/JWKS (`https://login.botframework.com` / `https://login.microsoftonline.com`), enforces `aud == app_id`, `exp`, trusted `iss`, and `tid` against `TEAMS_ALLOWED_TENANTS`, and blocks webhook replay attacks via Activity ID + timestamp freshness (`300s`).
- **Outgoing Webhook HMAC (Alternative Lightweight Mode)**: When `TEAMS_WEBHOOK_HMAC_SECRET` is configured, verifies `Authorization: HMAC <base64_sha256>` in constant time.
- **No Channel Approval**: Like Telegram, Slack, and Email, Teams messages **cannot** approve PRs, trigger staging deployments, or execute SQL fixes. All approvals remain strictly inside the authenticated FixDesk Web UI.

---

## What Could Not Be Tested Live (Offline Verification Scope)

Without an active Microsoft 365 tenant, Azure Bot registration, and IT-approved Teams App upload:
- Live Microsoft Teams client -> Azure Bot Connector -> `/api/teams/messages` round-trip delivery and real Microsoft Entra OAuth2 token issuance could **not** be executed.
- All JWT RS256 signature verification, wrong-audience/wrong-tenant/expired-token rejection, HMAC validation, allowlist checks, replay protection, `<at>` mention stripping, and outbound `serviceUrl` Activity POSTs are verified offline in [`tests/test_phase5_prod.py`](../tests/test_phase5_prod.py) with signed test keys and `httpx.MockTransport`.
