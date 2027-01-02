import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { PLATFORMS, STATUS_OPTIONS } from "../src/pages/connections.js";

const index = await readFile(new URL("../index.html", import.meta.url), "utf8");
const main = await readFile(new URL("../src/main.js", import.meta.url), "utf8");
const css = await readFile(new URL("../src/styles/main.css", import.meta.url), "utf8");
const connections = await readFile(new URL("../src/pages/connections.js", import.meta.url), "utf8");
const api = await readFile(new URL("../src/services/api.js", import.meta.url), "utf8");

const EXPECTED_NAMES = [
  "MetaTrader 5",
  "MetaTrader 4",
  "cTrader",
  "Deriv",
  "Kraken",
  "Yahoo Finance",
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
  assert.deepEqual(supported.map((platform) => platform.id), [
    "metatrader-5",
    "metatrader-4",
    "deriv",
    "kraken",
    "yahoo-finance",
  ]);
  assert.ok(supported.every((platform) => platform.readiness === 5));
  assert.ok(supported.every((platform) => platform.integration));
  assert.deepEqual(supported.map((platform) => platform.integrationSummary), [
    "MetaTrader 5 local terminal market data",
    "MetaTrader 4 local terminal bridge market data",
    "Deriv public market data + DEMO execution",
    "Kraken public market data",
    "delayed Yahoo Finance historical charts",
  ]);
  assert.ok(!/Connection successful|Connected successfully|Connect now|You are connected/i.test(JSON.stringify(PLATFORMS)));
  assert.ok(index.includes("5 read-only Chattrader market-data integrations implemented: Deriv public market data, Kraken public market data, MetaTrader 5 local terminal market data, MetaTrader 4 local terminal bridge market data and delayed Yahoo Finance historical charts (all read-only; MetaTrader requires a running local terminal)."));
  assert.ok(connections.includes("read-only Chattrader market-data integrations implemented"));
  assert.ok(connections.includes("MetaTrader requires a running local terminal"));
  assert.ok(connections.includes("integrationSummary: \"delayed Yahoo Finance historical charts\""));
  assert.ok(connections.includes("(all read-only"));
  assert.ok(!connections.includes("2 live Chattrader integrations implemented"));
  assert.ok(!connections.includes("Deriv public market data and Kraken public market data (read-only)"));
});

test("documented API and demo capabilities are reflected in statuses", () => {
  const byName = new Map(PLATFORMS.map((platform) => [platform.name, platform]));
  assert.equal(byName.get("MetaTrader 5").status, "Supported");
  assert.equal(byName.get("cTrader").status, "Planned");
  assert.equal(byName.get("Deriv").status, "Supported");
  assert.equal(byName.get("Kraken").status, "Supported");
  assert.equal(byName.get("Yahoo Finance").status, "Supported");
  assert.equal(byName.get("Kraken").demo, false);
  assert.equal(byName.get("Yahoo Finance").demo, false);
  assert.match(byName.get("Kraken").docs, /docs\.kraken\.com/);
  assert.match(byName.get("Yahoo Finance").docs, /finance\.yahoo\.com/);
  assert.equal(byName.get("OANDA").status, "Planned");
  assert.equal(byName.get("Interactive Brokers").status, "Research required");
  assert.equal(byName.get("MetaTrader 4").status, "Supported");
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

test("MetaTrader adapters are implemented local-terminal, read-only integrations", () => {
  const mt5 = PLATFORMS.find((platform) => platform.id === "metatrader-5");
  const mt4 = PLATFORMS.find((platform) => platform.id === "metatrader-4");
  for (const [platform, summary] of [
    [mt5, "MetaTrader 5 local terminal market data"],
    [mt4, "MetaTrader 4 local terminal bridge market data"],
  ]) {
    assert.equal(platform.status, "Supported");
    assert.equal(platform.readiness, 5);
    assert.equal(platform.integration, platform.id);
    assert.equal(platform.integrationSummary, summary);
    assert.match(platform.readOnly, /^Yes/);
    assert.equal(platform.capabilities.historical_candles, true);
    assert.equal(platform.capabilities.live_ticks, false);
    assert.equal(platform.capabilities.order_placement, false);
    assert.ok(platform.limitations.some((item) => /local/i.test(item) && /terminal/i.test(item)));
    assert.ok(platform.limitations.some((item) => /no.*order/i.test(item)));
    assert.ok(!/You are connected|Connect now/i.test(JSON.stringify(platform)));
  }
  // MT5 can genuinely recognize its locally logged-in account (masked,
  // read-only); the MT4 file bridge publishes market data only and cannot.
  assert.equal(mt5.capabilities.account_info, true);
  assert.equal(mt4.capabilities.account_info, false);
  assert.equal(mt5.connectionType, undefined);
  for (const token of [
    '"metatrader-5": "local_terminal_api"',
    '"metatrader-4": "local_terminal_bridge"',
    "Local terminal snapshots only (no live tick stream)",
    "Test connection makes one real, read-only request to the local terminal or bridge",
    "No login, token, password, account or order is used",
  ]) {
    assert.ok(connections.includes(token), `${token} is missing from the MetaTrader status UI`);
  }
});

test("Yahoo Finance is an honest delayed historical-only integration", () => {
  const yahoo = PLATFORMS.find((platform) => platform.id === "yahoo-finance");
  assert.equal(yahoo.name, "Yahoo Finance");
  assert.equal(yahoo.category, "Historical data");
  assert.equal(yahoo.logo, "./assets/platforms/yahoo.svg");
  assert.equal(yahoo.website, "https://finance.yahoo.com/");
  assert.equal(yahoo.status, "Supported");
  assert.equal(yahoo.integration, "yahoo-finance");
  assert.equal(yahoo.integrationSummary, "delayed Yahoo Finance historical charts");
  assert.equal(yahoo.demo, false);
  assert.match(yahoo.readOnly, /^Yes/);
  assert.equal(yahoo.capabilities.historical_candles, true);
  assert.equal(yahoo.capabilities.live_ticks, false);
  assert.equal(yahoo.capabilities.account_info, false);
  assert.equal(yahoo.capabilities.order_placement, false);
  for (const market of ["Stocks", "Indices", "Crypto", "Commodities", "Forex"]) {
    assert.ok(yahoo.markets.includes(market), `${market} is missing from Yahoo Finance markets`);
  }
  assert.ok(yahoo.description.includes("delayed historical"));
  assert.ok(yahoo.api.includes("delayed historical"));
  assert.ok(yahoo.limitations.some((item) => /delayed/i.test(item)));
  assert.ok(yahoo.limitations.some((item) => /no live ticks/i.test(item)));
  assert.ok(yahoo.limitations.some((item) => /no credentials/i.test(item)));
  assert.ok(yahoo.limitations.some((item) => /no orders/i.test(item)));
  assert.ok(yahoo.integrationNote.includes("no live ticks, credentials or orders"));

  for (const token of [
    '"yahoo-finance": "public_https"',
    "No live ticks",
    "Historical snapshots only (delayed; no live ticks)",
    "Not implemented (historical-only)",
    "delayed historical-only: no live ticks start from the chart",
    "Yahoo Finance supplies delayed historical snapshots only and never opens a tick stream.",
  ]) {
    assert.ok(connections.includes(token), `${token} is missing from the Yahoo Finance status UI`);
  }
  assert.ok(!/Connect broker|You are connected|live tick stream is enabled/i.test(JSON.stringify(yahoo)));
});

test("Deriv integration copy is honest about public data and DEMO-only execution", () => {
  const deriv = PLATFORMS.find((platform) => platform.id === "deriv");
  const text = JSON.stringify(deriv) + connections;
  assert.match(deriv.readOnly, /^Yes/);
  assert.ok(deriv.description.includes("read-only historical candles"));
  assert.ok(!/Connect broker|Real money|live trading|place an order/i.test(JSON.stringify(deriv)));
  assert.ok(text.includes("No brokerage account, token, password, order, deposit or withdrawal is used."));
  assert.ok(text.includes("Validated public live ticks"));
  assert.ok(deriv.integrationNote.includes("DEMO-only automated trading"));
  assert.ok(deriv.readOnly.includes("paid-account execution is disabled"));
});

test("broker platforms remain planned/not implemented with no connection claim", () => {
  const brokerNames = [
    "cTrader",
    "OANDA",
    "Interactive Brokers",
    "TradingView",
  ];
  for (const name of brokerNames) {
    const platform = PLATFORMS.find((item) => item.name === name);
    assert.ok(platform, `${name} is missing from the directory`);
    assert.notEqual(platform.status, "Supported", `${name} must not be marked supported`);
    assert.ok(platform.readiness < 5, `${name} must not claim implementation`);
    assert.equal(platform.integration, undefined, `${name} must not claim an integration`);
    assert.ok(!/Connection successful|Connected successfully|You are connected/i.test(JSON.stringify(platform)));
  }
  for (const token of [
    "NOT IMPLEMENTED",
    "No data connection implemented",
    "button.disabled = !status.implemented || busy;",
    "if (!statusForPlatform(platform).implemented) return;",
    "No credential-free connection is implemented for this provider.",
  ]) {
    assert.ok(connections.includes(token), `${token} is missing from the planned-provider safety UI`);
  }
});

test("generic provider status UI covers every honest connection state", () => {
  for (const token of [
    "getProviderDirectory",
    "getProviderStatus",
    "testProvider",
    "connection-status-requires-credentials",
    "connection-status-planned",
    "connection-status-unavailable",
    "connection-status-stale",
    "stale: \"Stale\"",
    "checking: \"Checking\"",
    "statusAfterTransportFailure",
    "timeoutMs: 15000",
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
    "NOT IMPLEMENTED",
    "No data connection implemented",
    "renderConnectionStatus(platform)",
    "refreshProviderStatus(platform)",
  ]) {
    assert.ok(connections.includes(token), `${token} is missing from the generic status UI`);
  }
  assert.ok(css.includes(".connection-status-requires-credentials"));
  assert.ok(css.includes(".connection-status-planned"));
  assert.ok(css.includes(".connection-status-stale"));
  assert.ok(!connections.includes('status: "connected"'));
  // A failed browser-to-backend status fetch is a transport failure, not proof
  // the provider itself is unavailable.
  assert.ok(!connections.includes('status: "unavailable"'));
  assert.ok(!connections.includes("timeoutMs: 5000"));
});

test("planned providers expose a disabled test action without fake success", () => {
  const planned = PLATFORMS.filter((platform) => platform.status !== "Supported");
  assert.equal(planned.length, 4);
  for (const platform of planned) {
    const text = JSON.stringify(platform);
    assert.ok(!/Connection successful|Connected successfully|You are connected/i.test(text));
    assert.equal(platform.integration, undefined, `${platform.name} must not expose an integration`);
    assert.ok(platform.readiness < 5, `${platform.name} must not claim implementation`);
  }
  assert.ok(connections.includes('button.disabled = !status.implemented || busy;'));
  assert.ok(connections.includes("No credential-free connection is implemented for this provider."));
});

test("existing-account recognition is offered only where genuinely supported", () => {
  const byId = new Map(PLATFORMS.map((platform) => [platform.id, platform]));
  assert.equal(byId.get("metatrader-5").capabilities.account_info, true);
  assert.equal(byId.get("kraken").capabilities.account_info, true);
  assert.equal(byId.get("metatrader-4").capabilities.account_info, false);
  assert.equal(byId.get("yahoo-finance").capabilities.account_info, false);
  // MT5 platform, Kraken platform and the Deriv status builder all advertise it.
  assert.ok((connections.match(/account_info: true/g) || []).length >= 3);

  for (const token of [
    "renderAccountConnectionSection",
    "refreshAccountConnections",
    "paintAccountSummary",
    "refreshProviderAccountHint",
    "getAccountConnections",
    "connectProviderAccount",
    "disconnectProviderAccount",
    "activateProviderAccount",
    "Existing account",
    "Connect existing account",
    "Recognize logged-in terminal account",
    "Make active",
    "Disconnect",
    "Connected (verified)",
    "No existing account connected yet.",
  ]) {
    assert.ok(connections.includes(token), `${token} is missing from the account-connection UI`);
  }

  // Honest no-connect explanations for providers that cannot verify an account.
  assert.ok(connections.includes("No connect action is offered for this provider"));
  assert.ok(connections.includes("Yahoo Finance is a historical market-data source only"));
  assert.ok(connections.includes("does not publish account identity"));
  assert.ok(!/localStorage|sessionStorage/.test(connections + api), "account secrets must never touch browser storage");
});

test("account secrets use password fields and are cleared immediately after submit", () => {
  assert.ok(connections.includes('input.type = "password"'));
  assert.ok(connections.includes('input.autocomplete = "off"'));
  assert.ok(connections.includes("account-secret-input"));
  assert.ok(connections.includes("tokenInput.value = \"\""));
  assert.ok(connections.includes("keyInput.value = \"\""));
  assert.ok(connections.includes("secretInput.value = \"\""));
  assert.ok(connections.includes("never type your MT5 password into Chattrader"));
  assert.ok(connections.includes("read-only scope only"));
  assert.ok(connections.includes("Query funds (read) permission only"));
  for (const selector of [
    ".account-connection-section",
    ".account-connection-row",
    ".account-secret-input",
    ".account-connections-panel",
    ".provider-account-hint",
  ]) {
    assert.ok(css.includes(selector), `${selector} is missing from main.css`);
  }
});

test("account-connections summary panel and Markets provider hint are present", () => {
  for (const id of [
    "account-connections-heading",
    "account-connections-summary",
    "account-connections-feedback",
    "provider-account-hint",
    "provider-account-connect-button",
  ]) {
    assert.ok(index.includes(`id="${id}"`), `${id} is missing from index.html`);
  }
  assert.ok(index.includes("Your connected accounts"));
  assert.ok(index.includes("trading stays simulated/paper"));
  assert.ok(index.includes('data-view-target="connections"'));
});

test("account-connection API client targets the authenticated endpoints", () => {
  for (const token of [
    '"/api/account-connections"',
    "/connect`",
    "/disconnect`",
    "/activate`",
    "connectProviderAccount",
    "disconnectProviderAccount",
    "activateProviderAccount",
    "getAccountConnections",
    "ACCOUNT_CONNECTION_TIMEOUT_MS",
  ]) {
    assert.ok(api.includes(token), `${token} is missing from api.js`);
  }
});

test("Payments panel covers EcoCash and cards, unavailable and credential-free", () => {
  for (const id of [
    "payments-heading",
    "ecocash-status-badge",
    "ecocash-deposits-state",
    "ecocash-withdrawals-state",
    "ecocash-connection-state",
    "ecocash-method-state",
    "visa-method-state",
    "mastercard-method-state",
    "onemoney-method-state",
    "telecash-method-state",
    "paynow-method-state",
    "payments-capability-status",
    "payment-checkout",
    "payment-amount",
    "payment-currency",
    "payment-checkout-start",
    "payment-checkout-feedback",
    "payment-transactions",
  ]) {
    assert.ok(index.includes(`id="${id}"`), `${id} is missing from index.html`);
  }
  for (const token of [
    "Deposits — Paynow, EcoCash and cards",
    "Visa",
    "Mastercard",
    "OneMoney",
    "Telecash",
    "Paynow hosted checkout",
    "Coming soon",
    "Deposits and withdrawals are unavailable",
    "Virtual only — cannot be withdrawn",
    "Paper-trading balances and profits are simulated values",
    "will never ask for your EcoCash PIN, password or one-time code (OTP)",
    "never asks for your card number, expiry date or CVV",
    "hosted checkout",
    "Continue to secure checkout",
    "What a live payment integration would still need",
    "Authorised EcoCash agreement",
    "Authorised card gateway merchant account",
    "Merchant onboarding and settlement account",
    "Reconciliation, refunds and audit trail",
    "Regulatory and payment-licensing review",
    "Safe customer confirmation flow",
    "Not available yet",
    "This checklist is information only",
    "EcoCash provider connection",
    "Card gateway connection",
    "Not connected",
    "Payment transaction status",
    "Awaiting confirmation",
    "Failed / declined",
    "Your payment transaction history",
    "No payment transactions yet",
  ]) {
    assert.ok(index.includes(token), `${token} is missing from the payments panel`);
  }
  // Checkout collects only a method, amount and currency: scoped to its own
  // markup the panel offers no form and no sensitive payment input at all.
  const panelStart = index.indexOf('class="panel payments-panel"');
  const panelEnd = index.indexOf('<article class="panel platform-controls"', panelStart);
  assert.ok(panelStart > 0 && panelEnd > panelStart, "payments panel markup not found");
  const panel = index.slice(panelStart, panelEnd);
  assert.ok(!/<form/i.test(panel), "payments panel must not use a form");
  assert.ok(
    !/type="password"|autocomplete="cc-|name="[^"]*(card_number|cvv|pin|otp|password)|id="[^"]*(card-number|cvv|pin|otp|password)/i.test(panel),
    "payments panel must never collect card details, CVVs, PINs or passwords"
  );
  assert.ok(panel.includes('id="payment-checkout-start"'), "checkout start control missing");
  assert.ok(!/localStorage|sessionStorage/.test(panel + connections + api), "payment flow must not touch browser storage");
  for (const selector of [".payments-panel", ".payments-capabilities", ".payment-capability", ".payments-coming-soon-badge", ".ecocash-requirements-heading", ".ecocash-requirements-list", ".ecocash-status-legend", ".ecocash-transactions", ".ecocash-transaction-row", ".payment-status-successful", ".payment-checkout", ".payment-method-option", ".payment-checkout-field", ".payment-transaction-actions"]) {
    assert.ok(css.includes(selector), `${selector} is missing from main.css`);
  }
  assert.ok(api.includes('"/api/payments/capabilities"'), "payment capability client missing from api.js");
  assert.ok(api.includes("getPaymentCapabilities"), "getPaymentCapabilities missing from api.js");
  assert.ok(api.includes('"/api/payments/transactions"'), "payment transaction client missing from api.js");
  assert.ok(api.includes("getPaymentTransactions"), "getPaymentTransactions missing from api.js");
  assert.ok(api.includes("createPaymentTransaction"), "createPaymentTransaction missing from api.js");
  assert.ok(api.includes("cancelPaymentTransaction"), "cancelPaymentTransaction missing from api.js");
  assert.ok(api.includes("mockConfirmPaymentTransaction"), "mockConfirmPaymentTransaction missing from api.js");
  assert.ok(api.includes("requestPaymentRefund"), "requestPaymentRefund missing from api.js");
  assert.ok(api.includes("/refund-request"), "refund request client missing from api.js");
  assert.ok(connections.includes("getPaymentCapabilities"), "capability refresh missing from connections.js");
  assert.ok(connections.includes("getPaymentTransactions"), "transaction history fetch missing from connections.js");
  assert.ok(connections.includes("createPaymentTransaction"), "checkout creation missing from connections.js");
  assert.ok(connections.includes("renderPaymentTransactions"), "transaction history rendering missing from connections.js");
  assert.ok(connections.includes("payment-transactions"), "transaction history container wiring missing");
  assert.ok(connections.includes("-connection-state"), "provider connection state wiring missing");
  assert.ok(connections.includes("${prefix}-status-badge"), "per-method badge wiring missing");
  assert.ok(connections.includes("paymentMethodOfProvider"), "per-method provider mapping missing");
  assert.ok(connections.includes("card_gateway"), "card provider handling missing from connections.js");
  assert.ok(connections.includes("payment-checkout-start"), "checkout wiring missing from connections.js");
  assert.ok(connections.includes("startPaymentCheckout"), "checkout handler missing from connections.js");
  assert.ok(connections.includes("sandbox_enabled"), "sandbox gating missing from connections.js");
  assert.ok(connections.includes("sandbox"), "sandbox capability state handling missing");
  assert.ok(connections.includes("refreshPaymentCapabilities"), "refreshPaymentCapabilities missing from connections.js");
  assert.ok(connections.includes("deposits_enabled === false"), "disabled-deposits gate missing");
  assert.ok(connections.includes("coming_soon"), "coming-soon gate missing");
});
