import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { PLATFORMS } from "../src/pages/connections.js";
import {
  MARKET_DATA_STATE_LABELS,
  ONBOARDING_PROVIDER_IDS,
  ONBOARDING_STATE_LABELS,
  initOnboarding,
  marketDataStateLabel,
  onboardingCompletionSummaryText,
  onboardingStateLabel,
  verifiedCapabilityLabels,
} from "../src/pages/onboarding.js";
import { ONBOARDING_TIMEOUT_MS } from "../src/services/api.js";

const html = await readFile(new URL("../index.html", import.meta.url), "utf8");
const main = await readFile(new URL("../src/main.js", import.meta.url), "utf8");
const css = await readFile(new URL("../src/styles/main.css", import.meta.url), "utf8");
const onboarding = await readFile(new URL("../src/pages/onboarding.js", import.meta.url), "utf8");
const api = await readFile(new URL("../src/services/api.js", import.meta.url), "utf8");

const EXPECTED_PROVIDER_IDS = [
  "deriv",
  "kraken",
  "metatrader-4",
  "metatrader-5",
  "yahoo-finance",
];

const EXPECTED_PROVIDER_NAMES = {
  deriv: "Deriv",
  kraken: "Kraken",
  "metatrader-4": "MetaTrader 4",
  "metatrader-5": "MetaTrader 5",
  "yahoo-finance": "Yahoo Finance",
};

test("onboarding offers the five supported market platforms in order", () => {
  assert.deepEqual(ONBOARDING_PROVIDER_IDS, EXPECTED_PROVIDER_IDS);
  for (const providerId of EXPECTED_PROVIDER_IDS) {
    const platform = PLATFORMS.find((item) => item.id === providerId);
    assert.ok(platform, `${providerId} is missing from PLATFORMS`);
    assert.equal(platform.name, EXPECTED_PROVIDER_NAMES[providerId]);
    assert.ok(platform.logo.startsWith("./assets/platforms/"));
  }
});

test("onboarding state labels distinguish every connection state", () => {
  assert.deepEqual(ONBOARDING_STATE_LABELS, {
    connected: "Connected",
    not_connected: "Not connected",
    requires_configuration: "Requires configuration",
    not_supported_yet: "Not supported yet",
  });
  for (const [state, label] of Object.entries(ONBOARDING_STATE_LABELS)) {
    assert.equal(onboardingStateLabel(state), label);
    assert.equal(onboardingStateLabel({ onboarding_state: state }), label);
  }
  assert.equal(onboardingStateLabel("unexpected"), "Not connected");
  assert.equal(onboardingStateLabel(null), "Not connected");
});

test("market data state labels distinguish available from unavailable", () => {
  assert.deepEqual(MARKET_DATA_STATE_LABELS, {
    available: "Market data available",
    unavailable: "Market data unavailable",
  });
  assert.equal(marketDataStateLabel("available"), "Market data available");
  assert.equal(marketDataStateLabel({ market_data_state: "available" }), "Market data available");
  assert.equal(marketDataStateLabel("unavailable"), "Market data unavailable");
  assert.equal(marketDataStateLabel(undefined), "Market data unavailable");
});

test("verified capability labels stay honest for each platform type", () => {
  const yahoo = verifiedCapabilityLabels({
    provider_id: "yahoo-finance",
    historical_only: true,
    account_connection_supported: false,
    capabilities: { historical_candles: true, live_ticks: false, order_placement: false },
  });
  assert.ok(yahoo.includes("Historical market data only (delayed snapshots)"));
  assert.ok(yahoo.includes("No live ticks"));
  assert.ok(!yahoo.some((label) => label.includes("account recognition available")));
  assert.ok(yahoo.some((label) => label.includes("Order placement disabled")));

  const deriv = verifiedCapabilityLabels({
    provider_id: "deriv",
    historical_only: false,
    account_connection_supported: true,
    capabilities: {
      historical_candles: true,
      live_ticks: true,
      demo_account_documented: true,
      order_placement: false,
    },
  });
  assert.ok(deriv.includes("Historical candles (OHLC)"));
  assert.ok(deriv.includes("Live ticks for supported symbols"));
  assert.ok(deriv.some((label) => label.includes("Existing account recognition available in Connections")));
  assert.ok(deriv.includes("Demo environment documented"));
  assert.ok(deriv.some((label) => label.includes("Order placement disabled")));

  const mt4 = verifiedCapabilityLabels({
    provider_id: "metatrader-4",
    historical_only: false,
    account_connection_supported: false,
    capabilities: { historical_candles: true, live_ticks: false, order_placement: false },
  });
  assert.ok(mt4.includes("Historical candles (OHLC)"));
  assert.ok(mt4.includes("No live ticks"));
  assert.ok(!mt4.some((label) => label.includes("account recognition available")));
});

test("welcome overlay markup and Manage Connections entry points exist", () => {
  for (const id of [
    "onboarding-gate",
    "onboarding-title",
    "onboarding-feedback",
    "onboarding-platforms",
    "onboarding-detail",
    "onboarding-success",
    "onboarding-actions",
    "onboarding-reopen-button",
  ]) {
    assert.ok(html.includes(`id="${id}"`), `${id} is missing from index.html`);
  }
  assert.match(html, /Connect Your Market Platform/);
  assert.match(html, /Before you open the Trading Workspace/);
  assert.match(html, /No broker password is ever requested/);
  assert.match(html, /paper\s+trading stays simulated/);
  assert.match(html, /data-view-target="connections">Manage Connections/);
  assert.match(html, /id="onboarding-reopen-button"[^>]*>Manage Connections/);

  const overlay = html.slice(html.indexOf('id="onboarding-gate"'), html.indexOf('id="preview-banner"'));
  assert.ok(overlay.length > 0, "onboarding overlay section should be present before the preview banner");
  assert.ok(!/<input\b/i.test(overlay), "onboarding must never render a credential input");
});

test("onboarding API helpers use the backend onboarding endpoints", () => {
  assert.equal(ONBOARDING_TIMEOUT_MS, 30000);
  assert.ok(api.includes('requestJson("/api/onboarding"'));
  assert.ok(api.includes('requestJson("/api/onboarding/select"'));
  assert.ok(api.includes('requestJson("/api/onboarding/connect"'));
  assert.ok(api.includes('requestJson("/api/onboarding/skip"'));
  assert.ok(api.includes('requestJson("/api/onboarding/disconnect"'));
  assert.ok(api.includes("body: { provider_id: providerId }"));
  assert.ok(api.includes("timeoutMs: options.timeoutMs ?? ONBOARDING_TIMEOUT_MS"));
});

test("onboarding is wired after registration, sign-in, and session restore", () => {
  assert.equal(typeof initOnboarding, "function");
  assert.ok(main.includes('from "./pages/onboarding.js"'));
  assert.match(main, /bindAuthUi\(\);\s+initOnboarding\(\);/);
  assert.equal((main.match(/await maybeShowOnboardingAfterSignIn\(\);/g) || []).length, 2);
  assert.match(main, /registerAccount\(\{ email, password \}\)/);
  assert.match(main, /loginAccount\(\{ email, password \}\)/);
  assert.match(main, /const session = await getCurrentUser\(\);[\s\S]*?await maybeShowOnboardingAfterSignIn\(\);/);
  assert.match(main, /function showAuthGate[\s\S]*?resetOnboarding\(\);/);

  // Preview mode must skip onboarding entirely, and loading failures fail open.
  assert.match(onboarding, /window\.CHATTRADER_PREVIEW/);
  assert.match(onboarding, /catch \{\s+return null;/);
});

test("onboarding never collects broker credentials", () => {
  assert.ok(!/<input\b/i.test(onboarding), "onboarding.js must not create inputs");
  assert.ok(!/api_token|api_secret|apiToken|apiSecret/.test(onboarding));
  assert.ok(!/type\s*:\s*["']password["']/.test(onboarding));
  assert.ok(onboarding.includes("Never enter your MetaTrader 5 password into Chattrader"));
  assert.ok(onboarding.includes("No Deriv login, token or password is needed"));
  assert.ok(onboarding.includes("No Kraken login, API key or password is needed"));
  assert.ok(onboarding.includes("no account is ever connected"));
});

test("success, failure, skip, and reconnect flows are present in the UI logic", () => {
  for (const token of [
    "result?.connected",
    "successPlatform = result.platform",
    "Connected to ${displayName(successPlatform)}",
    "Continue to Trading Workspace",
    "Reconnect / re-test connection",
    "Verify local terminal",
    "Connect & verify",
    "Skip for now",
    "skipOnboarding()",
    "That platform could not be verified yet",
    "Could not verify that platform",
    "stillConnectedId",
    "hosted website runs on a server and cannot reach a terminal on your computer",
    "cannot read a bridge on your computer",
  ]) {
    assert.ok(onboarding.includes(token), `${token} is missing from onboarding.js`);
  }
  assert.match(onboarding, /platform\.onboarding_state === "connected"/);
  assert.match(onboarding, /platform\.onboarding_state === "not_supported_yet"/);
});

test("onboarding completion summaries describe every setup state honestly", () => {
  assert.match(onboardingCompletionSummaryText(null), /not checked yet/);
  assert.match(
    onboardingCompletionSummaryText({ status: "pending", selected_provider_id: null }),
    /not finished yet/
  );
  assert.match(
    onboardingCompletionSummaryText({ status: "pending", selected_provider_id: "kraken" }),
    /Kraken selected but not yet verified/
  );
  assert.match(
    onboardingCompletionSummaryText({ status: "skipped", selected_provider_id: "deriv" }),
    /skipped for now/
  );
  assert.match(
    onboardingCompletionSummaryText({
      status: "completed",
      connected_provider_id: "deriv",
      selected_provider_id: "deriv",
    }),
    /setup complete: Deriv connected and verified/
  );
  assert.match(
    onboardingCompletionSummaryText({
      status: "completed",
      connected_provider_id: "deriv",
      selected_provider_id: "deriv",
    }),
    /simulated \(paper\)/
  );

  // A summary sits next to each Manage Connections entry point, and the
  // success screen offers a real disconnect control.
  assert.ok((html.match(/class="onboarding-completion-summary/g) || []).length >= 2);
  assert.ok(html.includes('id="onboarding-status-summary"'));
  assert.ok(onboarding.includes("onboarding-disconnect-button"));
  assert.ok(onboarding.includes("disconnectOnboardingNow"));
  assert.ok(onboarding.includes("disconnectOnboarding()"));
  assert.ok(onboarding.includes("updateOnboardingCompletionSummaries"));
  assert.ok(css.includes(".onboarding-disconnect-button"));
  assert.ok(css.includes(".onboarding-completion-summary"));
});

test("onboarding styles cover the overlay, cards, detail, success, and actions", () => {
  for (const selector of [
    ".onboarding-gate",
    ".onboarding-card",
    ".onboarding-platforms",
    ".onboarding-platform-card",
    ".onboarding-platform-card.is-selected",
    ".onboarding-platform-head",
    ".onboarding-badges",
    ".onboarding-detail",
    ".onboarding-steps",
    ".onboarding-success",
    ".onboarding-capabilities",
    ".onboarding-actions",
    ".onboarding-connect-button",
    ".onboarding-manage-row",
    ".onboarding-platforms-empty",
  ]) {
    assert.ok(css.includes(selector), `${selector} is missing from main.css`);
  }
  assert.ok(css.includes("position: fixed;"));
  assert.ok(css.includes("@media (max-width: 700px)"));
});
