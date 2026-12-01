"""
Offline Automated Pytest Suite for Phase 4 Human-in-the-Loop & Verification
---------------------------------------------------------------------------
Tests single-user auth + CSRF + rate limit, UI-only approval, mandatory
rejection reason, channel reply routing, PR merge polling & signed webhook,
real Playwright + Axe verification (pass & fail paths on a fixture web app),
backend API before/after checks, secret redaction, and audit log completeness.
"""

import hashlib
import hmac
import json
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml
from fastapi.testclient import TestClient

from backend.auth import hash_password, login_rate_limiter
from backend.coding_agent.github_client import GitHubPrClient, verify_github_webhook_signature
from backend.coding_agent.pr_poller import poll_open_prs_once
from backend.main import app
from backend.support.channels.telegram import TelegramAdapter
from backend.support.service import (
    ensure_support_channel_columns,
    get_support_ticket,
    ingest_channel_message,
    run_ticket_verification,
    submit_support_message,
    trigger_coding_agent_for_ticket,
)
from mcp_server.support_tools import get_db_connection


class RecordingAdapter(TelegramAdapter):
    """In-memory adapter capturing outbound plain-text replies sent to the channel thread."""

    def __init__(self) -> None:
        super().__init__()
        self.sent_replies: List[Dict[str, Any]] = []

    def is_configured(self) -> bool:
        return True

    def send_reply(self, thread_id: str | None, text: str, metadata: Dict[str, Any] | None = None) -> bool:
        self.sent_replies.append({"thread_id": thread_id, "text": text, "metadata": metadata or {}})
        return True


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


def _create_ui_fixture_repo(tmp_path: Path, *, break_after: bool = False) -> Dict[str, Any]:
    """Build a throwaway fixture web app repo on main + fix capability (Node HTTP server)."""
    bare_dir = tmp_path / "ui_remote.git"
    repo_dir = tmp_path / "ui-fixture"
    bare_dir.mkdir(parents=True, exist_ok=True)
    _git(bare_dir, "init", "--bare", "-b", "main")

    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "FixDesk Tester")
    _git(repo_dir, "config", "user.email", "tester@example.com")

    # Base branch contains a deliberate UI overflow/buggy button banner
    (repo_dir / "server.mjs").write_text(
        textwrap.dedent("""\
            import http from "node:http";
            const portArgIdx = process.argv.indexOf("--port");
            const port = Number(portArgIdx !== -1 ? process.argv[portArgIdx + 1] : (process.env.PORT || 3999));

            const HTML = `<!doctype html>
            <html lang="en">
              <head><meta charset="utf-8"><title>FixDesk Demo Store</title></head>
              <body style="margin:0;padding:16px;font-family:sans-serif;background:#ffffff;color:#111111;">
                <main>
                  <h1>Fixture Orders View</h1>
                  <div style="width:1200px;">Overflowing layout bug on 390px</div>
                </main>
              </body>
            </html>`;

            const server = http.createServer((req, res) => {
              if (req.url === "/health") {
                res.writeHead(200, { "content-type": "application/json" });
                res.end(JSON.stringify({ ok: true }));
                return;
              }
              res.writeHead(200, { "content-type": "text/html; charset=utf-8" });
              res.end(HTML);
            });
            server.listen(port, "127.0.0.1");
        """),
        encoding="utf-8",
    )
    (repo_dir / "test_ui.py").write_text(
        textwrap.dedent("""\
            from pathlib import Path

            def test_fixture_html_accessible():
                src = Path("server.mjs").read_text(encoding="utf-8")
                assert "<main>" in src
        """),
        encoding="utf-8",
    )

    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", "Base fixture UI with overflow bug")
    _git(repo_dir, "remote", "add", "origin", str(bare_dir))
    _git(repo_dir, "push", "-u", "origin", "main")

    # Optionally create a broken after branch directly or return clean cfg for coding agent
    cfg_path = tmp_path / "projects_ui.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "projects": [
                    {
                        "name": "fixture-ui",
                        "local_path": str(repo_dir),
                        "default_branch": "main",
                        "allowed_repo": True,
                        "is_practice_repo": True,
                        "github_repo": "owner/fixture-ui",
                        "frontend_dir": ".",
                        "verify_urls": ["/"],
                        "test_commands": [f"{sys.executable} -m pytest -q"],
                        "max_files_changed": 4,
                        "max_lines_changed": 120,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return {"repo_dir": repo_dir, "cfg_path": str(cfg_path), "break_after": break_after}


def test_auth_login_rate_limit_csrf_and_readonly_access(monkeypatch):
    from backend.auth import verify_password
    pw = "StrongPass!99"
    hashed = hash_password(pw)
    assert "$" not in hashed
    assert verify_password(pw, hashed) is True
    # Backward compatibility with legacy `$` separator format
    assert verify_password(pw, hashed.replace(":", "$")) is True

    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", hashed)
    monkeypatch.setenv("SESSION_SECRET", "super-secret-test-session-key-123456")
    login_rate_limiter.reset()

    client = TestClient(app)

    # Read-only screens remain accessible without login
    assert client.get("/health").status_code == 200
    assert client.get("/support/tickets").status_code == 200
    assert client.get("/support/channels").status_code == 200
    me_anon = client.get("/auth/me").json()
    assert me_anon["authenticated"] is False

    # Anonymous mutation calls blocked with 401
    assert client.post("/support/tickets/tick_x/approve", json={}).status_code == 401
    assert client.post("/support/tickets/tick_x/reject", json={"reason": "no"}).status_code == 401
    assert client.post("/support/tickets/tick_x/coding-agent", json={}).status_code == 401
    assert client.post("/support/tickets/tick_x/verify").status_code == 401

    # Rate limiting triggers HTTP 429 after 5 failed attempts
    for _ in range(5):
        r = client.post("/auth/login", json={"username": "admin", "password": "wrong"})
        assert r.status_code == 401
    r_limited = client.post("/auth/login", json={"username": "admin", "password": pw})
    assert r_limited.status_code == 429

    # Reset limiter & verify real login sets httpOnly cookie + CSRF token
    login_rate_limiter.reset()
    r_ok = client.post("/auth/login", json={"username": "admin", "password": pw})
    assert r_ok.status_code == 200
    assert "fixdesk_session=" in r_ok.headers.get("set-cookie", "")
    assert "httponly" in r_ok.headers.get("set-cookie", "").lower()
    csrf = r_ok.json()["csrf_token"]

    # Missing or wrong CSRF token on mutation returns 403
    assert client.post("/support/tickets/tick_nonexistent/approve", json={}).status_code == 403
    assert (
        client.post(
            "/support/tickets/tick_nonexistent/approve",
            json={},
            headers={"X-CSRF-Token": "wrong-csrf"},
        ).status_code
        == 403
    )

    # Valid CSRF reaches route handler cleanly (400 Ticket not found)
    res_valid = client.post(
        "/support/tickets/tick_nonexistent/approve",
        json={},
        headers={"X-CSRF-Token": csrf},
    )
    assert res_valid.status_code == 400


def test_channels_cannot_approve_and_rejection_reason_required(monkeypatch, operator_auth):
    ensure_support_channel_columns(force=True)
    client = TestClient(app)
    csrf_headers = operator_auth(client)

    # 1. Explicit action="approve" via /support/messages gets HTTP 403
    r_forbidden = client.post(
        "/support/messages",
        json={"message": "Looks good", "channel": "webhook", "action": "approve"},
    )
    assert r_forbidden.status_code == 403

    # 2. Sending "approve" or "approve ticket ..." in a channel must fail (flags ticket, never approves)
    recorder = RecordingAdapter()
    flagged = ingest_channel_message(
        {
            "sender_name": "Phone User",
            "sender_id": "999",
            "channel": "telegram",
            "text": "approve",
            "thread_id": "tg_999",
            "external_message_id": "tg_approve_attempt_1",
        },
        enforce_allowlist=False,
        adapter=recorder,
    )
    try:
        assert flagged["is_flagged"] is True
        assert flagged["status"] == "flagged"
    finally:
        _cleanup_ticket(flagged["id"])

    # 3. Rejection reason is strictly required
    ticket = submit_support_message(
        message="Fix bug in orders",
        client_name="Test Op",
        client_email="op@example.com",
        channel="simulated",
    )
    try:
        r_blank = client.post(
            f"/support/tickets/{ticket['id']}/reject",
            json={"reason": "   "},
            headers=csrf_headers,
        )
        assert r_blank.status_code == 400
    finally:
        _cleanup_ticket(ticket["id"])


def test_github_webhook_signature_and_pr_poller_transitions(monkeypatch, tmp_path, operator_auth):
    ensure_support_channel_columns(force=True)
    client = TestClient(app)

    # Webhook disabled cleanly when GITHUB_WEBHOOK_SECRET is unset
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    r_disabled = client.post("/webhooks/github", json={"action": "closed"})
    assert r_disabled.status_code == 503

    # Signature helper verification
    secret = "whsec_test_12345"
    body = b'{"action":"closed","pull_request":{"number":88,"merged":true}}'
    sig = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    assert verify_github_webhook_signature(secret, body, sig) is True
    assert verify_github_webhook_signature(secret, body, "sha256=bad") is False

    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secret)
    r_bad_sig = client.post(
        "/webhooks/github",
        content=body,
        headers={"X-Hub-Signature-256": "sha256=deadbeef", "X-GitHub-Event": "pull_request"},
    )
    assert r_bad_sig.status_code == 403

    # Create an approved ticket with PR #88 and test signed webhook merge + polling
    tid = "tick_p4poll01"
    tid2 = "tick_p4poll02"
    _cleanup_ticket(tid)
    _cleanup_ticket(tid2)
    conn = get_db_connection(readonly=False)
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO support_tickets (
                id, client_name, client_email, channel, target_project, message,
                status, classification, approval_token, coding_agent_run, verification_report
            )
            VALUES (%s, 'Demo', 'demo@example.com', 'telegram', 'fixdesk', 'Fix orders',
                    'approved', 'backend_bug', 'tok_poll', %s, %s);
            """,
            (
                tid,
                json.dumps({"pr_number": 88, "branch_name": "fix/tick_p4poll01", "pr_url": "https://github.com/o/r/pull/88"}),
                json.dumps({"one_line_summary": "Backend verification PASS"}),
            ),
        )
        cur.close()
    finally:
        conn.close()

    try:
        # 1. Signed webhook detects PR merged
        wh_body = json.dumps(
            {
                "action": "closed",
                "pull_request": {
                    "number": 88,
                    "state": "closed",
                    "merged": True,
                    "merged_by": {"login": "kanish"},
                    "html_url": "https://github.com/o/r/pull/88",
                    "head": {"ref": "fix/tick_p4poll01"},
                },
            }
        ).encode("utf-8")
        wh_sig = "sha256=" + hmac.new(secret.encode("utf-8"), wh_body, hashlib.sha256).hexdigest()
        r_wh = client.post(
            "/webhooks/github",
            content=wh_body,
            headers={"X-Hub-Signature-256": wh_sig, "X-GitHub-Event": "pull_request"},
        )
        assert r_wh.status_code == 200
        assert r_wh.json()["new_status"] == "merged"

        # 2. Verify PR poller detects closed-without-merge on another ticket
        conn = get_db_connection(readonly=False)
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO support_tickets (
                id, client_name, client_email, channel, target_project, message,
                status, classification, coding_agent_run
            )
            VALUES (%s, 'Demo', 'demo@example.com', 'telegram', 'fixdesk', 'Fix UI',
                    'fix_ready', 'frontend_bug', %s);
            """,
            (tid2, json.dumps({"pr_number": 89, "branch_name": "fix/tick_p4poll02", "pr_url": "local-pr://89"})),
        )
        cur.close()
        conn.close()

        pr_store = tmp_path / "pr_89.json"
        pr_store.write_text(
            json.dumps({"pr_number": 89, "state": "closed", "merged": False, "pr_url": "local-pr://89"}),
            encoding="utf-8",
        )
        gh = GitHubPrClient(token="", practice_repo="kainth4092/fixdesk", offline_store_path=pr_store)
        recorder = RecordingAdapter()
        poll_res = poll_open_prs_once(github_client=gh, adapter=recorder, ticket_id=tid2)
        assert tid2 in poll_res["updated"]
        assert get_support_ticket(tid2)["status"] == "closed"
        assert recorder.sent_replies and "closed in github without merging" in recorder.sent_replies[-1]["text"].lower()
        _cleanup_ticket(tid2)
    finally:
        _cleanup_ticket(tid)
        _cleanup_ticket(tid2)


def test_real_playwright_verification_pass_and_fail_end_to_end(tmp_path, monkeypatch, operator_auth):
    """
    Real Chromium Playwright + Axe verification on a throwaway fixture web app:
    1. PASS path: fix removes layout overflow -> real 390px & 1440px before/after PNGs saved
       in VERIFICATION_STORAGE_DIR (never in git), ticket becomes `fix_ready`,
       channel receives PR ready + verification reply, web UI operator approves with CSRF,
       PR stays unmerged (default AUTO_MERGE_ON_APPROVAL=false), audit_log records operator name.
    2. FAIL path: deliberate UI error (console.error + Axe violation) -> ticket becomes
       `verification_failed` (never `fix_ready`) and notifies thread.
    """
    ensure_support_channel_columns(force=True)
    storage_dir = tmp_path / "app_verifications"
    monkeypatch.setenv("VERIFICATION_STORAGE_DIR", str(storage_dir))
    monkeypatch.setenv("AI_BUDGET_STATE_PATH", str(tmp_path / "budget.json"))
    monkeypatch.setenv("PROJECTS_CONFIG_PATH", "")
    monkeypatch.setenv("AUTO_MERGE_ON_APPROVAL", "false")

    fx = _create_ui_fixture_repo(tmp_path)
    monkeypatch.setenv("PROJECTS_CONFIG_PATH", fx["cfg_path"])

    pr_store = tmp_path / "pr_ui.json"
    gh = GitHubPrClient(token="", practice_repo="owner/fixture-ui", offline_store_path=pr_store)
    recorder = RecordingAdapter()

    # Fake secret injected in stderr/message must be redacted in report & PR comment
    fake_api_key = "AIzaSyPhase4FakeKeyShouldBeScrubbed999"

    def mock_pass_llm(phase: str, _ctx: Dict[str, Any]) -> Dict[str, Any]:
        if phase == "plan":
            return {
                "root_cause": "Fixed 1200px container causes horizontal overflow at 390px mobile viewport.",
                "plan_summary": "Add overflow repro test and replace width:1200px with max-width:100%.",
                "suspected_files": ["server.mjs", "test_ui.py"],
            }
        if phase == "test_first":
            return {
                "summary": "Add failing responsive layout test",
                "edits": [
                    {
                        "action": "apply_patch",
                        "file_path": "test_ui.py",
                        "old_text": "    assert \"<main>\" in src",
                        "new_text": "    assert \"<main>\" in src\n    assert \"width:1200px\" not in src",
                    }
                ],
            }
        return {
            "summary": "Replace fixed width:1200px with max-width:100%.",
            "commit_message": "fix(ui): remove horizontal overflow on 390px viewport",
            "edits": [
                {
                    "action": "apply_patch",
                    "file_path": "server.mjs",
                    "old_text": '<div style="width:1200px;">Overflowing layout bug on 390px</div>',
                    "new_text": '<div style="max-width:100%;">Responsive container fixed</div>',
                }
            ],
        }

    ticket = ingest_channel_message(
        {
            "sender_name": "Kanish",
            "sender_id": "101",
            "channel": "telegram",
            "thread_id": "tg_ui_pass",
            "external_message_id": "msg_ui_pass_1",
            "text": f"[fixture-ui] Responsive UI overflow on 390px viewport (ref {fake_api_key})",
        },
        enforce_allowlist=False,
        adapter=recorder,
        notify_on_channel=True,
    )
    tid = ticket["id"]
    try:
        res = trigger_coding_agent_for_ticket(
            tid,
            operator_name="admin",
            llm_runner=mock_pass_llm,
            github_client=gh,
            run_verification=True,
            channel_adapter=recorder,
        )
        updated = res["ticket"]
        ver = res["verification_report"]
        assert ver["passed"] is True
        assert updated["status"] == "fix_ready"
        assert len(ver["screenshots"]) == 2
        assert fake_api_key not in json.dumps(ver)

        # Real before & after PNG files exist on local disk storage
        for shot in ver["screenshots"]:
            assert (storage_dir / tid / shot["before_file"]).exists()
            assert (storage_dir / tid / shot["after_file"]).exists()

        # PR comment includes verification summary and link, zero secret
        pr_json = json.loads(pr_store.read_text(encoding="utf-8"))
        assert pr_json["merged"] is False
        assert any("Phase 4 Verification Report" in c["body"] for c in pr_json.get("comments", []))
        assert fake_api_key not in json.dumps(pr_json)

        # Evidence serving + traversal blocking via HTTP API
        client = TestClient(app)
        csrf_headers = operator_auth(client)
        shot_name = ver["screenshots"][0]["after_file"]
        r_img = client.get(f"/support/tickets/{tid}/evidence/{shot_name}")
        assert r_img.status_code == 200
        assert r_img.headers["content-type"].startswith("image/png")
        assert client.get(f"/support/tickets/{tid}/evidence/..%2Fsecret.png").status_code in (400, 403, 404)

        # Channel thread received PR ready + verification reply
        assert any("ready for review" in m["text"].lower() and "playwright pass" in m["text"].lower() for m in recorder.sent_replies)

        # Operator approves in UI -> state `approved` (NOT merged automatically), audit records `admin`, channel notified
        r_app = client.post(f"/support/tickets/{tid}/approve", json={}, headers=csrf_headers)
        assert r_app.status_code == 200
        approved_ticket = r_app.json()["ticket"]
        assert approved_ticket["status"] == "approved"
        assert approved_ticket["approved_by"] == "admin"
        assert json.loads(pr_store.read_text(encoding="utf-8"))["merged"] is False
        actions = [(a["action"], a["performed_by"]) for a in approved_ticket["audit_trail"]]
        assert ("CODING_AGENT_STARTED", "admin") in actions
        assert ("VERIFICATION_PASSED", "admin") in actions
        assert ("APPROVAL_GRANTED", "admin") in actions

        # FAIL PATH: break UI purposefully (console.error + missing lang / axe fail) -> verification_failed!
        broken_dir = tmp_path / "broken_after"
        broken_dir.mkdir()
        (broken_dir / "server.mjs").write_text(
            textwrap.dedent("""\
                import http from "node:http";
                const port = Number(process.argv[process.argv.indexOf("--port") + 1] || 4001);
                http.createServer((req, res) => {
                  res.writeHead(200, { "content-type": "text/html" });
                  res.end("<html><body><img src='/missing.png'><script>console.error('UI_BREAK');</script></body></html>");
                }).listen(port, "127.0.0.1");
            """),
            encoding="utf-8",
        )
        fail_out = run_ticket_verification(
            tid,
            operator_name="admin",
            config_path=fx["cfg_path"],
            before_dir=fx["repo_dir"],
            after_dir=broken_dir,
            github_client=gh,
            adapter=recorder,
        )
        assert fail_out["verification_report"]["passed"] is False
        assert fail_out["ticket"]["status"] == "verification_failed"
        assert len(fail_out["verification_report"]["console_errors"]) >= 1
        assert len(fail_out["verification_report"]["axe_violations"]) >= 1
        assert any("verification failed" in m["text"].lower() for m in recorder.sent_replies)
    finally:
        _cleanup_ticket(tid)


def test_backend_api_before_after_verification_and_optional_auto_merge(tmp_path, monkeypatch, operator_auth):
    """Verify backend/API before/after HTTP checks against an isolated test server + opt-in guarded auto-merge."""
    ensure_support_channel_columns(force=True)
    monkeypatch.setenv("VERIFICATION_STORAGE_DIR", str(tmp_path / "be_ver"))

    # Create a tiny backend fixture directory with server.py exposing /health and /orders
    before_dir = tmp_path / "be_before"
    after_dir = tmp_path / "be_after"
    before_dir.mkdir()
    after_dir.mkdir()

    (before_dir / "server.py").write_text(
        textwrap.dedent("""\
            import http.server, json, sys
            port = int(sys.argv[sys.argv.index("--port") + 1])
            class H(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    code = 500 if "page=0" in self.path else 200
                    self.send_response(code)
                    self.end_headers()
                    self.wfile.write(b'{"ok":false}')
                def log_message(self, *a): pass
            http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
        """),
        encoding="utf-8",
    )
    (after_dir / "server.py").write_text(
        textwrap.dedent("""\
            import http.server, sys
            port = int(sys.argv[sys.argv.index("--port") + 1])
            class H(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"ok":true,"orders":[]}')
                def log_message(self, *a): pass
            http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
        """),
        encoding="utf-8",
    )
    (after_dir / "test_api.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    cfg_path = tmp_path / "projects_be.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "projects": [
                    {
                        "name": "fixture-be",
                        "local_path": str(after_dir),
                        "default_branch": "main",
                        "allowed_repo": True,
                        "is_practice_repo": True,
                        "auto_merge_on_approval": True,
                        "github_repo": "owner/fixture-be",
                        "test_commands": [f"{sys.executable} -m pytest -q"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PROJECTS_CONFIG_PATH", str(cfg_path))

    tid = "tick_p4be01"
    conn = get_db_connection(readonly=False)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO support_tickets (
            id, client_name, client_email, channel, target_project, message,
            status, classification, coding_agent_run
        )
        VALUES (%s, 'API Caller', 'api@example.com', 'webhook', 'fixture-be',
                'the /orders?page=0 API returns 500', 'investigating', 'api_issue', %s);
        """,
        (tid, json.dumps({"pr_number": 91, "pr_url": "local-pr://91", "final_test_passed": True})),
    )
    cur.close()
    conn.close()

    pr_store = tmp_path / "pr_91.json"
    pr_store.write_text(json.dumps({"pr_number": 91, "checks_passed": True, "merged": False}), encoding="utf-8")
    gh = GitHubPrClient(token="", practice_repo="owner/fixture-be", offline_store_path=pr_store)

    try:
        out = run_ticket_verification(
            tid,
            operator_name="admin",
            config_path=str(cfg_path),
            before_dir=before_dir,
            after_dir=after_dir,
            github_client=gh,
        )
        rep = out["verification_report"]
        assert rep["passed"] is True
        orders_check = [c for c in rep["api_checks"] if "/orders" in c["path"]][0]
        assert orders_check["before_status"] == 500
        assert orders_check["after_status"] == 200
        assert out["ticket"]["status"] == "fix_ready"

        # With auto_merge_on_approval=true AND checks_passed=true, approval merges cleanly
        from backend.support.service import approve_support_ticket
        merged = approve_support_ticket(tid, operator_name="admin", github_client=gh)
        assert merged["status"] == "merged"
        assert json.loads(pr_store.read_text(encoding="utf-8"))["merged"] is True
    finally:
        _cleanup_ticket(tid)
