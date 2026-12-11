import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const dashboard = await readFile(new URL("../src/pages/dashboard.js", import.meta.url), "utf8");
const index = await readFile(new URL("../index.html", import.meta.url), "utf8");
const css = await readFile(new URL("../src/styles/main.css", import.meta.url), "utf8");

test("workspace markup exposes controls, account figures, and analytics", () => {
  for (const id of [
    "workspace-provider-select",
    "workspace-symbol-input",
    "workspace-interval-select",
    "workspace-load-button",
    "workspace-fit-button",
    "chart-fit-button",
    "chart-legend",
    "workspace-market-symbol",
    "workspace-market-price",
    "workspace-market-source",
    "workspace-market-time",
    "workspace-live-badge",
    "workspace-chart-error",
    "workspace-equity",
    "workspace-available",
    "workspace-unrealized",
    "workspace-realized",
    "workspace-total-pnl",
    "workspace-open-count",
    "workspace-closed-count",
    "workspace-account-epoch",
    "workspace-valuation-source",
    "workspace-balance-note",
    "workspace-positions-table",
    "workspace-trades-table",
    "workspace-equity-curve",
    "workspace-win-rate",
    "workspace-largest-gain",
    "workspace-largest-loss",
    "workspace-realized-history-table",
    "workspace-analytics-empty",
    "workspace-analytics-note",
  ]) {
    assert.ok(index.includes(`id="${id}"`), `${id} is missing from workspace markup`);
  }

  assert.ok(!index.includes("Start Trade · Demo integration pending"));
  assert.ok(index.includes('id="workspace-start" type="button" class="button workspace-start"'));
  assert.ok(index.includes("Open paper ticket · virtual funds only"));
});

test("dashboard uses the marked API, fits after reparenting, and separates reviews from orders", () => {
  assert.ok(dashboard.includes("renderAccount(await api.getMarkedPaperAccount())"));
  assert.ok(dashboard.includes("requestAnimationFrame(() => fitCharts(state.charts, visibility()))"));
  assert.ok(dashboard.includes("subscribeChartLegend(state.charts"));
  assert.ok(dashboard.includes('renderPerformance(account, "workspace")'));
  assert.ok(dashboard.includes('empty.hidden = Boolean(performance.has_closed_trades)'));
  assert.ok(dashboard.includes("setText(\"workspace-chart-error\""));
  assert.ok(dashboard.includes("function applyWorkspaceSelection()"));
  assert.ok(dashboard.includes('showView("paper", true)'));
  assert.ok(dashboard.includes("Paper ticket opened. Recording a simulated fill there never sends a broker order."));
  assert.ok(!dashboard.includes("api.getPaperAccount()"));
});

test("marked account helper requests the read-only price overlay", async () => {
  globalThis.window = { CHART_APP_API_BASE_URL: "http://api.test" };
  const requested = [];
  globalThis.fetch = async (url) => {
    requested.push(url);
    return {
      ok: true,
      text: async () => JSON.stringify({ valuation_source: "live" }),
    };
  };
  const { getMarkedPaperAccount } = await import("../src/services/api.js");

  const account = await getMarkedPaperAccount();
  assert.equal(account.valuation_source, "live");
  assert.equal(requested[0], "http://api.test/api/paper/account?mark_prices=true");
});

test("responsive CSS supports the terminal layout at desktop, tablet, and mobile widths", () => {
  for (const selector of [
    ".terminal-toolbar",
    ".market-strip",
    ".workspace-terminal-grid",
    ".workspace-chart-slot .chart-price",
    ".workspace-summary",
    ".terminal-bottom-grid",
    ".analytics-summary",
    ".chart-legend",
  ]) {
    assert.ok(css.includes(selector), `${selector} is missing from main.css`);
  }

  const tabletStart = css.indexOf("@media (max-width: 1180px)");
  const tabletEnd = css.indexOf("@media (max-width: 900px)", tabletStart);
  assert.ok(tabletStart >= 0 && tabletEnd > tabletStart, "tablet breakpoint is missing");
  const tablet = css.slice(tabletStart, tabletEnd);
  assert.ok(tablet.includes(".workspace-terminal-grid"));
  assert.ok(tablet.includes(".market-strip"));

  const mobileStart = css.indexOf("@media (max-width: 700px)");
  assert.ok(mobileStart >= 0, "mobile breakpoint is missing");
  const mobile = css.slice(mobileStart);
  assert.ok(mobile.includes(".terminal-toolbar"));
  assert.ok(mobile.includes(".workspace-chart-slot .chart-price"));
});
