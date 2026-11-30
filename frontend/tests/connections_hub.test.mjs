import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { PLATFORMS, STATUS_OPTIONS } from "../src/pages/connections.js";

const index = await readFile(new URL("../index.html", import.meta.url), "utf8");
const main = await readFile(new URL("../src/main.js", import.meta.url), "utf8");
const css = await readFile(new URL("../src/styles/main.css", import.meta.url), "utf8");
const connections = await readFile(new URL("../src/pages/connections.js", import.meta.url), "utf8");

const EXPECTED_NAMES = [
  "MetaTrader 5",
  "MetaTrader 4",
  "cTrader",
  "Deriv",
  "Kraken",
  "OANDA",
  "Interactive Brokers",
  "TradingView",
];

const ALLOWED_STATUSES = new Set(STATUS_OPTIONS.slice(1));

test("directory contains only verified external financial platforms", () => {
  assert.deepEqual(
    PLATFORMS.map((platform) => platform.name).sort(),
    EXPECTED_NAMES.sort()
  );
  assert.ok(!PLATFORMS.some((platform) => /github|telegram|discord|slack/i.test(platform.name + platform.description)));
});

test("every platform card has complete, honest directory data", () => {
  for (const platform of PLATFORMS) {
    assert.ok(ALLOWED_STATUSES.has(platform.status), `${platform.name} has an unknown status`);
    assert.ok(platform.description.length > 40, `${platform.name} has no useful description`);
    assert.ok(platform.markets.length > 0, `${platform.name} has no market categories`);
    assert.ok(platform.logo.startsWith("./assets/platforms/"), `${platform.name} has no official local mark`);
    assert.match(platform.website, /^https:\/\//, `${platform.name} website is not secure`);
    assert.match(platform.docs, /^https:\/\//, `${platform.name} docs are not secure`);
    assert.ok(platform.api.length > 40, `${platform.name} has no API explanation`);
    assert.ok(platform.readOnly.length > 30, `${platform.name} has no read-only assessment`);
    assert.ok(platform.compatibility.length > 30, `${platform.name} has no compatibility assessment`);
    assert.ok(platform.overview.length > 120, `${platform.name} has no detailed overview`);
    assert.ok(platform.methods.length > 0, `${platform.name} has no integration methods`);
    assert.ok(platform.limitations.length > 0, `${platform.name} has no limitations`);
    assert.ok(platform.retrieve.length > 0, `${platform.name} has no potential retrieval scope`);
    assert.ok(platform.development.length > 0, `${platform.name} has no development scope`);
  }
});

test("only implemented read-only providers are marked supported", () => {
  const supported = PLATFORMS.filter((platform) => platform.status === "Supported");
  assert.deepEqual(supported.map((platform) => platform.id), ["deriv", "kraken"]);
  assert.ok(supported.every((platform) => platform.readiness === 5));
  assert.ok(!/Connection successful|Connected successfully|Connect now|You are connected/i.test(JSON.stringify(PLATFORMS)));
  assert.ok(index.includes("2 live Chattrader integrations implemented: Deriv public market data and Kraken public market data (read-only)."));
  assert.ok(connections.includes("live Chattrader integrations implemented"));
  assert.ok(connections.includes("Deriv public market data and Kraken public market data (read-only)"));
});

test("documented API and demo capabilities are reflected in statuses", () => {
  const byName = new Map(PLATFORMS.map((platform) => [platform.name, platform]));
  assert.equal(byName.get("MetaTrader 5").status, "Demo available");
  assert.equal(byName.get("cTrader").status, "Planned");
  assert.equal(byName.get("Deriv").status, "Supported");
  assert.equal(byName.get("Kraken").status, "Supported");
  assert.equal(byName.get("Kraken").demo, false);
  assert.match(byName.get("Kraken").docs, /docs\.kraken\.com/);
  assert.equal(byName.get("OANDA").status, "Planned");
  assert.equal(byName.get("Interactive Brokers").status, "Research required");
  assert.equal(byName.get("MetaTrader 4").status, "Research required");
  assert.equal(byName.get("TradingView").status, "Not supported");

  for (const name of ["MetaTrader 5", "MetaTrader 4", "cTrader", "Deriv", "OANDA", "Interactive Brokers"]) {
    assert.equal(byName.get(name).demo, true, `${name} demo capability should be documented`);
  }
  assert.equal(byName.get("TradingView").demo, false);

  assert.match(byName.get("cTrader").readOnly, /^Yes/);
  assert.match(byName.get("cTrader").docs, /help\.ctrader\.com\/open-api/);
  assert.match(byName.get("Deriv").docs, /developers\.deriv\.com/);
  assert.match(byName.get("OANDA").docs, /developer\.oanda\.com\/rest-live-v20/);
  assert.match(byName.get("Interactive Brokers").docs, /interactivebrokers\.com\/docs\/tws-api/);
  assert.ok(byName.get("TradingView").api.includes("No public general data"));
});

test("directory markup exposes search, filters, sorting, details and safety copy", () => {
  for (const id of [
    "platform-search",
    "platform-status-filter",
    "platform-demo-filter",
    "platform-sort",
    "platform-grid",
    "platform-empty",
    "platform-empty-reset",
    "platform-result-count",
    "platform-supported-count",
    "platform-dialog",
    "platform-dialog-close",
    "platform-details",
  ]) {
    assert.ok(index.includes(`id="${id}"`), `${id} is missing from index.html`);
  }
  for (const market of ["Forex", "Stocks", "Indices", "Commodities", "Crypto"]) {
    assert.ok(index.includes(`data-market-filter="${market}"`), `${market} filter is missing`);
  }
  assert.ok(connections.includes("Integration not yet available."));
  assert.ok(!index.includes("Connect broker"));
  assert.ok(!index.includes("Real money"));
});

test("connections module is bootstrapped without altering the dashboard entry point", () => {
  assert.ok(main.includes('import { initDashboard } from "./pages/dashboard.js";'));
  assert.ok(main.includes('import { initConnections } from "./pages/connections.js";'));
  assert.ok(main.includes("initDashboard();"));
  assert.ok(main.includes("initConnections();"));
});

test("directory styles cover cards, badges, dialog and responsive layouts", () => {
  for (const selector of [
    ".platform-grid",
    ".platform-card",
    ".platform-badge-supported",
    ".platform-badge-demo",
    ".platform-badge-planned",
    ".platform-badge-research",
    ".platform-badge-unsupported",
    ".platform-dialog",
    ".detail-grid",
    ".filter-chip.is-active",
  ]) {
    assert.ok(css.includes(selector), `${selector} is missing from main.css`);
  }
  assert.ok(css.includes("@media (max-width: 1180px)"));
  assert.ok(css.includes("@media (max-width: 700px)"));
});

test("Deriv details expose verified status, markets, timeframes and a real test action", () => {
  const deriv = PLATFORMS.find((platform) => platform.id === "deriv");
  assert.equal(deriv.integration, "deriv");
  assert.ok(deriv.timeframes.includes("1wk"));
  assert.ok(deriv.timeframes.includes("1mo"));
  for (const token of [
    "getDerivIntegrationStatus",
    "testDerivIntegration",
    "renderConnectionStatus",
    "deriv-connection-badge",
    "deriv-last-success",
    "deriv-markets",
    "deriv-timeframes",
    "deriv-last-error",
    "deriv-live-stream",
    "deriv-live-last-tick",
    "deriv-live-last-error",
    "Live tick stream",
    "deriv-test-button",
    "connection-status-not-tested",
  ]) {
    assert.ok(connections.includes(token), `${token} is missing from the Deriv status UI`);
  }
  assert.ok(connections.includes("Connection status is shown only after a real public market-data request succeeds."));
  assert.ok(connections.includes("Test connection makes one real, read-only public historical-candle request."));
});

test("Kraken details expose honest public REST and live trade status", () => {
  const kraken = PLATFORMS.find((platform) => platform.id === "kraken");
  assert.equal(kraken.integration, "kraken");
  assert.ok(kraken.timeframes.includes("1wk"));
  assert.ok(!kraken.timeframes.includes("1mo"));
  assert.match(kraken.docs, /docs\.kraken\.com\/api\/docs\/rest-api\/get-ohlc-data/);
  assert.match(kraken.readOnly, /^Yes/);
  assert.ok(kraken.limitations.some((item) => item.includes("720")));
  assert.ok(kraken.limitations.some((item) => item.includes("10080")));
  assert.ok(kraken.description.includes("read-only historical candles"));

  for (const token of [
    'kraken: "public_https"',
    "provider-${platform.id}",
    'statusId(prefix, "last-data")',
    'statusId(prefix, "live-stream")',
    "status.implemented",
    "Kraken public market data",
    "Public read-only request for historical OHLC candles and optional public ticks only.",
  ]) {
    assert.ok(connections.includes(token), `${token} is missing from the Kraken status UI`);
  }
  assert.ok(!connections.includes("A supported Deriv chart can also open"));
  assert.ok(!/Connect broker|Real money|You are connected/i.test(JSON.stringify(kraken)));
});

test("Deriv integration copy never promises brokerage or trading access", () => {
  const deriv = PLATFORMS.find((platform) => platform.id === "deriv");
  const text = JSON.stringify(deriv) + connections;
  assert.match(deriv.readOnly, /^Yes/);
  assert.ok(deriv.description.includes("read-only historical candles"));
  assert.ok(!/Connect broker|Real money|live trading|place an order/i.test(JSON.stringify(deriv)));
  assert.ok(text.includes("No brokerage account, token, password, order, deposit or withdrawal is used."));
  assert.ok(text.includes("Validated public live ticks"));
});

test("generic provider status UI covers every honest connection state", () => {
  for (const token of [
    "getProviderDirectory",
    "getProviderStatus",
    "testProvider",
    "connection-status-requires-credentials",
    "connection-status-planned",
    "connection-status-unavailable",
    "Requires credentials",
    "Not tested",
    "Planned",
    "Unavailable",
    "Capabilities",
    "Credentials",
    "Cost / limits",
    "Connection type",
    "Data freshness",
    "Latest successful update",
    "Test unavailable",
    "renderConnectionStatus(platform)",
    "refreshProviderStatus(platform)",
  ]) {
    assert.ok(connections.includes(token), `${token} is missing from the generic status UI`);
  }
  assert.ok(css.includes(".connection-status-requires-credentials"));
  assert.ok(css.includes(".connection-status-planned"));
  assert.ok(!connections.includes('status: "connected"'));
});

test("planned providers expose a disabled test action without fake success", () => {
  const planned = PLATFORMS.filter((platform) => platform.status !== "Supported");
  assert.equal(planned.length, 6);
  for (const platform of planned) {
    const text = JSON.stringify(platform);
    assert.ok(!/Connection successful|Connected successfully|You are connected/i.test(text));
  }
  assert.ok(connections.includes('button.disabled = !status.implemented || busy;'));
  assert.ok(connections.includes("No credential-free connection is implemented for this provider."));
});
