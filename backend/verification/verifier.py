"""
Automated Playwright (Frontend) & API (Backend) Verification Engine
------------------------------------------------------------------
Verifies a Coding Agent fix in isolated ephemeral servers on free localhost ports
using test data only, writes redacted evidence to local git-ignored disk storage,
and returns structured pass/fail telemetry for the HITL approval gate.
"""

import json
import logging
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx

from backend.coding_agent.github_client import GitHubPrClient
from backend.coding_agent.policy import dual_redact_secrets
from backend.verification.storage import (
    get_ticket_evidence_dir,
    save_verification_report,
)
from project_init.config import ProjectConfig, get_project_config

logger = logging.getLogger("fixdesk_verifier")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PLAYWRIGHT_RUNNER = Path(__file__).resolve().parent / "playwright_runner.mjs"


def find_free_port() -> int:
    """Bind an ephemeral socket on loopback and return a free TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _sanitized_server_env(workspace_root: Path, port: int, extra_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Build a restricted child environment with ZERO secrets and test-only DB isolation."""
    venv_bin = str(Path(sys.executable).parent)
    base_path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    tmp_home = str(Path(tempfile.gettempdir()) / "fixdesk_verify_home")
    Path(tmp_home).mkdir(parents=True, exist_ok=True)
    env: Dict[str, str] = {
        "PATH": f"{venv_bin}{os.pathsep}{base_path}" if venv_bin not in base_path else base_path,
        "HOME": tmp_home,
        "XDG_CACHE_HOME": str(Path(tmp_home) / ".cache"),
        "XDG_CONFIG_HOME": str(Path(tmp_home) / ".config"),
        "XDG_DATA_HOME": str(Path(tmp_home) / ".local"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "PORT": str(port),
        "TESTING": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "AI_BUDGET_STATE_PATH": str(Path(tmp_home) / "budget_verify.json"),
    }
    test_db_url = os.environ.get("CODING_AGENT_TEST_DATABASE_URL", "").strip()
    if test_db_url and "fixdesk_test" in test_db_url:
        env["DATABASE_URL"] = test_db_url
        env["POSTGRES_DB"] = "fixdesk_test"
    if extra_env:
        env.update(extra_env)
    return env


def _wait_for_http(url: str, timeout_seconds: float = 25.0) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        remaining = max(0.5, min(10.0, deadline - time.monotonic()))
        try:
            with httpx.Client(timeout=remaining) as client:
                r = client.get(url)
                if r.status_code < 600:
                    return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def _stop_process(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
    except Exception:
        pass


def _create_temp_worktree(repo_root: Path, ref: str, prefix: str) -> Path:
    temp_dir = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
    shutil.rmtree(temp_dir, ignore_errors=True)
    res = subprocess.run(
        ["git", "worktree", "add", "--detach", str(temp_dir), ref],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode == 0:
        return temp_dir
    clone_res = subprocess.run(
        ["git", "clone", "--depth", "1", "--branch", ref, f"file://{repo_root}", str(temp_dir)],
        cwd=str(repo_root.parent),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if clone_res.returncode != 0:
        raise RuntimeError(f"Could not checkout '{ref}' for verification: {dual_redact_secrets(clone_res.stderr)}")
    return temp_dir


def _cleanup_temp_worktree(repo_root: Path, temp_dir: Optional[Path]) -> None:
    if not temp_dir:
        return
    try:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(temp_dir)],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception:
        pass
    shutil.rmtree(temp_dir, ignore_errors=True)


def _start_frontend_server(work_dir: Path, cfg: ProjectConfig, port: int) -> subprocess.Popen:
    """Start an isolated frontend test server on `port` from explicit cmd, Node fixture, Next.js, or static HTML."""
    fe_sub = (work_dir / cfg.frontend_dir) if cfg.frontend_dir and (work_dir / cfg.frontend_dir).exists() else work_dir
    env = _sanitized_server_env(
        work_dir,
        port,
        extra_env={
            "NEXT_TELEMETRY_DISABLED": "1",
            "NODE_ENV": "development",
        },
    )
    main_nm = REPO_ROOT / "frontend" / "node_modules"
    if not (fe_sub / "node_modules").exists() and main_nm.exists():
        env["NODE_PATH"] = str(main_nm)
        env["PATH"] = f"{main_nm / '.bin'}{os.pathsep}{env['PATH']}"
        if (fe_sub / "package.json").exists():
            try:
                os.symlink(str(main_nm), str(fe_sub / "node_modules"))
            except OSError:
                pass

    if cfg.frontend_start_cmd:
        formatted = cfg.frontend_start_cmd.replace("{port}", str(port))
        cmd = shlex.split(formatted)
        return subprocess.Popen(cmd, cwd=str(fe_sub), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    if (fe_sub / "server.mjs").exists():
        return subprocess.Popen(
            ["node", "server.mjs", "--port", str(port)],
            cwd=str(fe_sub),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
    if (fe_sub / "server.js").exists():
        return subprocess.Popen(
            ["node", "server.js", "--port", str(port)],
            cwd=str(fe_sub),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
    pkg_json = fe_sub / "package.json"
    if pkg_json.exists():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
            scripts = pkg.get("scripts") or {}
            if "dev" in scripts and "next" in str(scripts.get("dev")):
                next_bin = (fe_sub / "node_modules" / ".bin" / "next")
                if not next_bin.exists():
                    next_bin = main_nm / ".bin" / "next"
                cmd = [str(next_bin), "dev", "--webpack", "-p", str(port), "-H", "127.0.0.1"] if next_bin.exists() else ["npx", "next", "dev", "--webpack", "-p", str(port), "-H", "127.0.0.1"]
                return subprocess.Popen(cmd, cwd=str(fe_sub), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        except Exception:
            pass

    return subprocess.Popen(
        [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
        cwd=str(fe_sub),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _start_backend_server(work_dir: Path, cfg: ProjectConfig, port: int) -> subprocess.Popen:
    """Start an isolated Python/FastAPI test server on `port` with sanitized env."""
    env = _sanitized_server_env(
        work_dir,
        port,
        extra_env={"PYTHONPATH": str(work_dir)},
    )
    if (work_dir / "backend" / "main.py").exists():
        cmd = [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)]
    elif (work_dir / "app.py").exists():
        cmd = [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)]
    elif (work_dir / "server.py").exists():
        cmd = [sys.executable, "server.py", "--port", str(port)]
    else:
        raise RuntimeError("No runnable backend entrypoint (backend/main.py, app.py, or server.py) found for API verification.")
    return subprocess.Popen(cmd, cwd=str(work_dir), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def _run_e2e_commands(work_dir: Path, cfg: ProjectConfig, after_url: str) -> Dict[str, Any]:
    if not cfg.e2e_commands:
        return {"ran": False, "passed": True, "output": "No external e2e_commands configured."}
    env = _sanitized_server_env(work_dir, 0, extra_env={"BASE_URL": after_url, "PLAYWRIGHT_BASE_URL": after_url})
    main_nm = REPO_ROOT / "frontend" / "node_modules"
    fe_sub = (work_dir / cfg.frontend_dir) if cfg.frontend_dir and (work_dir / cfg.frontend_dir).exists() else work_dir
    if main_nm.exists() and not (fe_sub / "node_modules").exists():
        env["NODE_PATH"] = str(main_nm)
        env["PATH"] = f"{main_nm / '.bin'}{os.pathsep}{env['PATH']}"

    outputs: List[str] = []
    for raw_cmd in cfg.e2e_commands:
        argv = shlex.split(raw_cmd)
        if not argv:
            continue
        res = subprocess.run(argv, cwd=str(fe_sub), env=env, capture_output=True, text=True, timeout=90)
        outputs.append(f"$ {raw_cmd} (exit={res.returncode})\n{dual_redact_secrets(res.stdout + res.stderr)[:1500]}")
        if res.returncode != 0:
            return {"ran": True, "passed": False, "output": "\n".join(outputs)}
    return {"ran": True, "passed": True, "output": "\n".join(outputs)}


def _verify_frontend_ticket(
    ticket: Dict[str, Any],
    *,
    cfg: ProjectConfig,
    before_dir: Optional[Path],
    after_dir: Path,
    before_url: Optional[str],
    after_url: Optional[str],
    mock_runner: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]],
) -> Dict[str, Any]:
    ticket_id = str(ticket.get("id") or "ticket")
    out_dir = get_ticket_evidence_dir(ticket_id)
    pages = list(cfg.verify_urls or ["/"])

    before_proc = None
    after_proc = None
    resolved_before_url = before_url
    resolved_after_url = after_url

    try:
        if mock_runner is None:
            if not resolved_after_url:
                after_port = find_free_port()
                after_proc = _start_frontend_server(after_dir, cfg, after_port)
                resolved_after_url = f"http://127.0.0.1:{after_port}"
                if not _wait_for_http(resolved_after_url, timeout_seconds=60.0):
                    raise RuntimeError(f"Fix branch frontend failed to start on {resolved_after_url}")

            if not resolved_before_url and before_dir is not None and before_dir.exists():
                before_port = find_free_port()
                before_proc = _start_frontend_server(before_dir, cfg, before_port)
                resolved_before_url = f"http://127.0.0.1:{before_port}"
                if not _wait_for_http(resolved_before_url, timeout_seconds=60.0):
                    resolved_before_url = None

            cfg_file = out_dir / ".playwright_cfg.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "beforeUrl": resolved_before_url,
                        "afterUrl": resolved_after_url,
                        "pages": pages,
                        "viewports": [390, 1440],
                        "outDir": str(out_dir),
                    }
                ),
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "FIXDESK_FRONTEND_MODULES": str(REPO_ROOT / "frontend" / "node_modules"),
            }
            try:
                proc = subprocess.run(
                    ["node", str(PLAYWRIGHT_RUNNER), "--config", str(cfg_file)],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
            finally:
                cfg_file.unlink(missing_ok=True)
            if proc.returncode != 0:
                raise RuntimeError(f"Playwright runner failed: {dual_redact_secrets(proc.stderr or proc.stdout)}")
            pw_data = json.loads(proc.stdout.strip() or "{}")
            e2e_res = _run_e2e_commands(after_dir, cfg, resolved_after_url)
        else:
            pw_data = mock_runner(
                {
                    "ticket": ticket,
                    "out_dir": str(out_dir),
                    "pages": pages,
                    "viewports": [390, 1440],
                }
            )
            e2e_res = pw_data.get("e2e_result") or {"ran": False, "passed": True, "output": ""}

        passed = bool(pw_data.get("passed")) and bool(e2e_res.get("passed", True))
        screenshots = []
        for item in pw_data.get("screenshots") or []:
            screenshots.append(
                {
                    "page": item.get("page", "/"),
                    "viewport": item.get("viewport"),
                    "before_file": item.get("before_file"),
                    "after_file": item.get("after_file"),
                    "before_url": (
                        f"/support/tickets/{ticket_id}/evidence/{item['before_file']}"
                        if item.get("before_file")
                        else None
                    ),
                    "after_url": (
                        f"/support/tickets/{ticket_id}/evidence/{item['after_file']}"
                        if item.get("after_file")
                        else None
                    ),
                }
            )

        console_errors = list(pw_data.get("console_errors") or [])
        failed_requests = list(pw_data.get("failed_requests") or [])
        axe_violations = list(pw_data.get("axe_violations") or [])
        overflow_issues = list(pw_data.get("overflow_issues") or [])

        if passed:
            one_line = (
                f"Playwright PASS (390px/1440px, 0 console errors, 0 failed requests, "
                f"0 accessibility violations)"
            )
        else:
            one_line = (
                f"Playwright FAIL ({len(console_errors)} console errors, "
                f"{len(failed_requests)} failed requests, {len(axe_violations)} axe violations, "
                f"{len(overflow_issues)} overflow)"
            )

        return {
            "kind": "frontend",
            "ticket_id": ticket_id,
            "passed": passed,
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "one_line_summary": one_line,
            "viewports": pw_data.get("viewports") or [390, 1440],
            "pages": pages,
            "screenshots": screenshots,
            "console_errors": console_errors,
            "failed_requests": failed_requests,
            "axe_violations": axe_violations,
            "overflow_issues": overflow_issues,
            "e2e_result": e2e_res,
        }
    finally:
        _stop_process(before_proc)
        _stop_process(after_proc)


def _guess_api_check_paths(ticket: Dict[str, Any], cfg: ProjectConfig) -> List[str]:
    paths: List[str] = [cfg.backend_health_path or "/health"]
    msg = str(ticket.get("message") or "")
    for m in re.findall(r"(/(?:orders|health|status|items|api/[a-zA-Z0-9_/-]+|support/[a-zA-Z0-9_/-]+)(?:\?[^\s,;]+)?)", msg):
        if m not in paths:
            paths.append(m)
    return paths[:4]


def _verify_backend_ticket(
    ticket: Dict[str, Any],
    *,
    cfg: ProjectConfig,
    before_dir: Optional[Path],
    after_dir: Path,
    mock_runner: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]],
) -> Dict[str, Any]:
    ticket_id = str(ticket.get("id") or "ticket")
    if mock_runner is not None:
        res = mock_runner({"ticket": ticket, "kind": "backend"})
        passed = bool(res.get("passed"))
        return {
            "kind": "backend",
            "ticket_id": ticket_id,
            "passed": passed,
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "one_line_summary": res.get("one_line_summary") or ("API check PASS" if passed else "API check FAIL"),
            "api_checks": res.get("api_checks") or [],
            "test_output": dual_redact_secrets(str(res.get("test_output") or "")),
            "screenshots": [],
            "console_errors": [],
            "failed_requests": [],
            "axe_violations": [],
        }

    # 1. Execute project API/unit tests cleanly inside isolated workspace
    test_outputs: List[str] = []
    tests_passed = True
    venv_bin = str(Path(sys.executable).parent)
    test_env = _sanitized_server_env(after_dir, 0)
    timeout_secs = max(90, int(os.environ.get("CODING_AGENT_TEST_TIMEOUT", "120") or "120"))
    for raw_cmd in list(cfg.test_commands or ["pytest -q"]):
        argv = shlex.split(raw_cmd)
        if not argv:
            continue
        if argv[0] in ("python", "python3"):
            argv[0] = sys.executable
        elif argv[0] == "pytest":
            argv = [sys.executable, "-m", "pytest", *argv[1:]]
        else:
            candidate = Path(venv_bin) / argv[0]
            if candidate.exists():
                argv[0] = str(candidate)
        try:
            res = subprocess.run(argv, cwd=str(after_dir), env=test_env, capture_output=True, text=True, timeout=timeout_secs)
            test_outputs.append(f"$ {raw_cmd} (exit={res.returncode})\n{dual_redact_secrets(res.stdout + res.stderr)[-1800:]}")
            if res.returncode != 0:
                tests_passed = False
        except subprocess.TimeoutExpired:
            tests_passed = False
            test_outputs.append(f"$ {raw_cmd} timed out after {timeout_secs}s")

    # 2. Before vs after HTTP request checks against isolated test servers on free ports
    check_paths = _guess_api_check_paths(ticket, cfg)
    before_proc = None
    after_proc = None
    api_checks: List[Dict[str, Any]] = []
    http_ok = True
    try:
        before_port = find_free_port() if (before_dir and before_dir.exists()) else None
        after_port = find_free_port()

        if before_port is not None and before_dir is not None:
            before_proc = _start_backend_server(before_dir, cfg, before_port)
            _wait_for_http(f"http://127.0.0.1:{before_port}{check_paths[0]}", timeout_seconds=20.0)

        after_proc = _start_backend_server(after_dir, cfg, after_port)
        if not _wait_for_http(f"http://127.0.0.1:{after_port}{check_paths[0]}", timeout_seconds=20.0):
            http_ok = False
            api_checks.append({"path": check_paths[0], "before_status": None, "after_status": 503, "error": "Backend test server did not start."})
        else:
            with httpx.Client(timeout=8.0) as client:
                for p in check_paths:
                    b_status = None
                    b_body = ""
                    if before_port is not None:
                        try:
                            br = client.get(f"http://127.0.0.1:{before_port}{p}")
                            b_status = br.status_code
                            b_body = dual_redact_secrets(br.text[:240])
                        except Exception as exc:
                            b_body = dual_redact_secrets(str(exc))
                    a_status = None
                    a_body = ""
                    try:
                        ar = client.get(f"http://127.0.0.1:{after_port}{p}")
                        a_status = ar.status_code
                        a_body = dual_redact_secrets(ar.text[:240])
                        if a_status >= 500:
                            http_ok = False
                    except Exception as exc:
                        a_body = dual_redact_secrets(str(exc))
                        http_ok = False
                    api_checks.append(
                        {
                            "path": p,
                            "before_status": b_status,
                            "before_body": b_body,
                            "after_status": a_status,
                            "after_body": a_body,
                        }
                    )
    finally:
        _stop_process(before_proc)
        _stop_process(after_proc)

    passed = tests_passed and http_ok
    one_line = (
        f"Backend verification PASS ({len(api_checks)} endpoint check(s), tests passed)"
        if passed
        else f"Backend verification FAIL (tests_passed={tests_passed}, http_ok={http_ok})"
    )
    return {
        "kind": "backend",
        "ticket_id": ticket_id,
        "passed": passed,
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "one_line_summary": one_line,
        "api_checks": api_checks,
        "test_output": "\n".join(test_outputs),
        "screenshots": [],
        "console_errors": [],
        "failed_requests": [] if http_ok else [c for c in api_checks if (c.get("after_status") or 500) >= 500],
        "axe_violations": [],
    }


def _post_pr_verification_summary(
    *,
    ticket: Dict[str, Any],
    report: Dict[str, Any],
    coding_run: Dict[str, Any],
    cfg: ProjectConfig,
    github_client: Optional[GitHubPrClient] = None,
) -> None:
    pr_num = coding_run.get("pr_number")
    if not pr_num:
        return
    gh = github_client or GitHubPrClient(
        practice_repo=cfg.github_repo,
        token_env=cfg.github_token_env,
    )
    ui_base = (os.environ.get("FRONTEND_PUBLIC_URL") or "http://localhost:3000").rstrip("/")
    ticket_id = str(ticket.get("id") or "")
    evidence_link = f"{ui_base}/?ticket={ticket_id}"
    status_badge = "PASS" if report.get("passed") else "FAIL"
    shots = report.get("screenshots") or []
    lines = [
        f"## Phase 4 Verification Report: **{status_badge}**",
        f"- **Summary:** {report.get('one_line_summary')}",
        f"- **Screenshots captured:** `{len(shots) * 2}` (before & after at 390px / 1440px)" if shots else f"- **API Checks:** `{len(report.get('api_checks') or [])}` endpoint(s)",
        f"- **Evidence & Approval UI:** {evidence_link}",
    ]
    if report.get("axe_violations"):
        lines.append(f"- **Accessibility violations:** `{len(report['axe_violations'])}`")
    if report.get("console_errors"):
        lines.append(f"- **Console errors:** `{len(report['console_errors'])}`")
    gh.post_pr_comment(int(pr_num), "\n".join(lines))


def verify_ticket_fix(
    ticket: Dict[str, Any],
    *,
    coding_run: Optional[Dict[str, Any]] = None,
    config_path: Optional[str] = None,
    before_dir: Optional[Path] = None,
    after_dir: Optional[Path] = None,
    before_url: Optional[str] = None,
    after_url: Optional[str] = None,
    mock_runner: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    github_client: Optional[GitHubPrClient] = None,
) -> Dict[str, Any]:
    """
    Run Playwright (frontend_bug) or API (backend_bug/api_issue) verification on isolated worktrees,
    store screenshots & report in git-ignored `./data/verifications/<ticket_id>/`,
    and comment on the PR with a redacted summary & FixDesk evidence link.
    """
    ticket_id = str(ticket.get("id") or "ticket")
    project_name = str(ticket.get("target_project") or "fixdesk").strip()
    cfg = get_project_config(project_name, config_path=config_path)
    run_info = coding_run if coding_run is not None else (ticket.get("coding_agent_run") or {})
    classification = str(ticket.get("classification") or "backend_bug").lower()

    temp_before: Optional[Path] = None
    temp_after: Optional[Path] = None
    try:
        resolved_before_dir = Path(before_dir).resolve() if before_dir else None
        resolved_after_dir = Path(after_dir).resolve() if after_dir else None

        if mock_runner is None and resolved_after_dir is None and not after_url:
            branch_name = str(run_info.get("branch_name") or "").strip()
            base_branch = cfg.default_branch or "main"
            if branch_name:
                subprocess.run(["git", "fetch", "origin", branch_name], cwd=str(cfg.root_path), capture_output=True, text=True, timeout=15)
                ref_after = branch_name
                # Prefer local or origin/<branch_name>
                chk = subprocess.run(["git", "rev-parse", "--verify", branch_name], cwd=str(cfg.root_path), capture_output=True, text=True)
                if chk.returncode != 0:
                    ref_after = f"origin/{branch_name}"
                temp_after = _create_temp_worktree(cfg.root_path, ref_after, f"fixdesk_verify_after_{ticket_id}_")
                resolved_after_dir = temp_after
                temp_before = _create_temp_worktree(cfg.root_path, base_branch, f"fixdesk_verify_before_{ticket_id}_")
                resolved_before_dir = temp_before
            else:
                resolved_after_dir = cfg.root_path

        if classification == "frontend_bug":
            report = _verify_frontend_ticket(
                ticket,
                cfg=cfg,
                before_dir=resolved_before_dir,
                after_dir=resolved_after_dir or cfg.root_path,
                before_url=before_url,
                after_url=after_url,
                mock_runner=mock_runner,
            )
        else:
            report = _verify_backend_ticket(
                ticket,
                cfg=cfg,
                before_dir=resolved_before_dir,
                after_dir=resolved_after_dir or cfg.root_path,
                mock_runner=mock_runner,
            )

        # Fail closed if the coding agent's unit tests did not pass
        if run_info and run_info.get("final_test_passed") is False:
            report["passed"] = False
            report["one_line_summary"] = f"Unit tests failed; {report.get('one_line_summary', '')}".strip("; ")

        saved = save_verification_report(ticket_id, report)
        try:
            _post_pr_verification_summary(
                ticket=ticket,
                report=saved,
                coding_run=run_info,
                cfg=cfg,
                github_client=github_client,
            )
        except Exception as exc:
            logger.warning(f"Could not post PR verification summary for {ticket_id}: {dual_redact_secrets(str(exc))}")
        return saved
    finally:
        _cleanup_temp_worktree(cfg.root_path, temp_before)
        _cleanup_temp_worktree(cfg.root_path, temp_after)
