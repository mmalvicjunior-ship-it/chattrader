import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const dashboard = (await readFile(new URL("../src/pages/dashboard.js", import.meta.url), "utf8")).replace(/\r\n/g, "\n");
const index = await readFile(new URL("../index.html", import.meta.url), "utf8");
const css = await readFile(new URL("../src/styles/main.css", import.meta.url), "utf8");

test("primary navigation uses the requested destinations", () => {
  const nav = index.match(/<nav class="sidebar-nav"[\s\S]*?<\/nav>/);
  assert.ok(nav, "primary navigation is missing");
  for (const target of [
    "overview",
    "markets",
    "analysis",
    "workspace",
    "paper",
    "history",
    "connections",
  ]) {
    assert.match(nav[0], new RegExp(`data-view-target="${target}"`), `${target} is missing from nav`);
  }
  assert.ok(!nav[0].includes('data-view-target="charts"'), "Charts should remain a focus mode");
  assert.match(nav[0], /<span>AI Analysis<\/span>/);
  assert.match(nav[0], /<span>History &amp; Performance<\/span>/);
  assert.match(nav[0], /class="nav-item nav-item-utility" data-view-target="settings"/);
});

test("views match the new information architecture", () => {
  for (const view of ["overview", "markets", "analysis", "workspace", "paper", "connections"]) {
    assert.ok(index.includes(`data-view="${view}"`), `${view} view is missing`);
  }
  assert.ok(index.includes('id="view-performance" data-view="history"'));
  assert.ok(index.includes('id="view-overview" data-view="overview"'));
  assert.ok(index.includes('id="overview-chart-slot"'));
  assert.ok(index.includes('id="markets-chart-slot"'));
  assert.ok(index.includes('id="charts-chart-slot"'));
  assert.ok(index.includes('id="workspace-chart-slot"'));
  assert.ok(index.indexOf('id="chart-section"') > index.indexOf('id="markets-chart-slot"'));
  assert.ok(index.indexOf('id="overview-chart-slot"') < index.indexOf('id="chart-section"'));
});

test("demo simulation panel is visible on the paper view", () => {
  assert.ok(index.includes('id="view-paper" data-view="paper"'), 'paper view must exist');
  // Demo panel heading must exist inside the paper view section.
  assert.ok(index.includes('id="demo-heading"'), 'demo-heading is missing from index.html');
  assert.ok(index.includes('class="panel demo-panel"'), 'demo-panel class is missing');
  // The demo panel must contain the simulated label and control buttons.
  assert.ok(index.includes('SIMULATED — NOT REAL MARKET DATA OR REAL PROFITS'), 'demo simulated label is missing');
  assert.ok(index.includes('id="demo-start"'), 'demo-start button is missing');
  assert.ok(index.includes('id="demo-pause"'), 'demo-pause button is missing');
  assert.ok(index.includes('id="demo-resume"'), 'demo-resume button is missing');
  assert.ok(index.includes('id="demo-reset"'), 'demo-reset button is missing');
  // Demo summary cards must exist.
  for (const id of [
    'demo-symbol', 'demo-price', 'demo-change', 'demo-signal',
    'demo-cash', 'demo-equity', 'demo-realized', 'demo-unrealized',
    'demo-total-pnl', 'demo-open', 'demo-closed', 'demo-updated',
    'demo-signal-reason', 'demo-activity', 'demo-status', 'demo-feedback', 'demo-error',
    'demo-trades-table',
  ]) {
    assert.ok(index.includes(`id="${id}"`), `${id} is missing from demo panel`);
    assert.ok(dashboard.includes(`"${id}"`), `${id} is not referenced by dashboard.js`);
  }
  // The showView function must refresh demo status when paper is shown.
  assert.ok(dashboard.includes('refreshDemoStatus'), 'dashboard must reference refreshDemoStatus');
  // The demo panel must not be hidden by default navigation state logic.
  const showViewFn = dashboard.match(/function showView[\s\S]*?(?=function |const VIEW_META)/);
  if (showViewFn) {
    assert.ok(!showViewFn[0].includes('demo-panel'), 'showView must not explicitly hide demo-panel');
  }
});

test("bot summary shows realized, unrealized and equity from the account snapshot", () => {
  for (const id of [
    'bot-account-realized',
    'bot-account-unrealized',
    'bot-account-equity',
  ]) {
    assert.ok(index.includes(`id="${id}"`), `${id} is missing from the bot summary`);
    assert.ok(dashboard.includes(`"${id}"`), `${id} is not referenced by dashboard.js`);
  }
  // Values must come from the marked account snapshot, not be hardcoded.
  assert.match(dashboard, /bot-account-realized[^\n]*total_realized_pnl/);
  assert.match(dashboard, /bot-account-unrealized[^\n]*total_unrealized_pnl/);
  assert.match(dashboard, /bot-account-equity[^\n]*total_equity/);
});

test("demo trade history renders isolated simulated fills", () => {
  assert.ok(index.includes('id="demo-trades-table"'), 'demo trade history container is missing');
  assert.match(dashboard, /renderTable\(\s*"demo-trades-table"/);
  assert.match(dashboard, /status\.account\.trades/);
  // History rows must be clearly simulated and include realized P/L.
  assert.ok(index.includes('Demo trade history (simulated)'));
  assert.ok(dashboard.includes('No simulated demo trades yet'));
});

test("overview dashboard IDs are rendered from real state", () => {
  const ids = [
    "overview-account-starting",
    "overview-account-cash",
    "overview-account-available",
    "overview-account-equity",
    "overview-account-unrealized",
    "overview-account-realized",
    "overview-account-total-pnl",
    "overview-account-open",
    "overview-account-closed",
    "overview-account-note",
    "overview-account-updated",
    "overview-chart-live-badge",
    "overview-chart-updated",
    "overview-chart-ticks",
    "overview-market-instrument",
    "overview-market-timeframe",
    "overview-market-price",
    "overview-market-provider",
    "overview-market-connection",
    "overview-preview-detail",
    "overview-chart-slot",
    "overview-bot-start",
    "overview-bot-stop",
    "overview-bot-status",
    "overview-bot-market",
    "overview-bot-provider",
    "overview-bot-session-pnl",
    "overview-bot-loss-limit",
    "overview-bot-open",
    "overview-bot-updated",
    "overview-bot-feedback",
    "overview-provider-select",
    "overview-symbol-input",
    "overview-interval-select",
    "overview-load-button",
    "overview-activity",
    "overview-activity-state",
    "overview-activity-message",
    "overview-activity-time",
    "overview-activity-pnl",
    "overview-activity-open",
    "overview-activity-risk",
    "overview-manual-balance",
    "overview-manual-open",
    "overview-manual-realized",
    "overview-manual-activity",
    "overview-analysis-instrument",
    "overview-analysis-trend",
    "overview-analysis-observations",
    "overview-analysis-source",
    "overview-analysis-time",
    "overview-recent",
  ];
  for (const id of ids) {
    assert.ok(index.includes(`id="${id}"`), `${id} is missing from index.html`);
    assert.ok(dashboard.includes(`"${id}"`), `${id} is not rendered by dashboard.js`);
  }
  assert.ok(dashboard.includes("function renderOverviewChartMeta"));
  assert.ok(dashboard.includes("updateLiveCandle(state.charts, frame, state.interval)"));
  assert.ok(dashboard.includes("state.liveTickCount += 1"));
  assert.ok(!dashboard.includes("renderMarketPreview"));
  assert.ok(!dashboard.includes("createElementNS"));
  assert.ok(!index.includes("overview-chart-preview"));
  assert.ok(dashboard.includes("state.account"));
  assert.ok(dashboard.includes("state.botStatus"));
});

test("analysis briefs and history IDs are populated", () => {
  const markupIds = [
    "analysis-brief-source",
    "analysis-brief-instrument",
    "analysis-brief-trend",
    "analysis-brief-observations",
    "analysis-brief-time",
    "workspace-analysis-instrument",
    "workspace-analysis-trend",
    "workspace-analysis-observations",
    "history-valuation",
    "history-equity",
    "history-total-pnl",
    "history-realized",
    "history-unrealized",
    "history-open",
    "history-closed",
    "history-win-rate",
    "history-largest-gain",
    "history-note",
    "history-equity-curve",
    "history-trades-table",
    "history-bot-session-pnl",
    "history-bot-start",
    "history-account-pnl",
    "history-bot-completed",
    "history-ownership-note",
  ];
  for (const id of markupIds) {
    assert.ok(index.includes(`id="${id}"`), `${id} is missing from index.html`);
  }
  assert.ok(dashboard.includes("function renderAnalysisBriefs"));
  assert.ok(dashboard.includes('renderPerformance(account, "history")'));
  assert.ok(dashboard.includes('renderTable(\n    "history-trades-table"'));
  assert.ok(dashboard.includes('prefix === "history"'));
  assert.ok(index.includes("does not store owner or session labels"));
});

test("chart ownership and live lifecycle follow the new destinations", () => {
  assert.ok(dashboard.includes('overview: "overview-chart-slot"'));
  assert.ok(dashboard.includes('markets: "markets-chart-slot"'));
  assert.ok(dashboard.includes("slot.appendChild(chart)"));
  assert.ok(dashboard.includes('const NAV_PARENT = { charts: "markets" }'));
  assert.ok(
    dashboard.includes('["overview", "workspace", "paper", "history"].includes(target)')
  );
  assert.ok(dashboard.includes("const keepLive = Boolean(slot)"));
  assert.match(dashboard, /if \(target === "overview"\) \{\s*requestProviderStatusRefresh\(\);\s*requestOverviewIntelligenceRefresh\(\);/);
  assert.ok(dashboard.includes("visible.dataset.view === \"overview\""));
});

test("responsive CSS covers the new dashboard and history layouts", () => {
  for (const selector of [
    ".overview-command",
    ".command-grid",
    ".overview-live-panel",
    ".overview-chart-meta",
    ".overview-chart-slot .chart-price",
    ".overview-command-grid",
    ".overview-activity",
    ".provider-summary",
    ".provider-card",
    ".overview-account",
    ".overview-summary",
    ".compact-summary",
    ".nav-item-utility",
  ]) {
    assert.ok(css.includes(selector), `${selector} is missing from main.css`);
  }

  assert.ok(css.includes(".overview-chart-slot .toggle-row"));
  assert.ok(css.includes(".overview-chart-slot .indicator-block"));

  const tabletStart = css.indexOf("@media (max-width: 1180px)");
  const tabletEnd = css.indexOf("@media (max-width: 900px)", tabletStart);
  const tablet = css.slice(tabletStart, tabletEnd);
  assert.ok(tablet.includes(".overview-command-grid"));
  assert.ok(tablet.includes(".market-preview-grid"));
  assert.ok(tablet.includes(".performance-grid"));

  const narrowStart = css.indexOf("@media (max-width: 900px)");
  const mobileStart = css.indexOf("@media (max-width: 700px)");
  const tabletNarrow = css.slice(narrowStart, mobileStart);
  assert.ok(tabletNarrow.includes(".overview-chart-meta"));

  const mobile = css.slice(mobileStart);
  assert.ok(mobile.includes(".command-facts"));
  assert.ok(mobile.includes(".overview-chart-slot .chart-price"));
  assert.ok(mobile.includes(".provider-summary"));
  assert.ok(mobile.includes(".overview-summary"));
});
