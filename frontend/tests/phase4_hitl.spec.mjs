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

const PNG_1X1 = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2ZkAAAAASUVORK5CYII=",
  "base64"
);

test.describe("Phase 4 HITL Auth, Verification Evidence & Approval Controls", () => {
  test("requires operator login for approval/rejection, enforces mandatory reject reason, and displays verification evidence", async ({ page }) => {
    let signedIn = false;

    const sampleTicket = {
      id: "tick_p4ui01",
      client_name: "Demo Operator",
      client_email: "demo@example.com",
      channel: "telegram",
      target_project: "fixdesk",
      message: "[fixdesk] Header Sign In button clipped on 390px viewport",
      status: "fix_ready",
      classification: "frontend_bug",
      confidence: 0.96,
      routed_agent: "frontend_agent",
      approval_token: "tok_p4demo99",
      coding_agent_run: {
        ticket_id: "tick_p4ui01",
        status: "pr_ready",
        branch_name: "fix/tick_p4ui01-header-clip",
        pr_number: 42,
        pr_url: "https://github.com/kainth4092/fixdesk/pull/42",
        pr_label: "ready for review",
        diff: "--- a/frontend/components/Header.jsx\n+++ b/frontend/components/Header.jsx\n@@ -1 +1 @@\n-overflow-hidden\n+flex-wrap",
        retries: 0,
      },
      verification_report: {
        kind: "frontend",
        passed: true,
        one_line_summary: "Playwright PASS (390px/1440px, 0 console errors, 0 failed requests, 0 accessibility violations)",
        viewports: [390, 1440],
        screenshots: [
          {
            page: "/",
            viewport: 390,
            before_file: "before_home_390.png",
            after_file: "after_home_390.png",
          },
          {
            page: "/",
            viewport: 1440,
            before_file: "before_home_1440.png",
            after_file: "after_home_1440.png",
          },
        ],
        axe_violations: [],
        console_errors: [],
        failed_requests: [],
      },
      audit_trail: [
        {
          id: 1,
          action: "VERIFICATION_PASSED",
          performed_by: "admin",
          timestamp: "2026-12-01T10:00:00Z",
        },
      ],
    };

    await page.route("**/api/evidence/**", (route) =>
      route.fulfill({ status: 200, contentType: "image/png", body: PNG_1X1 })
    );

    await page.route("http://localhost:8000/**", async (route) => {
      const req = route.request();
      const url = new URL(req.url());
      const p = url.pathname;

      if (p === "/auth/me") {
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify(
            signedIn
              ? { authenticated: true, username: "admin", csrf_token: "csrf_p4_ok", configured: true }
              : { authenticated: false, username: null, csrf_token: null, configured: true }
          ),
        });
      }
      if (p === "/auth/login" && req.method() === "POST") {
        signedIn = true;
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ status: "SUCCESS", authenticated: true, username: "admin", csrf_token: "csrf_p4_ok" }),
        });
      }
      if (p === "/status" || p === "/health") {
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ status: "healthy", database: "connected", pgvector_ready: true, sales_records: 10, indexed_chunks: 5, tools_count: 7 }),
        });
      }
      if (p === "/sample-questions") {
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ starters: [] }) });
      }
      if (p === "/conversations" || p === "/sources") {
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ conversations: [], documents: [] }) });
      }
      if (p === "/support/channels") {
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ channels: [] }) });
      }
      if (p === "/support/tickets") {
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ tickets: [sampleTicket], total: 1 }) });
      }
      if (p === `/support/tickets/${sampleTicket.id}`) {
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(sampleTicket) });
      }
      if (p === `/support/tickets/${sampleTicket.id}/approve` && req.method() === "POST") {
        expect(req.headers()["x-csrf-token"]).toBe("csrf_p4_ok");
        sampleTicket.status = "approved";
        sampleTicket.approved_by = "admin";
        sampleTicket.audit_trail.push({
          id: 2,
          action: "APPROVAL_GRANTED",
          performed_by: "admin",
          timestamp: "2026-12-01T10:02:00Z",
        });
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ status: "SUCCESS", message: "Approved", ticket: sampleTicket }),
        });
      }
      return route.fulfill({ status: 200, contentType: "application/json", body: "{}" });
    });

    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/?ticket=tick_p4ui01");

    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    await expect(dialog.getByTestId("verification-section")).toContainText("VERIFIED PASS");
    await expect(dialog.getByText("Before vs After Screenshots")).toBeVisible();

    // Logged-out operator cannot approve directly; Sign In gate is displayed
    await expect(dialog.getByTestId("gate-signin-btn")).toBeVisible();
    await expect(dialog.getByRole("button", { name: /Approve PR for Merge/i })).toHaveCount(0);
    await runAxe(page, "phase4-ticket-logged-out");

    // Sign in through modal
    await dialog.getByTestId("gate-signin-btn").click();
    const loginDialog = page.getByRole("dialog", { name: "Operator Sign In" });
    await expect(loginDialog).toBeVisible();
    await loginDialog.getByLabel("Password").fill("testpass123");
    await loginDialog.getByRole("button", { name: "Sign In", exact: true }).click();
    await expect(loginDialog).toHaveCount(0);

    // Reject requires non-empty reason
    await dialog.getByRole("button", { name: "Reject" }).click();
    const confirmRejectBtn = dialog.getByRole("button", { name: "Confirm Reject" });
    await expect(confirmRejectBtn).toBeDisabled();

    // Approve with 2-step confirmation + CSRF header check
    await dialog.getByRole("button", { name: /Approve PR for Merge/i }).click();
    await dialog.getByRole("button", { name: /Confirm Approve/i }).click();
    await expect(dialog.getByText(/Approved by admin — Awaiting Human Merge/i)).toBeVisible();
    await runAxe(page, "phase4-ticket-approved");
  });
});
