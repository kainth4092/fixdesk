import { test, expect } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";

async function runAxe(page, label) {
  const results = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
    .analyze();
  expect(
    results.violations,
    `Axe violations (${label}): ${JSON.stringify(results.violations.map((v) => v.id))}`
  ).toEqual([]);
}

test.describe("Phase 5 RBAC Roles, Kill Switch, Staging Deploy, DLQ & Multi-Repo Config", () => {
  test("enforces viewer vs reviewer vs admin roles, shows Kill Switch + Staging Deploy + DLQ + Repo Config cleanly", async ({
    page,
  }) => {
    let authUser = null; // null | "viewer" | "reviewer" | "admin"
    let killSwitchEnabled = false;
    let dlqItems = [
      {
        id: "dlq_e2e_01",
        channel: "teams",
        sender_id: "aad-user-1",
        target_project: "fixdesk",
        error_message: "Transient upstream timeout [REDACTED]",
        attempts: 1,
        status: "pending",
      },
    ];
    let stagingTicket = {
      id: "tick_p5stg01",
      client_name: "Release Manager",
      client_email: "release@company.com",
      channel: "teams",
      target_project: "fixdesk",
      message: "Deploy latest tested build to staging environment",
      status: "fix_ready",
      classification: "deploy_request",
      confidence: 0.94,
      routed_agent: "deploy_agent",
      approval_token: "appr_stg_998877",
      proposed_fix: {
        fix_type: "staging_deploy",
        environment: "staging",
        workflow: "deploy-staging.yml",
        ref: "main",
        dry_run: true,
        rollback_instructions:
          "Manual rollback (staging only): revert merged PR or re-run previous healthy tag in GitHub Actions.",
      },
      deploy_status: {},
      audit_trail: [],
    };

    await page.route("http://localhost:8000/**", async (route) => {
      const req = route.request();
      const url = new URL(req.url());
      const p = url.pathname;

      if (p === "/auth/me") {
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify(
            authUser
              ? {
                  authenticated: true,
                  username: authUser,
                  role: authUser,
                  csrf_token: `csrf_${authUser}`,
                  configured: true,
                }
              : { authenticated: false, username: null, role: null, csrf_token: null, configured: true }
          ),
        });
      }
      if (p === "/auth/login" && req.method() === "POST") {
        const body = JSON.parse(req.postData() || "{}");
        const uname = String(body.username || "admin");
        authUser = uname === "viewer" ? "viewer" : uname === "reviewer" ? "reviewer" : "admin";
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            status: "SUCCESS",
            authenticated: true,
            username: authUser,
            role: authUser,
            csrf_token: `csrf_${authUser}`,
          }),
        });
      }
      if (p === "/auth/logout" && req.method() === "POST") {
        authUser = null;
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ status: "SUCCESS", authenticated: false }),
        });
      }
      if (p === "/status" || p === "/health") {
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            status: "healthy",
            database: "connected",
            pgvector_ready: true,
            sales_records: 10,
            indexed_chunks: 5,
            tools_count: 7,
            kill_switch: { enabled: killSwitchEnabled, reason: killSwitchEnabled ? "Ops halt" : "" },
          }),
        });
      }
      if (p === "/ops/status") {
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            status: "SUCCESS",
            kill_switch: { enabled: killSwitchEnabled, reason: killSwitchEnabled ? "Ops halt" : "" },
            ai_budget: {
              requests_used: 12,
              request_limit: 500,
              tokens_used: 4800,
              token_limit: 500000,
              estimated_cost_usd: 0.0012,
              cost_limit_usd: 5.0,
              alert_level: "ok",
            },
            dlq_pending_count: dlqItems.filter((d) => d.status === "pending").length,
          }),
        });
      }
      if (p === "/ops/kill-switch" && req.method() === "POST") {
        if (authUser !== "admin") {
          return route.fulfill({ status: 403, contentType: "application/json", body: JSON.stringify({ detail: "Admin required" }) });
        }
        const body = JSON.parse(req.postData() || "{}");
        killSwitchEnabled = Boolean(body.enabled);
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ status: "SUCCESS", kill_switch: { enabled: killSwitchEnabled, reason: body.reason || "" } }),
        });
      }
      if (p === "/ops/dlq") {
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "SUCCESS", items: dlqItems }) });
      }
      if (p === "/ops/dlq/dlq_e2e_01/retry" && req.method() === "POST") {
        if (authUser !== "admin") {
          return route.fulfill({ status: 403, contentType: "application/json", body: JSON.stringify({ detail: "Admin required" }) });
        }
        dlqItems = [{ ...dlqItems[0], status: "resolved", attempts: 2 }];
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "SUCCESS", dlq: dlqItems[0] }) });
      }
      if (p === "/sample-questions") {
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ starters: [] }) });
      }
      if (p === "/conversations" || p === "/sources") {
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ conversations: [], documents: [] }) });
      }
      if (p === "/support/channels") {
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            status: "SUCCESS",
            channels: [
              { id: "teams", name: "Microsoft Teams", mode: "M365 Agents Webhook", configured: false, enabled: true, status: "not_configured" },
            ],
          }),
        });
      }
      if (p === "/support/tickets") {
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ tickets: [stagingTicket], total: 1 }) });
      }
      if (p === `/support/tickets/${stagingTicket.id}`) {
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(stagingTicket) });
      }
      if (p === `/support/tickets/${stagingTicket.id}/approve` && req.method() === "POST") {
        if (!["reviewer", "admin"].includes(authUser || "")) {
          return route.fulfill({ status: 403, contentType: "application/json", body: JSON.stringify({ detail: "Requires reviewer or admin role" }) });
        }
        stagingTicket = {
          ...stagingTicket,
          status: "approved",
          approved_by: authUser,
          deploy_status: {
            status: "dispatched_dry_run",
            mode: "dry_run",
            environment: "staging",
            workflow: "deploy-staging.yml",
            ref: "main",
            rollback_instructions: stagingTicket.proposed_fix.rollback_instructions,
          },
          reply_message: "Staging deploy (dry_run) triggered cleanly with rollback guide.",
        };
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "SUCCESS", ticket: stagingTicket }) });
      }
      if (p === "/projects") {
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            status: "SUCCESS",
            database_ready: true,
            projects: [
              {
                name: "fixdesk",
                local_path: "/repo/fixdesk",
                default_branch: "main",
                github_repo: "kainth4092/fixdesk",
                github_token_env: "GITHUB_TOKEN",
                github_token_configured: false,
                allowed_deploy_env: "staging",
                deploy_workflow: "deploy-staging.yml",
                allowed_channels: ["*"],
                allowed_senders: ["*"],
                status: "indexed",
                file_count: 12,
                chunk_count: 40,
                skipped_count: 2,
              },
            ],
          }),
        });
      }
      if (p.startsWith("/projects/fixdesk/index-status")) {
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "indexed", project: { name: "fixdesk" }, file_tree: [] }) });
      }
      if (p.startsWith("/projects/fixdesk/skipped")) {
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "SUCCESS", skipped_files: [] }) });
      }
      if (p === "/projects/fixdesk/config" && req.method() === "PUT") {
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "SUCCESS" }) });
      }
      return route.fulfill({ status: 404, contentType: "application/json", body: "{}" });
    });

    const pageErrors = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/");

    // Navigate to Support Desk & open Staging Deploy ticket
    await page.getByTestId("sidebar-tab-support-desk").click();
    await expect(page.getByTestId("dlq-section")).toBeVisible();
    await page.getByText(/Deploy latest tested build to staging/i).first().click();
    await expect(page.getByTestId("staging-deploy-section")).toBeVisible();

    // Sign in as VIEWER -> Approve button hidden and read-only notice visible; Kill Switch disabled
    await page.getByTestId("gate-signin-btn").click();
    const loginDialog1 = page.getByRole("dialog", { name: "Operator Sign In" });
    await loginDialog1.locator("#auth-username").fill("viewer");
    await loginDialog1.locator("#auth-password").fill("ViewerPass!1");
    await loginDialog1.getByRole("button", { name: "Sign In", exact: true }).click();
    await expect(page.getByTestId("viewer-readonly-notice")).toBeVisible();
    await expect(page.getByRole("button", { name: /Approve Staging Deploy/i })).toHaveCount(0);

    // Sign out -> Sign in as REVIEWER -> Approve Staging Deploy works cleanly!
    await page.getByRole("button", { name: "Close ticket sheet" }).click();
    await page.getByTestId("operator-logout-btn").click();
    await page.getByTestId("operator-login-btn").click();
    const loginDialog2 = page.getByRole("dialog", { name: "Operator Sign In" });
    await loginDialog2.locator("#auth-username").fill("reviewer");
    await loginDialog2.locator("#auth-password").fill("ReviewerPass!1");
    await loginDialog2.getByRole("button", { name: "Sign In", exact: true }).click();

    // Reviewer sees Kill Switch disabled (Admin only)
    await expect(page.getByTestId("kill-switch-toggle")).toBeDisabled();

    await page.getByText(/Deploy latest tested build to staging/i).first().click();
    await page.getByRole("button", { name: /Approve Staging Deploy/i }).click();
    await page.getByRole("button", { name: /Confirm Staging Dispatch/i }).click();
    await expect(page.getByText(/dispatched dry run/i).first()).toBeVisible();

    // Sign out -> Sign in as ADMIN -> Kill Switch + DLQ Retry + Multi-Repo Config tab work & pass Axe
    await page.getByRole("button", { name: "Close ticket sheet" }).click();
    await page.getByTestId("operator-logout-btn").click();
    await page.getByTestId("operator-login-btn").click();
    const loginDialog3 = page.getByRole("dialog", { name: "Operator Sign In" });
    await loginDialog3.locator("#auth-username").fill("admin");
    await loginDialog3.locator("#auth-password").fill("AdminPass!1");
    await loginDialog3.getByRole("button", { name: "Sign In", exact: true }).click();

    await expect(page.getByTestId("kill-switch-toggle")).toBeEnabled();
    await page.getByTestId("kill-switch-toggle").click();
    await expect(page.getByTestId("kill-switch-banner")).toBeVisible();

    // Retry DLQ item cleanly
    await page.getByTestId("dlq-section").getByRole("button", { name: /^Retry$/i }).click();
    await expect(page.getByTestId("dlq-section").getByText(/\[resolved\]/i)).toBeVisible();

    await runAxe(page, "phase5-support-desk-desktop");

    // Check 05 Projects -> Repo Config tab
    await page.getByTestId("sidebar-tab-projects").click();
    await page.getByRole("tab", { name: /Repo Config/i }).click();
    await expect(page.getByTestId("repo-config-tab")).toBeVisible();
    await expect(page.getByText("GITHUB_TOKEN")).toBeVisible();
    await runAxe(page, "phase5-projects-config-desktop");

    // Check 390px mobile layout has zero overflow
    await page.setViewportSize({ width: 390, height: 844 });
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
    expect(overflow).toBe(false);
    await runAxe(page, "phase5-mobile-390px");
    expect(pageErrors).toEqual([]);
  });
});
