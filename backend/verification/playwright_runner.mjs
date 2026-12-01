/**
 * Playwright Visual + Accessibility + Console/Network Verification Runner
 * -----------------------------------------------------------------------
 * Runs against isolated before (base branch) and after (fix branch) servers
 * on ephemeral localhost ports using synthetic test data only.
 */
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const frontendModules = process.env.FIXDESK_FRONTEND_MODULES || path.resolve("frontend/node_modules");

function loadModule(name) {
  return require(require.resolve(name, { paths: [frontendModules, process.cwd()] }));
}

const { chromium } = loadModule("playwright");
let AxeBuilder = null;
try {
  ({ default: AxeBuilder } = loadModule("@axe-core/playwright"));
} catch {
  AxeBuilder = null;
}

function parseArgs(argv) {
  const args = {};
  for (let i = 2; i < argv.length; i += 1) {
    const key = argv[i];
    if (key.startsWith("--") && i + 1 < argv.length) {
      args[key.slice(2)] = argv[i + 1];
      i += 1;
    }
  }
  return args;
}

function sanitizeSlug(pagePath) {
  const clean = (pagePath || "/").replace(/[^a-zA-Z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  return clean || "home";
}

function redactText(str) {
  if (!str) return "";
  return String(str)
    .replace(/\b\d{6,12}:[A-Za-z0-9_-]{25,}\b/g, "[REDACTED_TELEGRAM_TOKEN]")
    .replace(/\bAIza[0-9A-Za-z_-]{15,}\b/g, "[REDACTED_API_KEY]")
    .replace(/\bgithub_pat_[A-Za-z0-9_]{12,}\b/g, "[REDACTED_GITHUB_TOKEN]")
    .replace(/postgresql(?:\+psycopg2)?:\/\/[^\s"']+/gi, "[REDACTED_DB_URL]");
}

async function run() {
  const args = parseArgs(process.argv);
  const cfgPath = args.config;
  if (!cfgPath || !fs.existsSync(cfgPath)) {
    throw new Error("Missing --config JSON file.");
  }
  const cfg = JSON.parse(fs.readFileSync(cfgPath, "utf-8"));
  const outDir = path.resolve(cfg.outDir);
  fs.mkdirSync(outDir, { recursive: true });

  const defaultExe = chromium.executablePath();
  const fallbackExe = "/home/kanish/.cache/ms-playwright/chromium-1223/chrome-linux64/chrome";
  const executablePath = fs.existsSync(defaultExe) ? defaultExe : (fs.existsSync(fallbackExe) ? fallbackExe : undefined);

  const browser = await chromium.launch({
    headless: true,
    ...(executablePath ? { executablePath } : {}),
  });

  const viewports = Array.isArray(cfg.viewports) && cfg.viewports.length ? cfg.viewports : [390, 1440];
  const pages = Array.isArray(cfg.pages) && cfg.pages.length ? cfg.pages : ["/"];
  const consoleErrors = [];
  const failedRequests = [];
  const beforeErrors = [];
  const axeViolations = [];
  const overflowIssues = [];
  const screenshots = [];

  try {
    for (const pagePath of pages) {
      const slug = sanitizeSlug(pagePath);
      for (const width of viewports) {
        const height = width <= 500 ? 844 : 900;
        const shotPair = {
          page: pagePath,
          viewport: width,
          before_file: `before_${slug}_${width}.png`,
          after_file: `after_${slug}_${width}.png`,
        };

        // 1. Capture BEFORE screenshot on base branch server (when available)
        if (cfg.beforeUrl) {
          const bCtx = await browser.newContext({ viewport: { width, height } });
          const bPage = await bCtx.newPage();
          try {
            const target = new URL(pagePath, cfg.beforeUrl).toString();
            await bPage.goto(target, { waitUntil: "domcontentloaded", timeout: 25000 });
            await bPage.waitForTimeout(300);
            await bPage.screenshot({ path: path.join(outDir, shotPair.before_file), fullPage: true });
          } catch (err) {
            beforeErrors.push({
              phase: "before",
              page: pagePath,
              viewport: width,
              error: redactText(err?.message || String(err)),
            });
          } finally {
            await bCtx.close();
          }
        } else {
          shotPair.before_file = null;
        }

        // 2. Inspect & screenshot AFTER fix branch server
        const aCtx = await browser.newContext({ viewport: { width, height } });
        const aPage = await aCtx.newPage();
        aPage.on("console", (msg) => {
          if (msg.type() === "error") {
            consoleErrors.push({
              page: pagePath,
              viewport: width,
              text: redactText(msg.text()),
            });
          }
        });
        aPage.on("pageerror", (err) => {
          consoleErrors.push({
            page: pagePath,
            viewport: width,
            text: redactText(err?.message || String(err)),
          });
        });
        aPage.on("requestfailed", (req) => {
          failedRequests.push({
            phase: "after",
            page: pagePath,
            viewport: width,
            url: redactText(req.url()),
            error: redactText(req.failure()?.errorText || "requestfailed"),
          });
        });
        aPage.on("response", (res) => {
          if (res.status() >= 400) {
            failedRequests.push({
              phase: "after",
              page: pagePath,
              viewport: width,
              url: redactText(res.url()),
              status: res.status(),
            });
          }
        });

        try {
          const target = new URL(pagePath, cfg.afterUrl).toString();
          const navResp = await aPage.goto(target, { waitUntil: "domcontentloaded", timeout: 25000 });
          if (navResp && navResp.status() >= 400) {
            failedRequests.push({
              phase: "after_nav",
              page: pagePath,
              viewport: width,
              url: target,
              status: navResp.status(),
            });
          }
          await aPage.waitForTimeout(350);
          await aPage.screenshot({ path: path.join(outDir, shotPair.after_file), fullPage: true });

          const hasOverflow = await aPage.evaluate(() => {
            return document.documentElement.scrollWidth > window.innerWidth + 1;
          });
          if (hasOverflow) {
            overflowIssues.push({ page: pagePath, viewport: width });
          }

          if (AxeBuilder) {
            const axeRes = await new AxeBuilder({ page: aPage })
              .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
              .analyze();
            for (const v of axeRes.violations || []) {
              axeViolations.push({
                page: pagePath,
                viewport: width,
                id: v.id,
                impact: v.impact || "unknown",
                description: redactText(v.help || v.description || v.id),
                count: Array.isArray(v.nodes) ? v.nodes.length : 1,
              });
            }
          }
        } catch (err) {
          failedRequests.push({
            phase: "after_nav_exception",
            page: pagePath,
            viewport: width,
            error: redactText(err?.message || String(err)),
          });
        } finally {
          await aCtx.close();
        }

        screenshots.push(shotPair);
      }
    }
  } finally {
    await browser.close();
  }

  const passed =
    consoleErrors.length === 0 &&
    failedRequests.length === 0 &&
    axeViolations.length === 0 &&
    overflowIssues.length === 0;

  const summary = {
    passed,
    viewports,
    pages,
    screenshots,
    before_errors: beforeErrors,
    console_errors: consoleErrors,
    failed_requests: failedRequests,
    axe_violations: axeViolations,
    overflow_issues: overflowIssues,
  };
  process.stdout.write(JSON.stringify(summary));
}

run().catch((err) => {
  process.stderr.write(redactText(err?.stack || String(err)));
  process.exit(1);
});
