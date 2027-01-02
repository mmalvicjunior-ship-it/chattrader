import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

global.window = { CHART_APP_API_BASE_URL: "http://test.local" };
const api = await import("../src/services/api.js");
const connections = await readFile(new URL("../src/pages/connections.js", import.meta.url), "utf8");
const apiSource = await readFile(new URL("../src/services/api.js", import.meta.url), "utf8");
const backendSource = await readFile(new URL("../../backend/app/api/deriv_trading.py", import.meta.url), "utf8");
const serviceSource = await readFile(new URL("../../backend/app/services/deriv_trading.py", import.meta.url), "utf8");

test("Deriv DEMO API client targets only authenticated demo endpoints with CSRF", async () => {
  const originalFetch = global.fetch;
  const originalDocument = global.document;
  global.document = { cookie: "chattrader_csrf=csrf-deriv" };
  const calls = [];
  global.fetch = async (url, init) => {
    calls.push({ url, init });
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ connected: true, demo_only: true, live_trading_enabled: false }),
    };
  };

  try {
    await api.getDerivTradingStatus();
    await api.getDerivTradingInstruments(25);
    await api.getDerivTradingContracts("R_50");
    await api.getDerivTradingQuote("R_50");
    await api.connectDerivDemoTrading({ api_token: "secret-token", app_id: "12345" });
    await api.updateDerivDemoSettings({ symbol: "R_50", stake_usd: 2 });
    await api.startDerivDemoTrading();
    await api.stopDerivDemoTrading();
    await api.emergencyStopDerivDemoTrading({ close_positions: false });
    await api.clearDerivDemoEmergencyStop();
    await api.syncDerivDemoTrading();
    await api.runDerivDemoCycle();
    await api.closeDerivDemoContract(444444);
    await api.updateDerivDemoLimitOrders({ contract_id: 444444, stop_loss: 0.5, take_profit: 1.0 });
    await api.getDerivDemoHistory(25);
    await api.getDerivDemoOrders(25);
    await api.getDerivDemoEvents(25);
    await api.disconnectDerivDemoTrading();

    assert.deepEqual(
      calls.map(({ url, init }) => [url, init.method || "GET"]),
      [
        ["http://test.local/api/deriv-trading/status", "GET"],
        ["http://test.local/api/deriv-trading/instruments?limit=25", "GET"],
        ["http://test.local/api/deriv-trading/contracts?symbol=R_50", "GET"],
        ["http://test.local/api/deriv-trading/quote?symbol=R_50", "GET"],
        ["http://test.local/api/deriv-trading/connect", "POST"],
        ["http://test.local/api/deriv-trading/settings", "PUT"],
        ["http://test.local/api/deriv-trading/start", "POST"],
        ["http://test.local/api/deriv-trading/stop", "POST"],
        ["http://test.local/api/deriv-trading/emergency-stop", "POST"],
        ["http://test.local/api/deriv-trading/clear-emergency-stop", "POST"],
        ["http://test.local/api/deriv-trading/sync", "POST"],
        ["http://test.local/api/deriv-trading/cycle", "POST"],
        ["http://test.local/api/deriv-trading/close", "POST"],
        ["http://test.local/api/deriv-trading/limit-orders", "POST"],
        ["http://test.local/api/deriv-trading/history?limit=25", "GET"],
        ["http://test.local/api/deriv-trading/orders?limit=25", "GET"],
        ["http://test.local/api/deriv-trading/events?limit=25", "GET"],
        ["http://test.local/api/deriv-trading/disconnect", "POST"],
      ]
    );
    for (const { init } of calls) {
      assert.equal(init.credentials, "include");
      assert.equal(init.headers.Authorization, undefined);
      assert.equal(init.headers["X-Session-Token"], undefined);
    }
    for (const { init } of calls.filter(({ init }) => init.method && init.method !== "GET")) {
      assert.equal(init.headers["X-CSRF-Token"], "csrf-deriv");
    }
    assert.equal(calls[0].init.headers["X-CSRF-Token"], undefined);
    assert.deepEqual(JSON.parse(calls[4].init.body), { api_token: "secret-token", app_id: "12345" });
    assert.deepEqual(JSON.parse(calls[12].init.body), { contract_id: 444444 });
    assert.equal(api.DERIV_TRADING_TIMEOUT_MS, 60000);
  } finally {
    global.fetch = originalFetch;
    if (originalDocument === undefined) delete global.document;
    else global.document = originalDocument;
  }
});

test("Deriv DEMO API client surfaces backend errors without swallowing status", async () => {
  const originalFetch = global.fetch;
  global.fetch = async () => ({
    ok: false,
    status: 403,
    text: async () => JSON.stringify({ detail: { state: "real_account_rejected", message: "Real-money accounts are disabled." } }),
  });

  try {
    await assert.rejects(
      api.connectDerivDemoTrading({ api_token: "secret-token" }),
      (error) => error.status === 403 && /Real-money accounts are disabled/.test(error.message)
    );
  } finally {
    global.fetch = originalFetch;
  }
});

test("Deriv DEMO UI exposes connection, controls, errors and emergency stop only for Deriv", () => {
  for (const token of [
    "renderDerivDemoTradingSection",
    "refreshDerivDemoStatus",
    "runDerivDemoAction",
    'id === "deriv"',
    'id = "deriv-demo-trading-section"',
    'id = "deriv-demo-token-input"',
    'tokenInput.type = "password"',
    'tokenInput.value = ""',
    "Connect DEMO account",
    "Start automation",
    "Stop automation",
    "Sync account",
    "Run one cycle",
    "Emergency stop",
    "Clear emergency stop",
    "Save settings",
    "Refresh instruments",
    "Latest quote",
    "$10 stake cap",
    "Real-money execution",
    "Disabled",
    "Demo Simulation and Paper Trading stay separate",
    "getDerivTradingStatus",
    "emergencyStopDerivDemoTrading",
    "closeDerivDemoContract",
    "updateDerivDemoLimitOrders",
  ]) {
    assert.ok(connections.includes(token), `${token} is missing from the Deriv DEMO UI`);
  }
  assert.ok(!/localStorage|sessionStorage/.test(connections + apiSource));
  assert.ok(connections.includes("button.disabled = disabled || derivDemoBusy"));
});

test("Deriv DEMO backend and frontend never allow live execution or leak credentials", () => {
  assert.ok(backendSource.includes("Live/real trading is disabled"));
  assert.ok(backendSource.includes("emergency-stop"));
  assert.ok(backendSource.includes("get_current_user"));
  assert.ok(serviceSource.includes("DEMO_MAX_STAKE_USD = float(mt5_trading.DEMO_MAX_RISK_USD)"));
  assert.ok(serviceSource.includes("validate_demo_otp_url"));
  assert.ok(serviceSource.includes("idempotency_key"));
  assert.ok(serviceSource.includes("failed_uncertain"));
  assert.ok(!/localStorage|sessionStorage/.test(apiSource));
});
