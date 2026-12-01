# Phase 3 Design: FixDesk Coding Agent (`PHASE3_DESIGN.md`)

> **Scope Rule:** Runs on the developer laptop only (not on the `< 1 GB` RAM EC2 instance) and ONLY against the single allowed repository (`is_practice_repo: true` / `allowed_repo: true`) in `projects.yaml` (`kainth4092/fixdesk`) with a single-repo fine-grained `GITHUB_TOKEN`. Refuses all other repos and dirty checkouts. Never touches `main` and never merges.

---

## 1. LangGraph Workflow Architecture (`MemorySaver` Checkpointer)

```mermaid
flowchart TD
    Start(["Routed Ticket: frontend_bug / backend_bug / api_issue"]) --> Gate{"Allowed Repo & Clean Checkout & Budget & Token Scope?"}
    Gate -- "Disallowed repo / Dirty checkout / Broad token" --> Refuse["Refuse Cleanly & Log Audit"]
    Gate -- "Daily AI Cap Reached (backend/cloud/budget.py)" --> BudgetStop["Stop & Show Clear Budget Cap Message"]
    Gate -- "Valid" --> SetupWS["Create Isolated Git Worktree / Shallow Clone: fix/<ticket_id>-<slug>"]

    SetupWS --> Plan["1. Plan Node: Draft minimal test-first plan (checkpointer state)"]
    Plan --> Retrieve["2. Retrieve Node: Search Phase 1 RAG + read_file (path-confined, untrusted data)"]
    Retrieve --> TestFirst["3. Test-First Node: Write/locate failing reproduction test -> run_tests"]
    TestFirst --> Edit["4. Edit Node: Apply minimal patch via write_file / apply_patch"]
    Edit --> GuardCheck{"Protected File / Change Limit / Secret Check?"}
    GuardCheck -- "Violation" --> NeedsHuman["Stop: needs_human (explain protected file or size cap)"]
    GuardCheck -- "Clean" --> RunTests["5. Test Node: run_tests (allowlisted commands, stripped env, timeout)"]

    RunTests --> PassCheck{"Tests Pass?"}
    PassCheck -- "Fail & retries < 2" --> ReadFailure["Read Redacted Failure & Increment Retry"] --> Edit
    PassCheck -- "Fail & retries >= 2" --> LabelFail["Commit + Push Draft PR labeled 'tests failing'"] --> Cleanup
    PassCheck -- "Pass" --> Commit["6. Commit Node: git_commit (never main)"]
    Commit --> PushPR["7. Open PR Node: git_push (fix/... only) + create_pr (never merge)"]
    PushPR --> Report["8. Report Node: Record trace, diff, test results & PR link"] --> Cleanup["Delete Temporary Workspace"]
```

---

## 2. Safety & Isolation Controls

1. **Allowed-Repo-Only Lock (`projects.yaml`)**:
   - Every target repository must explicitly set `allowed_repo: true` (or `is_practice_repo: true`) and match `GITHUB_ALLOWED_REPO` / `GITHUB_PRACTICE_REPO` (`kainth4092/fixdesk`) when GitHub integration is enabled. Any attempt to target another repository raises `PracticeRepoRequiredError`.
2. **Isolated Worktree / Clone (`backend/coding_agent/workspace.py`)**:
   - Refuses to start if a shared checkout has uncommitted changes (`git status --porcelain`).
   - Creates a temporary directory via `tempfile.mkdtemp()` + `git worktree add -b fix/<ticket_id>-<short_slug>` (or isolated `git clone --depth 1`), verifies branch != `main`/`master`, and deletes the temporary workspace cleanly after completion.
3. **Allowlisted Tools Only (`backend/coding_agent/tools.py`)**:
   - No free terminal / no arbitrary shell (`subprocess(..., shell=False)`).
   - Expose strictly: `read_file`, `search_code`, `write_file`, `apply_patch`, `run_tests`, `git_status`, `git_diff`, `git_commit`, `git_push`, `create_pr`.
   - `resolve_safe_path()` enforces confinement inside the temporary workspace root, blocking `..` and symlink escapes.
4. **Protected Files & Change Limits (`backend/coding_agent/policy.py`)**:
   - Blocks reads on `.env*`/keys/credentials and blocks writes on `.env*`, secrets, CI/workflows (`.github/workflows/**`, `.gitlab-ci.yml`), lockfiles (`package-lock.json`, `poetry.lock`, `uv.lock`, etc.), auth/permission files, destructive migrations (`DROP`/`TRUNCATE`), and `protected_paths` from `projects.yaml` unless explicitly overridden by a human.
   - Enforces `max_files_changed` (`4` default) and `max_lines_changed` (`120` default). Larger changes stop as `needs_human`.
5. **Test Execution Sandbox (`run_tests`)**:
   - Runs only exact commands listed under `test_commands` in `projects.yaml` with a hard timeout (`CODING_AGENT_TEST_TIMEOUT=60`).
   - Strips `.env` secrets (`GOOGLE_API_KEY`, `GITHUB_TOKEN`, `TELEGRAM_BOT_TOKEN`, `POSTGRES_PASSWORD`, `DATABASE_URL`) from the subprocess environment and points DB env vars strictly to isolated test settings.
6. **GitHub Token Scope Verification (`backend/coding_agent/github_client.py`)**:
   - At startup / preflight when `GITHUB_TOKEN` is configured, verifies `permissions.admin` is `False` on `GET /repos/{owner}/{repo}` and ensures the token cannot access unrelated repositories (`GET /user/repos` scoped strictly to the single practice repo). Never pushes to `main`, never force-pushes, and never merges.
7. **Daily AI Budget & Prompt-Injection Defense**:
   - Calls `check_budget_available()` and `record_ai_usage()` from `backend/cloud/budget.py` around every LLM call; stops cleanly with an operator-visible message when the daily cap is reached.
   - Wraps ticket text, code comments, and file contents inside `<untrusted_data>...</untrusted_data>` tags and scrubs every outbound prompt, diff, test log, and PR payload with dual Phase 1 + Phase 2 `redact_secrets()`.
8. **Pluggable CLI Coding Adapter (`backend/coding_agent/adapter.py`)**:
   - Defines `CodingAgentAdapter` ABC so external CLI agents can be swapped cleanly in the future alongside the default `LangGraphCodingAgent`, with zero UI screen-clicking automation.
