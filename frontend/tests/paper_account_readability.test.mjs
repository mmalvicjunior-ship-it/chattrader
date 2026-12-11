import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const dashboard = await readFile(new URL("../src/pages/dashboard.js", import.meta.url), "utf8");
const index = await readFile(new URL("../index.html", import.meta.url), "utf8");
const css = await readFile(new URL("../src/styles/main.css", import.meta.url), "utf8");
const ui = await readFile(new URL("../src/components/ui.js", import.meta.url), "utf8");

test("paper account markup labels cash, equity, and each P/L source explicitly", () => {
  for (const label of [
    "Available balance (virtual cash)",
    "Total equity (cash + open positions)",
    "Unrealized P/L (open positions)",
    "Realized P/L (completed trades)",
    "Total P/L (realized + unrealized)",
  ]) {
    assert.ok(index.includes(label), `${label} is missing from the paper account markup`);
  }

  assert.match(index, /no open positions and no completed trades, both P\/L figures are exactly zero/i);
  assert.match(index, /id="account-pnl-explanation"/);
  assert.match(index, /id="account-valuation-note"/);
  assert.match(index, /id="account-valuation-updated"/);
  assert.match(index, /id="account-valuation-badge"/);
  assert.match(index, /id="overview-account-valuation-badge"/);
  assert.match(index, /id="workspace-valuation-updated"/);
});

test("account rendering shows fresh, stale, unavailable, and fill-only valuation states", () => {
  assert.match(dashboard, /function valuationStatusLabel\(status\)/);
  assert.match(dashboard, /"✓ Fresh"/);
  assert.match(dashboard, /"⚠ Stale"/);
  assert.match(dashboard, /"⚠ Unavailable"/);
  assert.match(dashboard, /"Fill only"/);
  assert.match(dashboard, /row\.price_note/);
  assert.match(dashboard, /row\.valuation_timestamp/);
  assert.match(dashboard, /row\.valuation_provider/);
  assert.match(dashboard, /row\.average_entry_price/);
  assert.match(dashboard, /row\.current_price/);
  assert.match(dashboard, /accountValuationMessage\(account\)/);
  assert.match(dashboard, /unavailable_position_count/);
  assert.match(dashboard, /formatAccountMoney\(row\.current_price\)/);
  assert.match(dashboard, /formatAccountPnl\(row\.unrealized_pnl\)/);
});

test("opening the paper view refreshes marked account values", () => {
  assert.match(
    dashboard,
    /\["overview", "workspace", "paper", "history"\]\.includes\(target\)/
  );
});

test("P/L tone classes never replace the textual sign or unavailable label", () => {
  assert.match(dashboard, /function moneyTone\(value\)/);
  assert.match(dashboard, /amount > 0 \? "positive" : amount < 0 \? "negative" : "zero"/);
  assert.match(dashboard, /function setAccountValue\(/);
  assert.match(dashboard, /element\.textContent = text/);
  assert.match(dashboard, /element\.classList\.add\(`value-\$\{resolvedTone\}`\)/);
  assert.ok(dashboard.includes("formatAccountPnl(account.total_unrealized_pnl)"));
  assert.ok(dashboard.includes("formatAccountPnl(account.total_realized_pnl)"));
  assert.ok(dashboard.includes("formatAccountPnl(account.total_pnl)"));
  assert.match(dashboard, /tone: \(row\) => moneyTone\(row\.unrealized_pnl\)/);
  assert.match(dashboard, /tone: \(row\) => moneyTone\(row\.realizedValue\)/);
  assert.match(dashboard, /tone: \(row\) => moneyTone\(row\.tradeValue\)/);
  assert.match(ui, /typeof column\.tone === "function"/);
  assert.match(ui, /td\.className = `value-\$\{tone\}`/);
});

test("account CSS styles positive, negative, zero, and unavailable values responsively", () => {
  for (const selector of [
    ".value-positive",
    ".value-negative",
    ".value-zero",
    ".value-unavailable",
    ".value-neutral",
    ".panel-heading-actions",
  ]) {
    assert.ok(css.includes(selector), `${selector} is missing from main.css`);
  }

  const mobileStart = css.indexOf("@media (max-width: 700px)");
  assert.ok(mobileStart >= 0, "mobile breakpoint is missing");
  const mobile = css.slice(mobileStart);
  assert.match(mobile, /\.account-summary\s*\{[\s\S]*?grid-template-columns: repeat\(2, minmax\(0, 1fr\)\)/);
  assert.match(mobile, /\.account-summary strong\s*\{[\s\S]*?overflow-wrap: anywhere/);
  assert.match(mobile, /white-space: normal/);
});
