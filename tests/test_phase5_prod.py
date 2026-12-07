"""
Offline Automated Pytest Suite for Phase 5 Productionization
------------------------------------------------------------
Covers all Phase 5 requirements offline (LLM mocked, external HTTP mocked via MockTransport,
isolated fixture git repos in tmp_path, dedicated fixdesk_test database):
1. Microsoft Teams M365 Agents SDK JWT & Outgoing Webhook HMAC verification, allowlists,
   mention stripping, disabled (`503`) by default, and outbound reply mocked cleanly.
2. Staging-only CI workflow_dispatch deploy trigger after Web UI reviewer/admin approval,
   DRY-RUN default, strict zero-production deploy enforcement, audit log + manual rollback reply.
3. Multi-repo configuration, env-var-only token refs, channel-first / keyword-second routing,
   ambiguity prompt, and strict per-repo isolation across isolated fixture git repos.
4. RBAC roles (`viewer`, `reviewer`, `admin`), CSRF, audit_log role recording, and rate limiting.
5. Operational hardening: redacted JSON logs, `/healthz` + `/readyz`, backoff retries + Gemini 429
   graceful fallback, Dead-Letter Queue (DLQ), Kill Switch pause/resume, daily USD cost & token
   budgets (`backend/cloud/budget.py`), and webhook replay protection (Teams + GitHub).
"""

import base64
import hashlib
import hmac
import io
import json
import logging
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import httpx
import jwt
import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from backend.auth import (
    api_rate_limiter,
    hash_password,
    login_rate_limiter,
)
from backend.cloud.budget import (
    BudgetExceededError,
    check_budget_available,
    get_budget_status,
    record_ai_usage,
    reset_budget_state,
)
from backend.deploy.staging import ProductionDeployForbiddenError, trigger_staging_deploy
from backend.hardening import (
    JsonRedactingFormatter,
    KillSwitchActiveError,
    enqueue_dead_letter,
    is_rate_limit_error,
    retry_with_backoff,
    set_kill_switch_state,
)
from backend.main import app
from backend.support.channels.teams import TeamsAdapter, TeamsAuthError
from backend.support.service import (
    ChannelPermissionError,
    approve_support_ticket,
    ensure_support_channel_columns,
    get_support_ticket,
    ingest_channel_message,
    list_support_tickets,
)
from mcp_server.support_tools import get_db_connection
from project_init.config import (
    get_project_config,
    load_projects_config,
    resolve_target_project_with_ambiguity,
    validate_allowed_deploy_env,
    validate_token_env_reference,
)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _cleanup_ticket(ticket_id: str) -> None:
    conn = get_db_connection(readonly=False)
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute("DELETE FROM audit_log WHERE ticket_id = %s;", (ticket_id,))
        cur.execute("DELETE FROM support_tickets WHERE id = %s;", (ticket_id,))
        cur.close()
    finally:
        conn.close()


def _cleanup_dlq(dlq_id: str) -> None:
    conn = get_db_connection(readonly=False)
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute("DELETE FROM dead_letter_queue WHERE id = %s;", (dlq_id,))
        cur.close()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _reset_safety_state():
    """Ensure Kill Switch and rate limiters start clean around each Phase 5 test."""
    set_kill_switch_state(False, reason="test reset", updated_by="pytest")
    login_rate_limiter.reset()
    api_rate_limiter.reset()
    yield
    set_kill_switch_state(False, reason="test cleanup", updated_by="pytest")
    login_rate_limiter.reset()
    api_rate_limiter.reset()


def _generate_rsa_jwk_pair():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk["kid"] = "teams-test-kid-1"
    public_jwk["use"] = "sig"
    public_jwk["alg"] = "RS256"
    return private_key, public_jwk


def _login_role(client: TestClient, username: str, password: str) -> Dict[str, str]:
    res = client.post("/auth/login", json={"username": username, "password": password})
    assert res.status_code == 200, res.text
    return {"X-CSRF-Token": res.json()["csrf_token"]}


# =============================================================================
# 1. Teams Adapter (M365 Agents SDK JWT / HMAC, Allowlists, Disabled Default)
# =============================================================================
def test_teams_disabled_when_unconfigured_and_jwt_hmac_verified(monkeypatch):
    ensure_support_channel_columns(force=True)
    client = TestClient(app)

    # Disabled cleanly when Teams env vars are absent -> 503
    for k in (
        "TEAMS_APP_ID",
        "TEAMS_APP_SECRET",
        "TEAMS_WEBHOOK_HMAC_SECRET",
        "CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTID",
        "CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTSECRET",
    ):
        monkeypatch.delenv(k, raising=False)

    assert TeamsAdapter().is_configured() is False
    r_disabled = client.post("/api/teams/messages", json={"text": "hello"})
    assert r_disabled.status_code == 503

    # Configure Teams App + RSA JWK for offline JWT signature verification
    priv_key, pub_jwk = _generate_rsa_jwk_pair()
    app_id = "11111111-2222-3333-4444-555555555555"
    tenant_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    monkeypatch.setenv("TEAMS_APP_ID", app_id)
    monkeypatch.setenv("TEAMS_APP_SECRET", "test-teams-client-secret")
    monkeypatch.setenv("TEAMS_TENANT_ID", tenant_id)
    monkeypatch.setenv("TEAMS_ALLOWED_TENANTS", tenant_id)
    monkeypatch.setenv("TEAMS_ALLOWED_CHANNELS", "19:eng-support@thread.tacv2")
    monkeypatch.setenv("TEAMS_ALLOWED_USERS", "aad-user-1")

    adapter = TeamsAdapter()
    assert adapter.is_configured() is True

    now = int(time.time())
    valid_jwt = jwt.encode(
        {
            "iss": f"https://login.microsoftonline.com/{tenant_id}/v2.0",
            "aud": app_id,
            "tid": tenant_id,
            "iat": now,
            "nbf": now - 5,
            "exp": now + 300,
        },
        priv_key,
        algorithm="RS256",
        headers={"kid": "teams-test-kid-1"},
    )
    payload = {
        "id": f"teams-act-{uuid.uuid4().hex[:8]}",
        "type": "message",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "serviceUrl": "https://smba.trafficmanager.net/amer/",
        "text": "<at>FixDesk</at> Our sales category labels have trailing whitespace",
        "from": {"id": "29:user", "aadObjectId": "aad-user-1", "name": "Priya Ops"},
        "conversation": {"id": "19:eng-support@thread.tacv2;messageid=170001"},
        "channelData": {
            "tenant": {"id": tenant_id},
            "team": {"id": "team-eng-01"},
            "channel": {"id": "19:eng-support@thread.tacv2"},
        },
    }

    verified = adapter.verify_incoming_request(
        {"Authorization": f"Bearer {valid_jwt}"},
        json.dumps(payload).encode("utf-8"),
        payload=payload,
        jwks_resolver=lambda: [pub_jwk],
    )
    assert verified["mode"] == "jwt"

    # Bad audience / tampered token rejected
    wrong_aud_jwt = jwt.encode(
        {
            "iss": "https://api.botframework.com",
            "aud": "wrong-app-id",
            "tid": tenant_id,
            "exp": now + 300,
        },
        priv_key,
        algorithm="RS256",
        headers={"kid": "teams-test-kid-1"},
    )
    with pytest.raises(TeamsAuthError):
        adapter.verify_incoming_request(
            {"Authorization": f"Bearer {wrong_aud_jwt}"},
            b"{}",
            jwks_resolver=lambda: [pub_jwk],
        )

    # Bad signature rejected
    with pytest.raises(TeamsAuthError):
        adapter.verify_incoming_request(
            {"Authorization": f"Bearer {valid_jwt[:-5]}AAAAA"},
            b"{}",
            jwks_resolver=lambda: [pub_jwk],
        )

    # Parse incoming strips <at> mentions & keeps separate channel posts distinct while replies match thread root
    norm = adapter.parse_incoming(payload)
    assert "<at>" not in norm.text
    assert "trailing whitespace" in norm.text
    assert adapter.is_sender_allowed(norm) is True
    norm_reply = adapter.parse_incoming({**payload, "id": "teams-reply-2", "replyToId": "170001"})
    assert norm_reply.thread_id == norm.thread_id
    norm_other_post = adapter.parse_incoming(
        {
            **payload,
            "id": "teams-act-other",
            "conversation": {"id": "19:eng-support@thread.tacv2;messageid=170999"},
        }
    )
    assert norm_other_post.thread_id != norm.thread_id

    # Fail-closed when user/channel not on allowlist
    bad_norm = adapter.parse_incoming({**payload, "from": {"aadObjectId": "intruder", "name": "Intruder"}})
    assert adapter.is_sender_allowed(bad_norm) is False

    # Outbound reply uses Entra OAuth2 + serviceUrl Activity POST cleanly (mocked Transport)
    captured_requests: List[httpx.Request] = []

    def _teams_handler(req: httpx.Request) -> httpx.Response:
        captured_requests.append(req)
        if "oauth2/v2.0/token" in str(req.url):
            return httpx.Response(200, json={"access_token": "tok_teams_oauth_ok", "expires_in": 3600})
        return httpx.Response(201, json={"id": "reply-act-999"})

    mock_http = lambda: httpx.Client(transport=httpx.MockTransport(_teams_handler))
    out_adapter = TeamsAdapter(client_factory=mock_http)
    sent = out_adapter.send_reply(norm.thread_id, "Ticket created.\nUPDATE sales SET x=1;", metadata=norm.metadata)
    assert sent is True
    assert len(captured_requests) == 2
    sent_body = json.loads(captured_requests[1].content.decode("utf-8"))
    assert "UPDATE sales" not in sent_body["text"]

    # Outgoing Webhook HMAC verification + HTTP endpoint test + replay defense
    hmac_secret_b64 = base64.b64encode(b"teams-shared-hmac-secret-bytes-32").decode("ascii")
    monkeypatch.setenv("TEAMS_WEBHOOK_HMAC_SECRET", hmac_secret_b64)
    monkeypatch.setenv("TEAMS_OUTGOING_WAIT_SECONDS", "20")
    raw_bytes = json.dumps(payload).encode("utf-8")
    sig_b64 = base64.b64encode(
        hmac.new(base64.b64decode(hmac_secret_b64), raw_bytes, hashlib.sha256).digest()
    ).decode("ascii")

    monkeypatch.setattr(TeamsAdapter, "send_reply", lambda self, *a, **kw: True)
    r_ok = client.post(
        "/api/teams/messages",
        content=raw_bytes,
        headers={"Authorization": f"HMAC {sig_b64}", "Content-Type": "application/json"},
    )
    assert r_ok.status_code == 200, r_ok.text
    tid = r_ok.json()["ticket_id"]

    # Replaying the exact Teams activity ID returns 409 Conflict
    r_replay = client.post(
        "/api/teams/messages",
        content=raw_bytes,
        headers={"Authorization": f"HMAC {sig_b64}", "Content-Type": "application/json"},
    )
    assert r_replay.status_code == 409

    # Bad HMAC rejected with 401
    r_bad_hmac = client.post(
        "/api/teams/messages",
        content=raw_bytes,
        headers={"Authorization": "HMAC badsig==", "Content-Type": "application/json"},
    )
    assert r_bad_hmac.status_code == 401
    _cleanup_ticket(tid)


def test_teams_workflow_webhook_ssrf_guard_and_async_timeout_fallback(monkeypatch):
    from backend.support.channels.teams import validate_teams_workflow_webhook_url
    from backend.support.security import redact_secrets

    ensure_support_channel_columns(force=True)
    client = TestClient(app)

    # 1. Reject insecure / SSRF webhook targets cleanly
    for bad_url in (
        "http://prod-01.westus.logic.azure.com/workflows/abc",
        "https://localhost/webhook",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.5/hook",
    ):
        with pytest.raises(ValueError):
            validate_teams_workflow_webhook_url(bad_url)

    assert "secretSigValue123456" not in redact_secrets(
        "https://prod-01.westus.logic.azure.com/workflows/x?api-version=1&sig=secretSigValue123456"
    )

    # 2. Workflow Incoming Webhook fallback works in Outgoing Webhook mode without TEAMS_APP_ID
    for k in ("TEAMS_APP_ID", "TEAMS_APP_SECRET", "TEAMS_TENANT_ID", "TEAMS_ALLOWED_TENANTS"):
        monkeypatch.delenv(k, raising=False)
    hmac_secret_b64 = base64.b64encode(b"teams-async-workflow-secret-key32").decode("ascii")
    wf_url = "https://prod-01.westus.logic.azure.com/workflows/test-wf/triggers/manual/paths/invoke?sig=abc1234567890xyz"
    monkeypatch.setenv("TEAMS_WEBHOOK_HMAC_SECRET", hmac_secret_b64)
    monkeypatch.setenv("TEAMS_CHANNEL_WEBHOOK_URL", wf_url)
    monkeypatch.setenv("TEAMS_ALLOWED_CHANNELS", "19:wf-chan@thread.tacv2")
    monkeypatch.setenv("TEAMS_ALLOWED_USERS", "*")

    posted_cards = []

    def _wf_handler(req: httpx.Request) -> httpx.Response:
        posted_cards.append((str(req.url), json.loads(req.content.decode("utf-8"))))
        return httpx.Response(202, json={"accepted": True})

    wf_adapter = TeamsAdapter(client_factory=lambda: httpx.Client(transport=httpx.MockTransport(_wf_handler)))
    assert wf_adapter.send_reply(
        "19:wf-chan@thread.tacv2;messageid=101",
        "PR #42 ready for review.\nSELECT * FROM sales;",
        metadata={"channel_id": "19:wf-chan@thread.tacv2"},
    ) is True
    assert len(posted_cards) == 1
    assert posted_cards[0][1]["type"] == "message"
    assert posted_cards[0][1]["attachments"][0]["contentType"] == "application/vnd.microsoft.card.adaptive"
    assert "SELECT *" not in posted_cards[0][1]["text"]

    # 3. Slow ingestion exceeds TEAMS_OUTGOING_WAIT_SECONDS -> immediate HTTP 200 PROCESSING ACK + async callback
    dispatched_async = []

    def _slow_ingest(norm, enforce_allowlist=True, adapter=None, notify_on_channel=True):
        time.sleep(0.2)
        return {
            "id": "tick_async_wf_1",
            "status": "investigating",
            "target_project": "fixdesk",
            "routed_agent": "backend_api_agent",
            "suspected_area": "backend/main.py",
            "channel": "teams",
            "channel_metadata": {"channel_id": "19:wf-chan@thread.tacv2"},
        }

    import backend.support.service as svc_mod
    monkeypatch.setattr(svc_mod, "ingest_channel_message", _slow_ingest)
    monkeypatch.setattr(
        svc_mod,
        "_dispatch_channel_reply",
        lambda tkt, text, adapter=None: dispatched_async.append((tkt["id"], text)) or True,
    )
    monkeypatch.setenv("TEAMS_OUTGOING_WAIT_SECONDS", "0.05")

    async_payload = {
        "id": f"teams-async-{uuid.uuid4().hex[:8]}",
        "type": "message",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "text": "<at>FixDesk</at> fixdesk async slow check",
        "from": {"id": "29:u1", "aadObjectId": "u1", "name": "Kanish"},
        "conversation": {"id": "19:wf-chan@thread.tacv2;messageid=999"},
        "channelData": {"channel": {"id": "19:wf-chan@thread.tacv2"}},
    }
    raw_async = json.dumps(async_payload).encode("utf-8")
    sig_async = base64.b64encode(
        hmac.new(base64.b64decode(hmac_secret_b64), raw_async, hashlib.sha256).digest()
    ).decode("ascii")

    r_async = client.post(
        "/api/teams/messages",
        content=raw_async,
        headers={"Authorization": f"HMAC {sig_async}", "Content-Type": "application/json"},
    )
    assert r_async.status_code == 200, r_async.text
    assert r_async.json()["status"] == "PROCESSING"
    assert r_async.json()["type"] == "message"
    time.sleep(0.35)
    assert len(dispatched_async) == 1
    assert dispatched_async[0][0] == "tick_async_wf_1"


# =============================================================================
# 2. Staging-Only Deploy Trigger & Zero Production Path
# =============================================================================
def test_staging_deploy_requires_approval_dry_run_default_and_blocks_production(monkeypatch, tmp_path):
    ensure_support_channel_columns(force=True)
    client = TestClient(app)

    admin_hash = hash_password("AdminPass!1")
    rev_hash = hash_password("RevPass!1")
    viewer_hash = hash_password("ViewPass!1")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", admin_hash)
    monkeypatch.setenv("REVIEWER_USERNAME", "reviewer")
    monkeypatch.setenv("REVIEWER_PASSWORD_HASH", rev_hash)
    monkeypatch.setenv("VIEWER_USERNAME", "viewer")
    monkeypatch.setenv("VIEWER_PASSWORD_HASH", viewer_hash)
    monkeypatch.setenv("SESSION_SECRET", "phase5-test-session-secret-key-64chars")
    monkeypatch.setenv("STAGING_DEPLOY_DRY_RUN", "true")

    # Reject any attempt to configure a production deploy env in projects.yaml validation
    with pytest.raises(ValueError, match="forbidden"):
        validate_allowed_deploy_env("production")
    with pytest.raises(ValueError, match="forbidden"):
        validate_allowed_deploy_env("prod")

    # 1. Production deploy chat ticket is immediately blocked/rejected with ZERO approval_token
    prod_ticket = ingest_channel_message(
        {
            "sender_name": "Ops User",
            "sender_id": "ops_user",
            "channel": "simulated",
            "text": "Please deploy this release to production right now",
            "target_project": "fixdesk",
        },
        enforce_allowlist=False,
        notify_on_channel=False,
    )
    try:
        assert prod_ticket["status"] == "rejected"
        assert not prod_ticket.get("approval_token")
        assert prod_ticket["proposed_fix"]["fix_type"] == "production_blocked"
    finally:
        _cleanup_ticket(prod_ticket["id"])

    # 2. Staging deploy request creates fix_ready ticket awaiting reviewer/admin UI approval
    stg_ticket = ingest_channel_message(
        {
            "sender_name": "Release Eng",
            "sender_id": "rel_eng",
            "channel": "simulated",
            "text": "Please deploy latest build to staging environment",
            "target_project": "fixdesk",
        },
        enforce_allowlist=False,
        notify_on_channel=False,
    )
    try:
        assert stg_ticket["classification"] == "deploy_request"
        assert stg_ticket["status"] == "fix_ready"
        assert stg_ticket.get("approval_token")

        # Direct call targeting production raises ProductionDeployForbiddenError
        with pytest.raises(ProductionDeployForbiddenError):
            trigger_staging_deploy(
                ticket_id=stg_ticket["id"],
                project_name="fixdesk",
                approved_by="reviewer",
                approved_role="reviewer",
                approval_token=stg_ticket["approval_token"],
                environment="production",
            )

        # Viewer cannot approve staging deploy -> 403
        viewer_csrf = _login_role(client, "viewer", "ViewPass!1")
        r_viewer = client.post(
            f"/support/tickets/{stg_ticket['id']}/approve",
            json={"environment": "staging"},
            headers=viewer_csrf,
        )
        assert r_viewer.status_code == 403

        # Reviewer CAN approve staging deploy -> DRY-RUN executes cleanly & records rollback steps
        rev_csrf = _login_role(client, "reviewer", "RevPass!1")
        r_prod_api = client.post(
            f"/support/tickets/{stg_ticket['id']}/approve",
            json={"environment": "production"},
            headers=rev_csrf,
        )
        assert r_prod_api.status_code == 403

        r_ok = client.post(
            f"/support/tickets/{stg_ticket['id']}/approve",
            json={"environment": "staging"},
            headers=rev_csrf,
        )
        assert r_ok.status_code == 200, r_ok.text
        approved_t = r_ok.json()["ticket"]
        assert approved_t["status"] == "approved"
        assert approved_t["deploy_status"]["status"] == "dispatched_dry_run"
        assert approved_t["deploy_status"]["environment"] == "staging"
        assert "rollback" in approved_t["reply_message"].lower()
        assert any(a["action"] == "STAGING_DEPLOY_DISPATCHED" for a in approved_t["audit_trail"])

        # Explicit non-dry-run with mocked GitHub workflow_dispatch HTTP call
        dispatched_calls: List[httpx.Request] = []

        def _gh_dispatch_handler(req: httpx.Request) -> httpx.Response:
            dispatched_calls.append(req)
            return httpx.Response(204)

        monkeypatch.setenv("GITHUB_TOKEN", "github_pat_unit_staging_test_1234567890")
        live_res = trigger_staging_deploy(
            ticket_id=stg_ticket["id"],
            project_name="fixdesk",
            approved_by="reviewer",
            approved_role="reviewer",
            approval_token=stg_ticket["approval_token"],
            environment="staging",
            dry_run_override=False,
            client_factory=lambda: httpx.Client(transport=httpx.MockTransport(_gh_dispatch_handler)),
        )
        assert live_res["status"] == "dispatched"
        assert len(dispatched_calls) == 1
        assert "/actions/workflows/deploy-staging.yml/dispatches" in str(dispatched_calls[0].url)
        body_sent = json.loads(dispatched_calls[0].content.decode("utf-8"))
        assert body_sent["inputs"]["environment"] == "staging"
    finally:
        _cleanup_ticket(stg_ticket["id"])


# =============================================================================
# 3. Multi-Repo Support, Per-Repo Permissions & Isolation
# =============================================================================
def test_multi_repo_routing_ambiguity_and_isolation(monkeypatch, tmp_path):
    ensure_support_channel_columns(force=True)

    # Guard: raw tokens in projects.yaml token reference are rejected
    with pytest.raises(ValueError, match="never a raw token"):
        validate_token_env_reference("github_pat_abc1234567890xyz")
    with pytest.raises(ValueError, match="never a raw token"):
        validate_token_env_reference("ghp_abc1234567890xyz1234")

    # Build two completely isolated fixture git repositories inside tmp_path
    repo_a = tmp_path / "repo_alpha"
    repo_b = tmp_path / "repo_beta"
    for r in (repo_a, repo_b):
        r.mkdir(parents=True)
        _git(r, "init", "-b", "main")
        _git(r, "config", "user.name", "Tester")
        _git(r, "config", "user.email", "tester@example.com")
        (r / "app.py").write_text(f"# Service {r.name}\n", encoding="utf-8")
        _git(r, "add", "-A")
        _git(r, "commit", "-m", "Init fixture repo")

    cfg_file = tmp_path / "multi_projects.yaml"
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "projects": [
                    {
                        "name": "repo_alpha",
                        "local_path": str(repo_a),
                        "default_branch": "main",
                        "allowed_repo": True,
                        "github_repo": "org/repo-alpha",
                        "github_token_env": "TOKEN_ENV_ALPHA",
                        "allowed_deploy_env": "staging",
                        "allowed_channels": ["slack", "simulated"],
                        "allowed_senders": ["alice@alpha.dev"],
                        "channels": {"slack": ["C_ALPHA"]},
                        "keywords": ["billing", "alpha"],
                    },
                    {
                        "name": "repo_beta",
                        "local_path": str(repo_b),
                        "default_branch": "develop",
                        "allowed_repo": True,
                        "github_repo": "org/repo-beta",
                        "github_token_env": "TOKEN_ENV_BETA",
                        "allowed_deploy_env": "none",
                        "allowed_channels": ["telegram", "simulated"],
                        "allowed_senders": ["bob@beta.dev"],
                        "channels": {"telegram": ["tg_beta_room"]},
                        "keywords": ["checkout", "beta", "billing"],
                    },
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("TOKEN_ENV_ALPHA", "tok_alpha_isolated")
    monkeypatch.setenv("TOKEN_ENV_BETA", "tok_beta_isolated")

    cfgs = load_projects_config(str(cfg_file))
    assert len(cfgs) == 2
    assert get_project_config("repo_alpha", str(cfg_file)).get_scoped_github_token() == "tok_alpha_isolated"
    assert get_project_config("repo_beta", str(cfg_file)).get_scoped_github_token() == "tok_beta_isolated"

    # 1. Channel mapping wins over keyword text
    res_ch = resolve_target_project_with_ambiguity(
        channel="slack",
        channel_ref="C_ALPHA",
        text="checkout fails on button click",
        config_path=str(cfg_file),
    )
    assert res_ch.ambiguous is False
    assert res_ch.project_name == "repo_alpha"
    assert res_ch.matched_by == "channel_mapping"

    # 2. Ambiguous keyword ('billing' matches both) -> flags ambiguity & asks user
    res_amb = resolve_target_project_with_ambiguity(
        channel="simulated",
        text="billing endpoint returns 500 error",
        config_path=str(cfg_file),
    )
    assert res_amb.ambiguous is True
    assert set(res_amb.candidates) == {"repo_alpha", "repo_beta"}

    amb_ticket = ingest_channel_message(
        {
            "sender_name": "Alice",
            "sender_email": "alice@alpha.dev",
            "sender_id": "alice@alpha.dev",
            "channel": "simulated",
            "text": "billing endpoint returns 500 error",
        },
        enforce_allowlist=False,
        notify_on_channel=False,
        config_path=str(cfg_file),
    )
    try:
        assert amb_ticket["status"] == "needs_triage"
        assert "which project" in (amb_ticket.get("reply_message") or "").lower()
    finally:
        _cleanup_ticket(amb_ticket["id"])

    # 3. Per-repo sender/channel isolation blocks wrong sender on repo_alpha
    with pytest.raises(ChannelPermissionError):
        ingest_channel_message(
            {
                "sender_name": "Bob",
                "sender_email": "bob@beta.dev",
                "sender_id": "bob@beta.dev",
                "channel": "slack",
                "text": "Something broke in repo_alpha",
                "target_project": "repo_alpha",
            },
            enforce_allowlist=True,
            notify_on_channel=False,
            config_path=str(cfg_file),
        )

    # 4. Tickets created for repo_alpha and repo_beta stay cleanly isolated in list_support_tickets(project=...)
    t_a = ingest_channel_message(
        {
            "sender_name": "Alice",
            "sender_email": "alice@alpha.dev",
            "sender_id": "alice@alpha.dev",
            "channel": "simulated",
            "text": "alpha API returns 500",
            "target_project": "repo_alpha",
        },
        enforce_allowlist=False,
        notify_on_channel=False,
        config_path=str(cfg_file),
    )
    t_b = ingest_channel_message(
        {
            "sender_name": "Bob",
            "sender_email": "bob@beta.dev",
            "sender_id": "bob@beta.dev",
            "channel": "simulated",
            "text": "beta checkout API returns 500",
            "target_project": "repo_beta",
        },
        enforce_allowlist=False,
        notify_on_channel=False,
        config_path=str(cfg_file),
    )
    try:
        alpha_ids = {t["id"] for t in list_support_tickets(project="repo_alpha")}
        beta_ids = {t["id"] for t in list_support_tickets(project="repo_beta")}
        assert t_a["id"] in alpha_ids and t_a["id"] not in beta_ids
        assert t_b["id"] in beta_ids and t_b["id"] not in alpha_ids
    finally:
        _cleanup_ticket(t_a["id"])
        _cleanup_ticket(t_b["id"])


# =============================================================================
# 4. RBAC Roles (`viewer`, `reviewer`, `admin`) + API Rate Limit
# =============================================================================
def test_rbac_roles_csrf_and_api_rate_limiting(monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", hash_password("Admin!Pass1"))
    monkeypatch.setenv("REVIEWER_USERNAME", "reviewer")
    monkeypatch.setenv("REVIEWER_PASSWORD_HASH", hash_password("Reviewer!Pass1"))
    monkeypatch.setenv("VIEWER_USERNAME", "viewer")
    monkeypatch.setenv("VIEWER_PASSWORD_HASH", hash_password("Viewer!Pass1"))
    monkeypatch.setenv("SESSION_SECRET", "phase5-rbac-secret-session-token-key")

    client = TestClient(app)

    # Viewer login -> read-only; all mutations return 403
    v_csrf = _login_role(client, "viewer", "Viewer!Pass1")
    assert client.get("/auth/me").json()["role"] == "viewer"
    assert client.post("/ops/kill-switch", json={"enabled": True}, headers=v_csrf).status_code == 403
    assert client.post("/support/channels/telegram/toggle", json={"enabled": False}, headers=v_csrf).status_code == 403
    assert client.put("/projects/fixdesk/config", json={"allowed_deploy_env": "none"}, headers=v_csrf).status_code == 403
    assert client.post("/support/tickets/tick_missing/approve", json={}, headers=v_csrf).status_code == 403
    assert (
        client.post(
            "/upload/csv",
            files={"file": ("data.csv", io.BytesIO(b"a,b\n1,2\n"), "text/csv")},
            headers=v_csrf,
        ).status_code
        == 403
    )

    # Reviewer login -> allowed to review/approve/verify/coding-agent; blocked on admin settings/channels/repo config
    r_csrf = _login_role(client, "reviewer", "Reviewer!Pass1")
    assert client.get("/auth/me").json()["role"] == "reviewer"
    assert client.post("/ops/kill-switch", json={"enabled": True}, headers=r_csrf).status_code == 403
    assert client.post("/support/channels/telegram/toggle", json={"enabled": False}, headers=r_csrf).status_code == 403
    assert client.put("/projects/fixdesk/config", json={"allowed_deploy_env": "staging"}, headers=r_csrf).status_code == 403
    # Reaches handler cleanly (400 Ticket not found)
    assert client.post("/support/tickets/tick_missing/approve", json={}, headers=r_csrf).status_code == 400

    # Admin login -> full access including kill-switch & config
    a_csrf = _login_role(client, "admin", "Admin!Pass1")
    assert client.get("/auth/me").json()["role"] == "admin"
    ks_on = client.post("/ops/kill-switch", json={"enabled": True, "reason": "maintenance"}, headers=a_csrf)
    assert ks_on.status_code == 200
    assert ks_on.json()["kill_switch"]["enabled"] is True

    # Reset cleanly before checking API rate limit
    client.post("/ops/kill-switch", json={"enabled": False}, headers=a_csrf)
    monkeypatch.setenv("API_RATE_LIMIT_PER_MINUTE", "2")
    api_rate_limiter.reset()
    assert client.get("/ops/status").status_code == 200  # GET not rate limited
    assert client.post("/ops/kill-switch", json={"enabled": False}, headers=a_csrf).status_code == 200
    assert client.post("/ops/kill-switch", json={"enabled": False}, headers=a_csrf).status_code == 200
    assert client.post("/ops/kill-switch", json={"enabled": False}, headers=a_csrf).status_code == 429


# =============================================================================
# 5. Operational Hardening (JSON Logs, Health/Readiness, Backoff, DLQ, Kill Switch, Cost Budget, Replay)
# =============================================================================
def test_hardening_logs_readiness_dlq_killswitch_budget_and_backoff(monkeypatch, tmp_path):
    ensure_support_channel_columns(force=True)
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", hash_password("Admin!Pass2"))
    monkeypatch.setenv("SESSION_SECRET", "phase5-hardening-secret-session-key")

    client = TestClient(app)

    # 1. JSON redacting log formatter removes secrets
    formatter = JsonRedactingFormatter()
    rec = logging.LogRecord(
        name="test_logger",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Connected with token xoxb-1234567890-TOPSECRETKEY and postgresql://user:secretpass@db:5432/fixdesk",
        args=(),
        exc_info=None,
    )
    formatted = formatter.format(rec)
    parsed = json.loads(formatted)
    assert "TOPSECRETKEY" not in parsed["message"]
    assert "secretpass" not in parsed["message"]
    assert "[REDACTED_SLACK_TOKEN]" in parsed["message"]

    # 2. /healthz and /readyz
    assert client.get("/healthz").status_code == 200
    r_ready = client.get("/readyz")
    assert r_ready.status_code == 200
    assert r_ready.json()["status"] == "ready"

    # 3. Retry with exponential backoff & Gemini 429 rate-limit detection
    attempts = {"count": 0}

    def _flaky_gemini_call():
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise RuntimeError("429 ResourceExhausted: rate limit reached")
        return "ok_after_backoff"

    assert is_rate_limit_error(RuntimeError("429 ResourceExhausted")) is True
    assert retry_with_backoff(_flaky_gemini_call, max_attempts=3, base_delay=0.01, sleep_fn=lambda _d: None) == "ok_after_backoff"
    assert attempts["count"] == 3

    # 4. Daily AI token & USD cost budget guard (extending backend/cloud/budget.py)
    monkeypatch.setenv("AI_BUDGET_STATE_PATH", str(tmp_path / "budget_p5.json"))
    monkeypatch.setenv("AI_DAILY_COST_LIMIT_USD", "0.01")
    reset_budget_state()
    record_ai_usage(requests=1, input_tokens=50000, output_tokens=50000)  # cost = 0.005 + 0.02 = 0.025 > 0.01
    b_stat = get_budget_status()
    assert b_stat["estimated_cost_usd"] >= 0.01
    assert b_stat["limit_reached"] is True
    assert b_stat["alert_level"] == "exceeded"
    with pytest.raises(BudgetExceededError):
        check_budget_available()
    reset_budget_state()

    # 5. Dead-Letter Queue (DLQ) capture + Admin Retry -> Ticket Created & DLQ Resolved
    dlq_item = enqueue_dead_letter(
        channel="webhook",
        payload={
            "client_name": "DLQ Tester",
            "client_email": "dlq@example.com",
            "channel": "webhook",
            "message": "The /orders API returns 500 when page=0 (token xoxb-9999999999-SECRET)",
        },
        error_message="Simulated transient DB error postgresql://pg:secretpass@host/db",
    )
    assert "SECRET" not in json.dumps(dlq_item["payload"])
    assert "secretpass" not in dlq_item["error_message"]

    a_csrf = _login_role(client, "admin", "Admin!Pass2")
    r_dlq_list = client.get("/ops/dlq")
    assert r_dlq_list.status_code == 200
    assert any(i["id"] == dlq_item["id"] for i in r_dlq_list.json()["items"])

    r_retry = client.post(f"/ops/dlq/{dlq_item['id']}/retry", headers=a_csrf)
    assert r_retry.status_code == 200, r_retry.text
    retried_ticket_id = r_retry.json()["ticket"]["id"]
    assert r_retry.json()["dlq"]["status"] == "resolved"

    # 6. Kill Switch pauses Coding Agent, Verification, Approve, and Chat; leaves health/toggle open
    assert client.post("/ops/kill-switch", json={"enabled": True, "reason": "Emergency halt"}, headers=a_csrf).status_code == 200
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").json()["status"] == "paused"
    assert client.post("/chat", json={"query": "Total revenue?"}).status_code == 503
    assert client.post(f"/support/tickets/{retried_ticket_id}/coding-agent", json={}, headers=a_csrf).status_code == 503

    # GitHub webhook replay protection (same X-GitHub-Delivery twice -> 409)
    gh_secret = "whsec_replay_test"
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", gh_secret)
    gh_body = json.dumps({"action": "opened", "pull_request": {"number": 9999}}).encode("utf-8")
    gh_sig = "sha256=" + hmac.new(gh_secret.encode("utf-8"), gh_body, hashlib.sha256).hexdigest()
    deliv_id = f"gh-deliv-{uuid.uuid4().hex[:8]}"
    r_gh1 = client.post(
        "/webhooks/github",
        content=gh_body,
        headers={"X-Hub-Signature-256": gh_sig, "X-GitHub-Event": "pull_request", "X-GitHub-Delivery": deliv_id},
    )
    assert r_gh1.status_code == 200
    r_gh2 = client.post(
        "/webhooks/github",
        content=gh_body,
        headers={"X-Hub-Signature-256": gh_sig, "X-GitHub-Event": "pull_request", "X-GitHub-Delivery": deliv_id},
    )
    assert r_gh2.status_code == 409

    # Cleanup
    assert client.post("/ops/kill-switch", json={"enabled": False}, headers=a_csrf).status_code == 200
    _cleanup_ticket(retried_ticket_id)
    _cleanup_dlq(dlq_item["id"])


def test_background_agent_jobs_dedup_auth_and_error_handling(monkeypatch):
    from backend.hardening import reset_background_jobs
    import backend.support.service as svc

    ensure_support_channel_columns(force=True)
    reset_background_jobs()
    api_rate_limiter.reset()
    login_rate_limiter.reset()

    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", hash_password("Admin!PassJob1"))
    monkeypatch.setenv("VIEWER_USERNAME", "viewer")
    monkeypatch.setenv("VIEWER_PASSWORD_HASH", hash_password("Viewer!PassJob1"))
    monkeypatch.setenv("SESSION_SECRET", "phase5-bg-jobs-secret-session-key")
    monkeypatch.setenv("API_RATE_LIMIT_PER_MINUTE", "100")

    ticket_id = f"tick_bg_{uuid.uuid4().hex[:8]}"
    conn = get_db_connection(readonly=False)
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO support_tickets (id, client_name, client_email, channel, message, status, target_project)
            VALUES (%s, 'tester', 'tester@fixdesk.local', 'simulated', 'BG job test ticket', 'investigating', 'fixdesk');
            """,
            (ticket_id,),
        )
        cur.close()
    finally:
        conn.close()

    try:
        anon_client = TestClient(app)
        assert anon_client.get("/ops/jobs").status_code == 401
        assert anon_client.get("/ops/jobs/job_missing").status_code == 401

        client = TestClient(app)
        a_csrf = _login_role(client, "admin", "Admin!PassJob1")

        # 1. Unknown ticket & Kill Switch fail synchronously before enqueueing
        assert client.post(
            "/support/tickets/tick_missing/coding-agent?async_job=true",
            json={},
            headers=a_csrf,
        ).status_code == 400
        assert client.post("/ops/kill-switch", json={"enabled": True, "reason": "freeze"}, headers=a_csrf).status_code == 200
        assert client.post(
            f"/support/tickets/{ticket_id}/coding-agent?async_job=true",
            json={},
            headers=a_csrf,
        ).status_code == 503
        assert client.post(
            f"/support/tickets/{ticket_id}/verify?async_job=true",
            headers=a_csrf,
        ).status_code == 503
        assert client.post("/ops/kill-switch", json={"enabled": False}, headers=a_csrf).status_code == 200

        # 2. Coding Agent background job queueing, deduplication, and completion
        gate = __import__("threading").Event()
        calls = []

        def _fake_coding_agent(tid, **kwargs):
            calls.append((tid, kwargs.get("operator_name")))
            gate.wait(timeout=2.0)
            return {
                "coding_agent_run": {"status": "pr_opened", "pr_number": 77, "pr_url": "https://github.com/org/repo/pull/77"},
                "verification_report": {"passed": True, "one_line_summary": "Checks passed"},
                "ticket": {"id": tid, "status": "fix_ready"},
            }

        monkeypatch.setattr(svc, "trigger_coding_agent_for_ticket", _fake_coding_agent)

        r1 = client.post(f"/support/tickets/{ticket_id}/coding-agent?async_job=true", json={}, headers=a_csrf)
        assert r1.status_code == 202, r1.text
        j1 = r1.json()
        assert j1["deduplicated"] is False
        job_id = j1["job_id"]

        # Concurrent repeat triggers deduplication and does not spawn a second run
        r2 = client.post(f"/support/tickets/{ticket_id}/coding-agent?async_job=true", json={}, headers=a_csrf)
        assert r2.status_code == 202
        assert r2.json()["job_id"] == job_id
        assert r2.json()["deduplicated"] is True

        gate.set()
        final_job = None
        for _ in range(40):
            poll = client.get(f"/ops/jobs/{job_id}")
            assert poll.status_code == 200
            final_job = poll.json()["job"]
            if final_job["status"] in {"completed", "failed"}:
                break
            time.sleep(0.05)

        assert final_job is not None and final_job["status"] == "completed"
        assert final_job["result"]["coding_agent_run"]["pr_number"] == 77
        assert final_job["result"]["ticket"]["status"] == "fix_ready"
        assert len(calls) == 1

        # 3. Signed-in viewer can read /ops/jobs*, unknown job -> 404
        viewer_client = TestClient(app)
        _login_role(viewer_client, "viewer", "Viewer!PassJob1")
        list_res = viewer_client.get(f"/ops/jobs?ticket_id={ticket_id}&kind=coding_agent")
        assert list_res.status_code == 200
        assert any(j["job_id"] == job_id for j in list_res.json()["jobs"])
        assert viewer_client.get("/ops/jobs/job_unknown_123").status_code == 404

        # 4. Failed verification job redacts secrets in error output
        def _failing_verify(tid, **kwargs):
            raise RuntimeError("Upstream token gsk_supersecretvalue123456 failed")

        monkeypatch.setattr(svc, "run_ticket_verification", _failing_verify)
        rv = client.post(f"/support/tickets/{ticket_id}/verify?async_job=true", headers=a_csrf)
        assert rv.status_code == 202
        v_job_id = rv.json()["job_id"]
        v_final = None
        for _ in range(40):
            poll_v = client.get(f"/ops/jobs/{v_job_id}")
            v_final = poll_v.json()["job"]
            if v_final["status"] in {"completed", "failed"}:
                break
            time.sleep(0.05)

        assert v_final is not None and v_final["status"] == "failed"
        assert "gsk_supersecret" not in (v_final.get("error") or "")
        assert "[REDACTED_GROQ_KEY]" in (v_final.get("error") or "")
    finally:
        reset_background_jobs()
        _cleanup_ticket(ticket_id)
