import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const dashboard = await readFile(new URL("../src/pages/dashboard.js", import.meta.url), "utf8");
const ui = await readFile(new URL("../src/components/ui.js", import.meta.url), "utf8");
const index = await readFile(new URL("../index.html", import.meta.url), "utf8");

function functionBody(source, marker, nextMarker) {
  const start = source.indexOf(marker);
  const end = source.indexOf(nextMarker, start);
  assert.ok(start >= 0 && end > start, `${marker} was not found`);
  return source.slice(start, end);
}

test("manual trade and reset controls are disabled while bot is active", () => {
  const body = functionBody(dashboard, "function setBotControlsDisabled", "function renderBotStatus");
  for (const id of [
    "trade-symbol",
    "trade-side",
    "trade-quantity",
    "trade-price",
    "trade-submit",
    "account-reset",
  ]) {
    assert.ok(body.includes(`"${id}"`), `${id} is not managed by setBotControlsDisabled`);
  }
  assert.ok(body.includes('"Risk Limit Reached"'));
  assert.ok(index.includes('id="trade-submit"'));
});

test("status polling continues after a risk limit stop", () => {
  const body = functionBody(dashboard, "function scheduleBotPolling", "async function refreshBotStatus");
  assert.ok(body.includes('"Risk Limit Reached"'));
});

test("activity CSS classes use a fixed allow-list", () => {
  assert.ok(ui.includes("allowedTypes"));
  assert.ok(ui.includes('activityType = allowedTypes.has(rawType) ? rawType : "info"'));
  assert.ok(!ui.includes('bot-activity-${String(item.type'));
});
