import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import {
  canConfirmMt5Preview,
  canReconcileMt5Intent,
  MT5_CONFIRM_PHRASE,
  MT5_DEMO_MAX_RISK_USD,
  previewSecondsRemaining,
} from "../src/pages/mt5Preview.js";

const index = await readFile(new URL("../index.html", import.meta.url), "utf8");
const connections = await readFile(new URL("../src/pages/connections.js", import.meta.url), "utf8");
const api = await readFile(new URL("../src/services/api.js", import.meta.url), "utf8");

const NOW = Date.parse("2026-12-30T14:00:00.000Z");

function validPreview(overrides = {}) {
  return {
    intent_id: "MT5P-0123456789abcdef01234567",
    client_order_id: "CT-abcdef0123456789abcdef01",
    preview_hash: "hash-1",
    confirmation_token: "token-1",
    status: "previewed",
    mode: "demo",
    symbol: "EURUSD",
    side: "buy",
    entry_type: "market",
    bid: 1.1,
    ask: 1.1002,
    entry_price: 1.1002,
    volume: 0.01,
    stop_loss: 1.095,
    take_profit: 1.1104,
    risk_amount: 9.6,
    target_risk_budget: 10,
    risk_cap_usd: 10,
    risk_cap_applied: true,
    risk_currency: "USD",
    reason: "EMA9 above EMA21",
    broker_login: 5060880221,
    broker_server: "MetaQuotes-Demo",
    account_trade_mode_code: 0,
    account: { login: 5060880221, server: "MetaQuotes-Demo", trade_mode: "demo", is_demo: true },
    algo_trading_enabled: false,
    expires_at: "2026-12-30T14:10:00.000Z",
    ...overrides,
  };
}

test("confirmation requires exact phrase on an unexpired persisted DEMO preview", () => {
  const preview = validPreview();
  assert.equal(MT5_CONFIRM_PHRASE, "CONFIRM DEMO ORDER");
  assert.equal(canConfirmMt5Preview(preview, "CONFIRM DEMO ORDER", false, NOW), true);
  assert.equal(canConfirmMt5Preview(preview, "  CONFIRM DEMO ORDER ", false, NOW), true);
  assert.equal(canConfirmMt5Preview(preview, "confirm demo order", false, NOW), false);
  assert.equal(canConfirmMt5Preview(preview, "CONFIRM LIVE ORDER", false, NOW), false);
  assert.equal(canConfirmMt5Preview(preview, "", false, NOW), false);
  assert.equal(canConfirmMt5Preview(null, "CONFIRM DEMO ORDER", false, NOW), false);
  assert.equal(previewSecondsRemaining(preview, NOW), 600);
});

test("expiry, emergency stop, non-demo account and already-confirmed intents block confirmation", () => {
  assert.equal(canConfirmMt5Preview(validPreview(), "CONFIRM DEMO ORDER", true, NOW), false);
  assert.equal(canConfirmMt5Preview(validPreview({ expires_at: "2026-12-30T13:59:59.000Z" }), "CONFIRM DEMO ORDER", false, NOW), false);
  assert.equal(canConfirmMt5Preview(validPreview({ expires_at: "invalid" }), "CONFIRM DEMO ORDER", false, NOW), false);
  assert.equal(canConfirmMt5Preview(validPreview({ status: "executed" }), "CONFIRM DEMO ORDER", false, NOW), false);
  assert.equal(canConfirmMt5Preview(validPreview({ broker_confirmed: true }), "CONFIRM DEMO ORDER", false, NOW), false);
  assert.equal(canConfirmMt5Preview(validPreview({ mode: "live" }), "CONFIRM DEMO ORDER", false, NOW), false);
  assert.equal(canConfirmMt5Preview(validPreview({ account_trade_mode_code: 1 }), "CONFIRM DEMO ORDER", false, NOW), false);
  assert.equal(canConfirmMt5Preview(validPreview({ account: { is_demo: false } }), "CONFIRM DEMO ORDER", false, NOW), false);
  assert.equal(canConfirmMt5Preview(validPreview({ confirmation_token: "", preview_hash: "" }), "CONFIRM DEMO ORDER", false, NOW), false);
});

test("algo trading OFF is a visible warning, not a hidden preview", () => {
  assert.equal(canConfirmMt5Preview(validPreview({ algo_trading_enabled: false }), "CONFIRM DEMO ORDER", false, NOW), true);
  assert.ok(index.includes('id="mt5-preview-algo-warning"'));
  assert.ok(connections.includes("Algo Trading is OFF"));
});

test("DEMO $10 risk cap is displayed and overlarge previews cannot be confirmed", () => {
  assert.equal(MT5_DEMO_MAX_RISK_USD, 10);
  assert.ok(index.includes("$10 USD per order"), "cap must be explained in the preview UI");
  assert.ok(connections.includes("DEMO maximum risk cap"), "cap must be shown in preview facts");
  assert.ok(connections.includes("risk_cap_usd"), "cap must come from the server preview");
  assert.equal(canConfirmMt5Preview(validPreview(), "CONFIRM DEMO ORDER", false, NOW), true);
  assert.equal(canConfirmMt5Preview(validPreview({ risk_amount: 10.01 }), "CONFIRM DEMO ORDER", false, NOW), false);
  assert.equal(canConfirmMt5Preview(validPreview({ risk_cap_usd: 100 }), "CONFIRM DEMO ORDER", false, NOW), false);
  assert.equal(canConfirmMt5Preview(validPreview({ risk_amount: "not-a-number" }), "CONFIRM DEMO ORDER", false, NOW), false);
});

test("only uncertain intents may be reconciled", () => {
  assert.equal(canReconcileMt5Intent({ status: "uncertain", intent_id: "MT5P-1" }), true);
  assert.equal(canReconcileMt5Intent({ status: "previewed", intent_id: "MT5P-1" }), false);
  assert.equal(canReconcileMt5Intent({ status: "executed", intent_id: "MT5P-1" }), false);
  assert.equal(canReconcileMt5Intent({ status: "uncertain" }), false);
});

test("preview UI uses safe text rendering and dedicated authenticated endpoints", () => {
  for (const id of [
    "mt5-prepare-preview", "mt5-preview-panel", "mt5-preview-facts",
    "mt5-confirm-phrase", "mt5-confirm-order", "mt5-reconcile-order",
    "mt5-preview-feedback", "mt5-order-intents",
  ]) {
    assert.ok(index.includes(`id="${id}"`), `missing ${id}`);
  }
  assert.ok(index.includes("<code>CONFIRM DEMO ORDER</code>"));
  assert.ok(!connections.includes("innerHTML"));
  assert.ok(connections.includes("textContent ="));
  assert.ok(api.includes("/api/mt5-trading/preview"));
  assert.ok(api.includes("/api/mt5-trading/confirm"));
  assert.ok(api.includes("/api/mt5-trading/reconcile"));
  assert.ok(api.includes("/api/mt5-trading/previews"));
  assert.ok(api.includes("MT5_PREVIEW_TIMEOUT_MS = 90000"));
  assert.ok(api.includes("MT5_CONFIRM_TIMEOUT_MS = 115000"));
  assert.ok(api.includes('credentials: "include"'));
});
