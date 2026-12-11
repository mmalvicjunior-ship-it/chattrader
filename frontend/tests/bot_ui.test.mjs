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

test("bot start errors are displayed in both feedback areas", () => {
  const feedback = functionBody(dashboard, "function setBotFeedback", "function visibility");
  assert.ok(feedback.includes('setText("bot-feedback", message)'));
  assert.ok(feedback.includes('setText("overview-bot-feedback", message)'));

  const start = functionBody(dashboard, "async function handleBotStart", "async function handleBotStop");
  assert.ok(start.includes("catch (error)"));
  assert.ok(start.includes("setBotFeedback(error.message)"));
  assert.ok(index.includes('id="bot-feedback"'));
  assert.ok(index.includes('id="overview-bot-feedback"'));
});

test("closing or hiding the page never stops the backend bot worker", () => {
  const body = functionBody(dashboard, "function setupLiveLifecycle", "function setupEvents");
  assert.ok(body.includes('"pagehide"'));
  assert.ok(!body.includes("stopBot"), "pagehide must not stop the persistent backend bot");
  assert.ok(!body.includes("handleBotStop"), "pagehide must not stop the persistent backend bot");
});

test("self-correction activity is rendered and its reason is displayed", () => {
  assert.ok(ui.includes('"correction"'));
  assert.ok(dashboard.includes("correction_pause_candles_remaining"));
  assert.ok(dashboard.includes("session.last_correction_reason"));
});

test("bot status displays its last successful evaluation and strategy signal", () => {
  for (const id of ["bot-last-evaluated", "bot-last-signal", "bot-last-signal-detail"]) {
    assert.ok(index.includes(`id="${id}"`), `${id} is missing from the bot dashboard`);
    assert.ok(dashboard.includes(`"${id}"`), `${id} is not updated from bot status`);
  }
  assert.ok(dashboard.includes("session.last_evaluated_at"));
  assert.ok(dashboard.includes("session.last_signal"));
});
