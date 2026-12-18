import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const dashboard = await readFile(new URL("../src/pages/dashboard.js", import.meta.url), "utf8");
const index = await readFile(new URL("../index.html", import.meta.url), "utf8");
const css = await readFile(new URL("../src/styles/main.css", import.meta.url), "utf8");
const api = await readFile(new URL("../src/services/api.js", import.meta.url), "utf8");
const live = await readFile(new URL("../src/services/live.js", import.meta.url), "utf8");
const connections = await readFile(
  new URL("../src/pages/connections.js", import.meta.url),
  "utf8"
);

function overviewSection() {
  const start = index.indexOf('<section class="view" id="view-overview"');
  const end = index.indexOf('<section class="view" id="view-markets"');
  assert.ok(start >= 0 && end > start, "Overview view was not found");
  return index.slice(start, end);
}

test("Overview Start and Stop are visible controls on the existing backend bot", () => {
  const overview = overviewSection();
  const command = overview.slice(
    overview.indexOf('class="panel overview-command"'),
    overview.indexOf('class="panel overview-live-panel"')
  );

  for (const id of [
    "overview-bot-start",
    "overview-bot-stop",
    "overview-bot-status",
    "overview-bot-market",
    "overview-bot-provider",
    "overview-bot-session-pnl",
    "overview-bot-loss-limit",
    "overview-bot-open",
    "overview-bot-feedback",
  ]) {
    assert.ok(command.includes(`id="${id}"`), `${id} is missing from the Overview command panel`);
  }
  assert.match(command, /Start Bot/);
  assert.match(command, /Stop Bot/);
  assert.match(command, /Virtual funds only/);

  assert.match(dashboard, /document\.getElementById\("overview-bot-start"\)\.addEventListener\("click", handleBotStart\)/);
  assert.match(dashboard, /document\.getElementById\("overview-bot-stop"\)\.addEventListener\("click", handleBotStop\)/);
  assert.match(dashboard, /const status = await api\.startBot\(\{ \.\.\.params, \.\.\.botSettingsPayload\(\) \}\)/);
  assert.match(dashboard, /const status = await api\.stopBot\(\)/);
  assert.match(dashboard, /if \(state\.botBusy\) return;/);
  assert.match(dashboard, /Stop it before starting a new session/);
  assert.match(api, /export function startBot/);
  assert.match(api, /export function stopBot/);
  assert.ok(!overview.includes("broker") || overview.includes("no broker"));
});

test("Overview shows the one real chart and counts only validated live ticks", () => {
  assert.match(dashboard, /overview: "overview-chart-slot"/);
  assert.match(dashboard, /slot\.appendChild\(chart\)/);
  assert.match(dashboard, /updateLiveCandle\(state\.charts, frame, state\.interval\)/);
  assert.match(dashboard, /if \(!updated\) return;/);
  assert.match(dashboard, /state\.liveTickCount \+= 1/);
  assert.match(dashboard, /renderOverviewChartMeta\(\{ lastTickAt: frame\.received_at \}\)/);
  assert.match(dashboard, /requestAccountRefresh\(\)/);
  assert.match(dashboard, /statusLabels = \{[\s\S]*?connecting: "Connecting"[\s\S]*?live: "Live"/);
  assert.match(dashboard, /Historical candles are shown\./);
  assert.ok(!dashboard.includes("renderMarketPreview"));
  assert.ok(!dashboard.includes("createElementNS"));
  assert.ok(!index.includes("overview-chart-preview"));

  assert.ok(css.includes(".overview-chart-slot .toggle-row"));
  assert.ok(css.includes(".overview-chart-slot .indicator-block"));
  assert.ok(css.includes(".overview-chart-slot .chart-price"));
});

test("Overview account figures use the backend marked snapshot", () => {
  for (const id of [
    "overview-account-starting",
    "overview-account-cash",
    "overview-account-equity",
    "overview-account-unrealized",
    "overview-account-realized",
    "overview-account-total-pnl",
    "overview-account-open",
    "overview-account-closed",
    "overview-account-updated",
  ]) {
    assert.ok(index.includes(`id="${id}"`), `${id} is missing from Overview`);
    assert.ok(dashboard.includes(`"${id}"`), `${id} is not rendered from state`);
  }
  assert.match(dashboard, /renderAccount\(await api\.getMarkedPaperAccount\(\)\)/);
  assert.match(dashboard, /renderAccount\(status\.account\)/);
  assert.match(dashboard, /ACCOUNT_TICK_REFRESH_MS = 5000/);
  assert.match(dashboard, /function requestAccountRefresh/);
  assert.match(dashboard, /state\.accountRefreshedAt = Date\.now\(\)/);
  assert.match(api, /getMarkedPaperAccount/);
  assert.match(api, /mark_prices: "true"/);
});

test("Overview provider cards report capabilities without inventing accounts or P/L", () => {
  const overview = overviewSection();
  assert.match(overview, /Market-data providers/);
  assert.match(overview, /Public price feeds are shown separately\. No brokerage account is implied\./);
  assert.match(overview, /Market-data connections supply prices only/);
  assert.match(overview, /id="overview-deriv-connection"/);
  assert.match(overview, /id="overview-kraken-connection"/);
  assert.match(overview, /id="overview-deriv-data"/);
  assert.match(overview, /id="overview-kraken-data"/);
  assert.match(overview, /id="overview-deriv-selected"/);
  assert.match(overview, /id="overview-kraken-selected"/);

  assert.match(dashboard, /providerTickConfirmed/);
  assert.match(dashboard, /state\.liveTickCount \+= 1;\s*queuedLiveTickUi = frame;\s*if \(liveTickUiFrame !== null\) return;/);
  assert.match(dashboard, /renderAcceptedLiveTick\(latestTick\)/);
  assert.match(dashboard, /renderOverviewChartMeta\(detail\);\s*\/\/ Provider cards must follow/);
  assert.match(dashboard, /streaming\.active && capabilities\.live_ticks/);
  assert.match(dashboard, /Historical candles available; live ticks idle/);
  assert.match(dashboard, /Backend stream active; no tick received in this tab/);
  assert.match(dashboard, /api\.getProviderStatus\(id\)/);
  assert.match(dashboard, /currentParams\(\)\.provider/);
  // Backend states stay distinct on the cards: a fresh instance's not_tested
  // (or a transport failure while checking) must not render as Unavailable,
  // and a stale feed must not render as Verified.
  assert.match(dashboard, /function providerMarketConfirmed/);
  assert.match(dashboard, /backendStatus === "stale"/);
  assert.match(dashboard, /badgeLabel = "Not tested"/);
  assert.match(dashboard, /badgeLabel = "Stale"/);
  assert.match(dashboard, /badgeLabel = "Unavailable"/);
  assert.match(dashboard, /Public candles received in this session/);
  assert.ok(!dashboard.includes('connected ? "Verified" : "Unavailable"'));
  assert.ok(!dashboard.includes("providerPnl"));
  assert.ok(!dashboard.includes("providerBalance"));
});

test("Provider defaults and symbol support come from the backend registry", async () => {
  const {
    compatibleSymbolFromRegistry,
    defaultsFromRegistry,
    resolveSymbolFromRegistry,
    providerSelectionFromRegistry,
  } = await import("../src/pages/dashboard.js");

  const directory = {
    providers: [
      {
        id: "deriv",
        name: "Deriv public market data",
        implemented: true,
        default_symbol: "R50",
        default_interval: "1m",
        supported_symbols: { R50: "R_50", BTCUSD: "cryBTCUSD" },
        timeframes: ["1m", "5m", "15m", "1h", "1d"],
        live_intervals: ["1m", "5m", "15m"],
        capabilities: { live_ticks: true },
      },
      {
        id: "kraken",
        name: "Kraken public market data",
        implemented: true,
        default_symbol: "BTCUSD",
        default_interval: "1m",
        supported_symbols: { BTCUSD: "BTC/USD", ETHUSD: "ETH/USD" },
        live_intervals: ["1m", "5m", "15m"],
        timeframes: ["1m", "5m", "15m", "1h"],
        capabilities: { live_ticks: true },
      },
      {
        id: "metatrader-5",
        name: "MetaTrader 5",
        implemented: true,
        supported_symbols: {},
        default_symbol: null,
        timeframes: ["1m", "5m", "1h"],
        live_intervals: [],
        capabilities: { live_ticks: true },
      },
      {
        id: "yahoo-finance",
        name: "Yahoo Finance",
        implemented: true,
        default_symbol: "AAPL",
        default_interval: "1d",
        supported_symbols: { AAPL: "AAPL", MSFT: "MSFT" },
        timeframes: ["1m", "1d"],
        capabilities: { live_ticks: false },
      },
    ],
  };

  assert.deepEqual(defaultsFromRegistry(directory.providers), {
    providerId: "deriv",
    symbol: "R50",
    interval: "1m",
    descriptor: directory.providers[0],
  });
  assert.deepEqual(resolveSymbolFromRegistry(directory.providers, "deriv", "R50"), {
    ok: true,
    symbol: "R50",
    nativeSymbol: "R_50",
    descriptor: directory.providers[0],
  });
  assert.equal(
    compatibleSymbolFromRegistry(directory.providers, "kraken", "R50"),
    "BTCUSD"
  );
  assert.equal(
    defaultsFromRegistry([
      {
        ...directory.providers[0],
        default_symbol: "NOT-REGISTERED",
      },
    ]).symbol,
    "R50"
  );
  const toKraken = providerSelectionFromRegistry(
    directory.providers,
    "kraken",
    "R50",
    "1h"
  );
  assert.deepEqual(
    { providerId: toKraken.providerId, symbol: toKraken.symbol, interval: toKraken.interval },
    { providerId: "kraken", symbol: "BTCUSD", interval: "1h" }
  );
  const toUnavailableMt5 = providerSelectionFromRegistry(
    directory.providers,
    "metatrader-5",
    "BTCUSD",
    "1h"
  );
  assert.equal(toUnavailableMt5.available, false);
  assert.equal(toUnavailableMt5.symbol, "");
  assert.equal(toUnavailableMt5.interval, "1h");
  const backToDeriv = providerSelectionFromRegistry(
    directory.providers,
    "deriv",
    toUnavailableMt5.symbol,
    toUnavailableMt5.interval
  );
  assert.deepEqual(
    { providerId: backToDeriv.providerId, symbol: backToDeriv.symbol, interval: backToDeriv.interval },
    { providerId: "deriv", symbol: "R50", interval: "1h" }
  );
  const toYahoo = providerSelectionFromRegistry(
    directory.providers,
    "yahoo-finance",
    "R50",
    "1h"
  );
  assert.deepEqual(
    { symbol: toYahoo.symbol, interval: toYahoo.interval },
    { symbol: "AAPL", interval: "1d" }
  );
  assert.equal(
    resolveSymbolFromRegistry(directory.providers, "kraken", "R50").ok,
    false
  );
  assert.match(index, /id="overview-unsupported-symbol"/);
  assert.match(index, /id="market-unsupported-symbol"/);
  assert.match(dashboard, /UNSUPPORTED SYMBOL/);
  assert.match(dashboard, /No price or historical data was substituted/);
  assert.match(dashboard, /api\.getProviderDirectory\(\)/);
  assert.match(dashboard, /state\.providerDirectory/);
  assert.ok(!dashboard.includes("DERIV_NATIVE_SYMBOLS"));
  assert.ok(!dashboard.includes("KRAKEN_LIVE_SYMBOLS"));
});

test("Provider switching cleans old subscriptions and applies registry defaults", () => {
  assert.match(dashboard, /function applyProviderChange/);
  assert.match(dashboard, /function resetMarketDataState/);
  assert.match(dashboard, /stopLiveStream\(\{ render: false \}\)/);
  assert.match(dashboard, /state\.liveTick = null/);
  assert.match(dashboard, /state\.liveTickCount = 0/);
  assert.match(dashboard, /clearAllCharts\(state\.charts\)/);
  assert.match(dashboard, /applyProviderChange\(event\.target\.value\)/);
  assert.match(dashboard, /providerSelectionFromRegistry\(/);
  assert.match(
    dashboard,
    /writeSelection\(selection\.providerId, selection\.symbol, selection\.interval\)/
  );
  assert.match(dashboard, /function updateMarketLoadControls/);
  assert.match(dashboard, /function showNoAvailableSymbols/);
  assert.match(dashboard, /button\.disabled = !enabled/);
  assert.match(
    dashboard,
    /symbol: document\.getElementById\("symbol-input"\)\.value\.trim\(\)/
  );
  assert.match(dashboard, /startLiveStream\(market\)/);
  assert.match(live, /closeSocket\(\);/);
  assert.match(live, /generation \+= 1;/);
});

test("historical candles render before analysis and live streaming follows valid history", () => {
  const start = dashboard.indexOf("async function loadMarketAndAnalysis()");
  const end = dashboard.indexOf("\nfunction sourceKind", start);
  const loader = dashboard.slice(start, end);

  assert.ok(start >= 0 && end > start, "market loader was not found");
  assert.ok(loader.indexOf("await api.getMarketData(requestParams)") <
    loader.indexOf("redrawCharts();"));
  assert.ok(loader.indexOf("redrawCharts();") < loader.indexOf("startLiveStream(market)"));
  assert.ok(loader.indexOf("startLiveStream(market)") < loader.indexOf("await analysisPromise"));
  assert.match(loader, /analysisMatchesMarket\(analysisResult\.analysis, market\)/);
  assert.match(loader, /Historical candles loaded; analysis is still loading/);
  assert.match(api, /provider returned no historical candles/);
  assert.match(api, /invalid or unordered OHLC candles/);
});

test("Overview chart controls drive the shared market loader", () => {
  for (const id of [
    "overview-provider-select",
    "overview-symbol-input",
    "overview-interval-select",
    "overview-load-button",
  ]) {
    assert.ok(index.includes(`id="${id}"`), `${id} is missing from Overview`);
    assert.ok(dashboard.includes(`"${id}"`), `${id} is not wired in dashboard.js`);
  }
  assert.match(dashboard, /function applyOverviewSelection/);
  assert.match(dashboard, /function setupOverviewControls/);
  assert.match(dashboard, /setupOverviewControls\(\);/);
  assert.match(dashboard, /element\.addEventListener\("change", applyOverviewSelection\)/);
  assert.match(dashboard, /loadButton\.addEventListener\("click", applyOverviewSelection\)/);
  assert.match(dashboard, /function syncOverviewControls/);
  assert.match(dashboard, /loadMarketAndAnalysis\(\);/);
});

test("Provider status labels separate historical data from live verification", () => {
  const overview = overviewSection();

  // Historical loads must never be presented as a verified live connection.
  assert.match(dashboard, /const liveVerified = backendStatus === "connected" \|\| tickConfirmed;/);
  assert.ok(!dashboard.includes('confirmed = backendStatus === "connected" || marketConfirmed'));
  assert.match(dashboard, /historical snapshots loaded/);
  assert.match(dashboard, /live connection \$\{liveReason\}/);
  assert.match(overview, /Latest successful update/);
  assert.match(overview, /Selected chart provider/);
  assert.match(connections, /not_tested: "Not tested \(live feed\)"/);
});
