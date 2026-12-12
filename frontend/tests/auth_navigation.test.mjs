import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { fileURLToPath } from "node:url";

const html = await readFile(new URL("../index.html", import.meta.url), "utf8");
const main = await readFile(new URL("../src/main.js", import.meta.url), "utf8");
const server = await readFile(new URL("../server.mjs", import.meta.url), "utf8");

test("authentication shell exposes registration, sign-in, and sign-out controls", () => {
  for (const id of [
    "auth-gate",
    "auth-tab-login",
    "auth-tab-register",
    "auth-form",
    "auth-email",
    "auth-password",
    "auth-submit",
    "sign-out",
  ]) {
    assert.match(html, new RegExp(`id="${id}"`));
  }
  assert.match(main, /registerAccount\(/);
  assert.match(main, /loginAccount\(/);
  assert.match(main, /logoutAccount\(/);
  assert.match(main, /getCurrentUser\(\)/);
});

test("primary navigation keeps all ten application views reachable", () => {
  const navigation = html.match(
    /<nav class="sidebar-nav"[\s\S]*?<\/nav>/
  )?.[0];
  assert.ok(navigation, "primary navigation must exist");
  const targets = [...navigation.matchAll(/data-view-target="([^"]+)"/g)].map(
    (match) => match[1]
  );
  assert.deepEqual(targets, [
    "overview",
    "markets",
    "explorer",
    "compare",
    "analysis",
    "workspace",
    "paper",
    "history",
    "connections",
    "settings",
  ]);
});

test("unconfigured static deployments use same-origin API routing", () => {
  assert.match(html, /__CHATTRADER_API_BASE_URL__/);
  assert.match(html, /window\.location\.origin/);
  assert.match(html, /window\.location\.protocol === "file:"/);
  assert.match(server, /isProduction \? "" : "http:\/\/127\.0\.0\.1:8000"/);
});

test("production frontend server rejects an insecure configured API origin", () => {
  const result = spawnSync(
    process.execPath,
    [fileURLToPath(new URL("../server.mjs", import.meta.url))],
    {
      env: {
        ...process.env,
        APP_ENV: "production",
        CHART_APP_API_BASE_URL: "http://api.example.com",
      },
      encoding: "utf8",
      timeout: 5000,
    }
  );
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /CHART_APP_API_BASE_URL must be an HTTPS origin/);
});

test("401 handling and sign-out never reload the document", () => {
  // Regression: an expired/unauthenticated session used to call
  // window.location.reload(), and every protected poll after the reload
  // 401'd again, looping full-page navigations forever. The auth gate must
  // be shown in place instead.
  assert.ok(!main.includes("location.reload"), "main.js must not reload the page");
  assert.match(
    main,
    /chattrader:unauthorized[\s\S]*?showAuthGate\("Your session has expired/
  );
  assert.match(main, /element\("sign-out"\)\?\.addEventListener\("click"[\s\S]*?showAuthGate\(\)/);
});

test("a single 401 is confirmed against the backend before showing expiry", () => {
  // Regression: any background poll's 401 used to show the expired gate
  // immediately, so a stale request racing sign-in (or a transient cold
  // instance) logged a user with a valid session straight back out. The
  // handler must re-check /api/auth/me and only expire on a confirmed 401;
  // a still-valid session refreshes the profile instead.
  assert.match(main, /function confirmCurrentSession\(\)[\s\S]*?getCurrentUser\(\)/);
  assert.match(
    main,
    /chattrader:unauthorized[\s\S]*?confirmCurrentSession\(\)[\s\S]*?showAuthGate\("Your session has expired/
  );
  assert.match(main, /if \(user\) \{[\s\S]*?renderProfile\(user\)/);
});

test("preview mode is explicit-only, with same-origin deployments probed at boot", () => {
  // Regression: preview used to be enabled whenever no API base was
  // configured, which misclassified real same-origin deployments (for
  // example behind Caddy) as static previews and hid the auth flow.
  assert.match(html, /name="chattrader-preview" content="__CHATTRADER_PREVIEW__"/);
  assert.match(html, /window\.CHATTRADER_PREVIEW = configuredPreview === "true"/);
  assert.match(html, /window\.CHATTRADER_PREVIEW_CANDIDATE/);
  assert.match(main, /backendAnswersAtThisOrigin/);
  assert.match(main, /checkHealth\(\{ timeoutMs: 5000 \}\)/);
  assert.match(server, /process\.env\.CHATTRADER_PREVIEW/);
});

test("landing page offers a prominent Try Demo entry point", () => {
  // The demo button sits in the sign-in card, before the auth form, so it is
  // visible immediately on load with its simulation disclosure attached.
  assert.match(html, /id="try-demo"/);
  assert.ok(html.indexOf('id="try-demo"') < html.indexOf('id="auth-form"'));
  assert.match(html, /Explore simulated trading — no real money\./);
  // It reuses the existing preview/demo experience instead of a new system.
  assert.match(
    main,
    /element\("try-demo"\)\?\.addEventListener\("click"[\s\S]*?enterPreviewMode\(\)/
  );
  // Signed-in shortcut lives in the sidebar by the main navigation and
  // targets the existing Paper-view Demo Simulation panel.
  assert.match(html, /id="try-demo-nav"[\s\S]*?data-view-target="paper"/);
  assert.match(main, /element\("demo-heading"\)\?\.scrollIntoView/);
  // Landing copy stays short while keeping the essential disclosures.
  assert.match(html, /Virtual funds only — no broker connection or real orders\./);
  assert.match(html, /Read-only demo\. Simulated trading — no real money, accounts, or orders\./);
});
