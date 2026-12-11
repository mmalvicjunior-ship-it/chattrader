import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const dashboard = await readFile(new URL("../src/pages/dashboard.js", import.meta.url), "utf8");
const uiSource = await readFile(new URL("../src/components/ui.js", import.meta.url), "utf8");
const index = await readFile(new URL("../index.html", import.meta.url), "utf8");
const css = await readFile(new URL("../src/styles/main.css", import.meta.url), "utf8");

function makeElement() {
  return {
    className: "",
    textContent: "",
    children: [],
    append(...nodes) {
      this.children.push(...nodes);
    },
    replaceChildren(...nodes) {
      this.children = nodes;
    },
  };
}

function textOf(element) {
  return [
    typeof element === "string" ? element : element?.textContent || "",
    ...(element?.children || []).map(textOf),
  ].join(" ");
}

test("source display IDs exist in the dashboard markup", () => {
  for (const id of [
    "provider-select",
    "data-source",
    "data-source-detail",
    "bot-source",
    "bot-source-detail",
    "bot-source-label",
    "bot-provider",
    "bot-candle-state",
    "account-source",
  ]) {
    assert.ok(index.includes(`id="${id}"`), `${id} is missing from index.html`);
    assert.ok(dashboard.includes(`"${id}"`), `${id} is not rendered by dashboard.js`);
  }
});

test("dashboard labels live, demo, fallback, and unavailable sources safely", () => {
  assert.ok(dashboard.includes("Public market data (Yahoo Finance)"));
  assert.ok(dashboard.includes("Deriv public market data"));
  assert.ok(dashboard.includes("Demo/simulated data (provider fallback)"));
  assert.ok(dashboard.includes("Data unavailable"));
  assert.ok(dashboard.includes("values may be delayed"));
  assert.ok(dashboard.includes("Deriv candles have no volume"));
  assert.ok(dashboard.includes("Kraken public market data"));
  assert.ok(dashboard.includes("Stale historical data"));
  assert.ok(dashboard.includes("The latest historical candle is stale"));
  assert.ok(dashboard.includes("Kraken supplies volume"));
  assert.ok(dashboard.includes("provider-select"));
  assert.ok(dashboard.includes("api.getProviderDirectory()"));
  assert.ok(dashboard.includes("state.providerDirectory"));
  assert.ok(!dashboard.includes("Validated Deriv tick at"));
  assert.ok(!dashboard.includes("Public data unavailable · demo fallback"));
  assert.ok(!/guaranteed real[- ]time/i.test(dashboard));
  assert.ok(!dashboard.includes("innerHTML"));
});

test("provider selector defaults to Deriv and offers Kraken opt-in", () => {
  const selector = index.match(/<select id="provider-select">([\s\S]*?)<\/select>/);
  assert.ok(selector, "provider selector is missing from index.html");
  assert.match(selector[1], /<option value="deriv" selected>/);
  assert.match(selector[1], /<option value="kraken">/);
  assert.ok(index.includes("Deriv is the default; Kraken supports curated crypto pairs."));
  assert.ok(dashboard.includes('provider: provider ? provider.value : "deriv"'));
  assert.ok(dashboard.includes("applyProviderChange(event.target.value)"));
  assert.ok(dashboard.includes("loadProviderDirectory"));
});

test("timeframe selector offers the backend-supported 4h aggregation", () => {
  const selector = index.match(/<select id="interval-select">([\s\S]*?)<\/select>/);
  assert.ok(selector, "interval selector is missing from index.html");
  const values = [...selector[1].matchAll(/<option value="([^"]+)"/g)].map(
    (match) => match[1]
  );
  assert.ok(values.includes("4h"), "4h option is missing");
  assert.ok(values.indexOf("4h") > values.indexOf("1h"));
  assert.ok(values.indexOf("4h") < values.indexOf("1d"));
  assert.ok(dashboard.includes('"4h"'), "dashboard does not map a 4h question interval");
});

test("all statically referenced DOM IDs are present in index.html", () => {
  const helperPattern = /(?:setText|setBadge|setSourceBadge|renderList|renderTable|renderBotActivity|renderPatternCards|renderExplanationCards|appendChatMessage)\("([a-z][a-z0-9-]*)"/g;
  const lookupPattern = /getElementById\("([a-z][a-z0-9-]*)"\)/g;
  const ids = new Set([
    ...[...dashboard.matchAll(helperPattern)].map((match) => match[1]),
    ...[...dashboard.matchAll(lookupPattern)].map((match) => match[1]),
  ]);
  assert.ok(ids.size > 30, "DOM ID extraction did not find the expected helpers");
  for (const id of ids) {
    assert.ok(index.includes(`id="${id}"`), `${id} is referenced but missing from index.html`);
  }
});

test("activity rendering supports source events and shows provider failures", async () => {
  const elements = { "bot-activity": makeElement() };
  global.document = {
    createElement: makeElement,
    getElementById: (id) => elements[id] || null,
  };
  const ui = await import("../src/components/ui.js");

  ui.renderBotActivity("bot-activity", [
    {
      id: 1,
      time: "2026-11-27T12:00:00Z",
      type: "source",
      message: "Unexpected market-data source change: live -> demo.",
      source: "demo",
      provider_status: "fallback",
      provider_error: "Provider rate limit (HTTP 429).",
      reasons: [],
    },
  ]);

  const article = elements["bot-activity"].children[0];
  assert.ok(article.className.includes("bot-activity-source"));
  const rendered = textOf(article);
  assert.ok(rendered.includes("Demo fallback"));
  assert.ok(rendered.includes("Provider failure: Provider rate limit (HTTP 429)."));
});

test("source badge classes are allow-listed and theme aware", async () => {
  assert.ok(uiSource.includes('SOURCE_KINDS = new Set(["live", "demo", "unavailable"])'));
  assert.ok(css.includes(".source-live"));
  assert.ok(css.includes(".source-demo"));
  assert.ok(css.includes(".source-unavailable"));
  assert.ok(css.includes('data-theme="light"'));
  assert.ok(css.includes("@media (max-width: 700px)"));
  assert.ok(css.includes(".source-badge"));
});
