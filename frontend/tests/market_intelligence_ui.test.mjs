import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const dashboard = await readFile(
  new URL("../src/pages/dashboard.js", import.meta.url),
  "utf8"
);
const index = await readFile(new URL("../index.html", import.meta.url), "utf8");
const api = await readFile(
  new URL("../src/services/api.js", import.meta.url),
  "utf8"
);
const css = await readFile(
  new URL("../src/styles/main.css", import.meta.url),
  "utf8"
);

function setMinimalDom() {
  global.document = {
    createElement: () => ({
      className: "",
      textContent: "",
      dataset: {},
      children: [],
      append(...nodes) {
        this.children.push(...nodes);
      },
      replaceChildren(...nodes) {
        this.children = nodes;
      },
    }),
    getElementById: () => null,
    querySelectorAll: () => [],
  };
}

test("Explore and Compare are dedicated destinations using the shared chart lifecycle", () => {
  for (const target of ["explorer", "compare"]) {
    assert.match(index, new RegExp(`data-view-target="${target}"`));
    assert.ok(index.includes(`id="view-${target}" data-view="${target}"`));
    assert.match(dashboard, new RegExp(`${target}: \\[`));
  }
  assert.match(dashboard, /if \(\s*target === "explorer"/);
  assert.match(dashboard, /loadMarketExplorer\(\);/);
  assert.match(dashboard, /if \(target === "compare"\)/);
  assert.match(dashboard, /setupMarketIntelligence\(\);/);
  assert.match(
    dashboard,
    /assetSelect\.addEventListener\("change", \(\) => loadMarketExplorer\(readExplorerFilters\(\)\)\)/
  );
  assert.match(
    dashboard,
    /search\.addEventListener\("change", \(\) => loadMarketExplorer\(readExplorerFilters\(\)\)\)/
  );
  assert.ok(!dashboard.includes('explorer: "explorer-chart-slot"'));
  assert.ok(!dashboard.includes('compare: "compare-chart-slot"'));
});

test("Explorer and comparison use registry-owned data and keep provider provenance", () => {
  assert.match(api, /export function getMarketCatalog/);
  assert.match(api, /export function exploreMarkets/);
  assert.match(api, /export function compareMarkets/);
  assert.match(api, /MARKET_INTELLIGENCE_TIMEOUT_MS = 60000/);
  assert.match(dashboard, /await api\.getMarketCatalog\(\)/);
  assert.match(dashboard, /await api\.exploreMarkets\(\{/);
  assert.match(dashboard, /await api\.compareMarkets\(\{/);
  assert.match(dashboard, /appendMarketFact\(facts, "Candle time", formatUtcShort\(item\.candle_time\)\)/);
  assert.match(dashboard, /appendMarketFact\(facts, "Fetched", formatUtcShort\(item\.fetched_at\)\)/);
  assert.match(dashboard, /appendMarketFact\(facts, "Freshness", formatAge\(item\.freshness_seconds\)\)/);
  assert.match(dashboard, /\{ label: "Freshness", key: "freshness_seconds"/);
  assert.match(dashboard, /No prices were invented/);
  assert.ok(!dashboard.includes("DERIV_NATIVE_SYMBOLS"));
  assert.ok(!dashboard.includes("KRAKEN_LIVE_SYMBOLS"));
  assert.ok(!dashboard.includes("LIVE_PROVIDERS"));
  assert.ok(!dashboard.includes("PROVIDER_LABELS"));
});

test("Comparison display keeps independent timestamps, differences and failures", () => {
  assert.match(dashboard, /\{ label: "Candle time", key: "candle_time"/);
  assert.match(dashboard, /\{ label: "Fetched", key: "fetched_at"/);
  assert.match(dashboard, /gap \$\{formatNumber\(gap\.absolute_difference, 2\)\}/);
  assert.match(dashboard, /\$\{gap\.note\}/);
  assert.match(dashboard, /result\.methodology \|\| "Methodology unavailable\."/);
  assert.match(dashboard, /result\.failures \|\| \[\]/);
  assert.match(dashboard, /no substitute was used/i);
  assert.match(index, /id="compare-differences" class="compare-differences"/);
  assert.match(index, /id="compare-failures" class="compare-failures"/);
  assert.ok(css.includes(".comparison-table table"));
});

test("chat payload includes opted-in comparison markets with provider and timeframe", async () => {
  setMinimalDom();
  const { buildChatPayload } = await import("../src/pages/dashboard.js");
  const markets = [
    {
      provider_id: "deriv",
      symbol: "R50",
      interval: "1m",
      range: "1mo",
      native_symbol: "R_50",
    },
    {
      provider_id: "yahoo-finance",
      symbol: "AAPL",
      interval: "1d",
      range: "1mo",
      native_symbol: "AAPL",
    },
  ];

  const optedIn = buildChatPayload(
    "Compare these markets",
    { symbol: "BTCUSD", interval: "1h", range: "1y" },
    null,
    { useMarkets: true, markets }
  );
  assert.deepEqual(optedIn.markets, [
    { provider_id: "deriv", symbol: "R50", interval: "1m", range: "1mo" },
    {
      provider_id: "yahoo-finance",
      symbol: "AAPL",
      interval: "1d",
      range: "1mo",
    },
  ]);
  assert.equal(optedIn.symbol, "BTCUSD");

  const notOptedIn = buildChatPayload(
    "Compare these markets",
    {},
    null,
    { useMarkets: false, markets }
  );
  assert.equal(notOptedIn.markets, undefined);
});

test("chat metadata and evidence identify provider timestamps and missing data", async () => {
  setMinimalDom();
  const { chatEvidenceFromResponse, chatMetaFromResponse } = await import(
    "../src/pages/dashboard.js"
  );
  const response = {
    source: "live",
    market_comparison: {
      items: [
        {
          provider_id: "deriv",
          provider: "Deriv public market data",
          symbol: "R50",
          close: 75.6,
          change_percent: 1.25,
          candle_time: "2026-11-30T14:22:00Z",
          fetched_at: "2026-11-30T14:22:05Z",
          freshness_seconds: 9,
          source: "live",
          provider_status: "ok",
          interval: "1m",
          range: "1mo",
          evidence_summary: "bullish trend",
        },
      ],
      failures: [
        {
          provider_id: "kraken",
          symbol: "BTCUSD",
          reason: "public request failed",
        },
      ],
    },
  };

  const meta = chatMetaFromResponse(response).join(" · ");
  assert.match(meta, /Deriv public market data \[deriv\]/);
  assert.match(meta, /2026-11-30 14:22:00 UTC/);
  assert.match(meta, /2026-11-30 14:22:05 UTC/);
  assert.match(meta, /Unavailable: kraken\/BTCUSD/);
  assert.match(meta, /missing data is not a neutral signal/i);

  const evidence = chatEvidenceFromResponse(response);
  assert.equal(evidence.length, 2);
  assert.equal(evidence[0].category, "provider evidence");
  assert.match(evidence[0].detail, /Deriv public market data/);
  assert.equal(evidence[1].category, "missing data");
  assert.match(evidence[1].detail, /No substitute price was used/);
});

test("bot controls expose Starting, Stopping, Error and real backend errors", () => {
  assert.match(dashboard, /botAction: null/);
  assert.match(dashboard, /state\.botAction = "starting"/);
  assert.match(dashboard, /state\.botAction = "stopping"/);
  assert.match(dashboard, /status === "Error"\s*\? "Restart after error"/);
  assert.match(dashboard, /stopping\s*\? "Stopping…" : "Stop Bot"/);
  assert.match(dashboard, /if \(status === "Error" \|\| status === "Risk Limit Reached"\) return "error"/);
  assert.match(
    dashboard,
    /\["Starting", "Running", "Paused", "Risk Limit Reached", "Stopping", "Error"\]/
  );
  assert.match(dashboard, /setText\("bot-error", errorMessage\)/);
  assert.match(dashboard, /setText\("overview-bot-error", errorMessage\)/);
  assert.match(dashboard, /bot-error/);
  assert.ok(index.includes('id="bot-error"'));
  assert.ok(index.includes('id="overview-bot-error"'));
});

test("Overview intelligence reads registry facts without inventing live prices", () => {
  for (const id of [
    "overview-intelligence-providers",
    "overview-intelligence-instruments",
    "overview-intelligence-live",
    "overview-intelligence-trend",
    "overview-intelligence-mover",
    "overview-intelligence-updated",
    "overview-intelligence-movements",
    "overview-intelligence-note",
    "overview-intelligence-refresh",
  ]) {
    assert.ok(index.includes(`id="${id}"`), `${id} is missing`);
    assert.ok(dashboard.includes(`"${id}"`), `${id} is not rendered`);
  }
  assert.match(dashboard, /function renderOverviewIntelligence/);
  assert.match(dashboard, /renderOverviewIntelligence\(\);/);
  assert.match(dashboard, /Movements are historical daily-candle changes over a common 1-month window/);
  assert.match(dashboard, /map\(\(\[id, label\]\) => `\$\{label\} \$\{providerCounts\[id\] \|\| 0\}`\)/);
  assert.match(dashboard, /Missing values are not neutral signals/);
  assert.match(dashboard, /Historical-only provider/);
  assert.ok(css.includes(".overview-intelligence"));
});

test("Overview automatically refreshes the full comparable market universe without extra streams", () => {
  assert.match(dashboard, /function loadOverviewIntelligence/);
  assert.match(dashboard, /interval: "1d",\s*range: "1mo",\s*limit: 48/);
  assert.match(dashboard, /OVERVIEW_INTELLIGENCE_REFRESH_MS = 2 \* 60 \* 1000/);
  assert.match(dashboard, /loadMarketCatalog\(\)\.then\(\(ready\) => \{\s*if \(ready && document\.body\?\.dataset\.activeView === "overview"\) \{\s*requestOverviewIntelligenceRefresh\(\{ force: true \}\);/);
  assert.match(dashboard, /scheduleOverviewIntelligenceRefresh/);
  assert.match(dashboard, /clearOverviewIntelligenceTimer/);
  assert.match(dashboard, /Live ticks are available only for the selected chart/);
  assert.match(dashboard, /historical-only\./);
});
