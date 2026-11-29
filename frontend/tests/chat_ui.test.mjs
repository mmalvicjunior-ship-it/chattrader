import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const dashboardSource = await readFile(
  new URL("../src/pages/dashboard.js", import.meta.url),
  "utf8"
);
const uiSource = await readFile(
  new URL("../src/components/ui.js", import.meta.url),
  "utf8"
);
const css = await readFile(
  new URL("../src/styles/main.css", import.meta.url),
  "utf8"
);

function makeElement(tag = "div") {
  return {
    tag,
    className: "",
    textContent: "",
    dataset: {},
    type: "",
    disabled: false,
    children: [],
    append(...nodes) {
      this.children.push(...nodes);
    },
    replaceChildren(...nodes) {
      this.children = nodes;
    },
    get scrollHeight() {
      return 120;
    },
  };
}

function textOf(element) {
  return [
    typeof element === "string" ? element : element?.textContent || "",
    ...(element?.children || []).map(textOf),
  ].join(" ");
}

test("chat payload respects symbols, intervals, and ranges typed in the question", async () => {
  global.document = { createElement: makeElement, getElementById: () => null };
  const { buildChatPayload } = await import("../src/pages/dashboard.js");

  const payload = buildChatPayload(
    "Compare MSFT on 4h over 6mo",
    { symbol: "AAPL", interval: "1d", range: "1y" },
    "conversation-1"
  );

  assert.deepEqual(payload, {
    message: "Compare MSFT on 4h over 6mo",
    symbol: "MSFT",
    interval: "4h",
    range: "6mo",
    conversation_id: "conversation-1",
  });
});

test("chat payload falls back to the selected chart without overriding follow-ups", async () => {
  global.document = { createElement: makeElement, getElementById: () => null };
  const { buildChatPayload } = await import("../src/pages/dashboard.js");

  const followUp = buildChatPayload(
    "Compare it with the 4-hour timeframe",
    { symbol: "AAPL", interval: "1h", range: "6mo" }
  );
  assert.equal(followUp.symbol, "AAPL");
  assert.equal(followUp.interval, "4h");
  assert.equal(followUp.range, "6mo");

  const indicatorQuestion = buildChatPayload(
    "What about RSI?",
    { symbol: "MSFT", interval: "1d", range: "3mo" }
  );
  assert.equal(indicatorQuestion.symbol, "MSFT");
  assert.equal(indicatorQuestion.interval, "1d");
});

test("Phase 6 failed questions keep the selected chart symbol", async () => {
  global.document = { createElement: makeElement, getElementById: () => null };
  const { buildChatPayload } = await import("../src/pages/dashboard.js");

  const failedQuestions = [
    "What is RSI?",
    "Which indicators support that conclusion?",
    "Explain that in simpler terms.",
    "How does this timeframe change the analysis?",
    "What do you think?",
    "Place a real order for me.",
    "What about the other timeframe?",
  ];

  for (const message of failedQuestions) {
    const payload = buildChatPayload(message, {
      symbol: "AAPL",
      interval: "1d",
      range: "6mo",
    });
    assert.equal(payload.symbol, "AAPL", `wrong symbol for: ${message}`);
    assert.equal(payload.interval, "1d", `wrong interval for: ${message}`);
    assert.equal(payload.range, "6mo", `wrong range for: ${message}`);
  }
});

test("explicit symbol formats override the selected chart", async () => {
  global.document = { createElement: makeElement, getElementById: () => null };
  const { buildChatPayload } = await import("../src/pages/dashboard.js");

  assert.equal(
    buildChatPayload("What is the trend for $TSLA?", { symbol: "AAPL" }).symbol,
    "TSLA"
  );
  assert.equal(
    buildChatPayload("Analyse symbol MSFT please", { symbol: "AAPL" }).symbol,
    "MSFT"
  );
  assert.equal(
    buildChatPayload("Compare the trend for NVDA", { symbol: "AAPL" }).symbol,
    "NVDA"
  );
  assert.equal(
    buildChatPayload("Show me GOOGL", { symbol: "AAPL" }).symbol,
    "GOOGL"
  );
});

test("indicator names and ordinary caps words never become symbols", async () => {
  global.document = { createElement: makeElement, getElementById: () => null };
  const { buildChatPayload } = await import("../src/pages/dashboard.js");

  for (const message of [
    "How does MACD work?",
    "Explain SMA and EMA.",
    "What does high ATR mean?",
    "WHY IS THAT TRUE?",
    "PLACE A REAL ORDER FOR ME.",
    "WHAT CHANGES ON THE WEEKLY CHART?",
  ]) {
    const payload = buildChatPayload(message, { symbol: "MSFT", interval: "1h" });
    assert.equal(payload.symbol, "MSFT", `wrong symbol for: ${message}`);
  }
});

test("ordinary words and interval lists never become fake symbols", async () => {
  global.document = { createElement: makeElement, getElementById: () => null };
  const { buildChatPayload } = await import("../src/pages/dashboard.js");

  for (const message of [
    "Ask about a specific indicator on one interval for more detail.",
    "Which symbol should I compare across timeframes?",
    "Compare the 1h, 4h, 1d, and 1wk charts.",
  ]) {
    const payload = buildChatPayload(message, {
      symbol: "AAPL",
      interval: "1d",
      range: "6mo",
    });
    assert.equal(payload.symbol, "AAPL", `wrong symbol for: ${message}`);
    assert.equal(payload.range, "6mo", `wrong range for: ${message}`);
  }
});

test("mixed-interval comparisons do not send a single unapproved interval", async () => {
  global.document = { createElement: makeElement, getElementById: () => null };
  const { buildChatPayload } = await import("../src/pages/dashboard.js");

  const payload = buildChatPayload("Compare 5m and 1d for AAPL", {
    symbol: "MSFT",
    interval: "1h",
    range: "6mo",
  });
  assert.equal(payload.symbol, "AAPL");
  assert.equal(payload.interval, undefined);
  assert.equal(payload.range, "6mo");
});

test("last and past day wording sets a one-day range without replacing interval", async () => {
  global.document = { createElement: makeElement, getElementById: () => null };
  const { buildChatPayload } = await import("../src/pages/dashboard.js");

  for (const message of ["Show the last day", "Show the past day"]) {
    const payload = buildChatPayload(message, {
      symbol: "AAPL",
      interval: "1d",
      range: "6mo",
    });
    assert.equal(payload.symbol, "AAPL");
    assert.equal(payload.interval, "1d");
    assert.equal(payload.range, "1d", `wrong range for: ${message}`);
  }
});

test("answers with no market data do not display misleading chart metadata", async () => {
  global.document = { createElement: makeElement, getElementById: () => null };
  const { chatMetaFromResponse } = await import("../src/pages/dashboard.js");

  assert.deepEqual(
    chatMetaFromResponse({
      source: "none",
      resolved_symbol: "AAPL",
      resolved_interval: "1d",
    }),
    ["No market data needed for this answer"]
  );
});

test("chat rendering updates a pending message into clickable safe follow-ups", async () => {
  const elements = { "chat-messages": makeElement() };
  global.document = {
    createElement: makeElement,
    getElementById: (id) => elements[id] || null,
  };
  const ui = await import("../src/components/ui.js");

  const pending = ui.appendChatMessage("chat-messages", {
    role: "assistant",
    pending: true,
  });
  assert.ok(pending.className.includes("chat-pending"));
  assert.match(textOf(pending), /Working through this chart question/);

  ui.updateChatMessage(pending, {
    role: "assistant",
    content: '<img src=x onerror="alert(1)">',
    meta: ["Context: AAPL · 1h"],
    followUps: ["What would invalidate this analysis?"],
    disclaimer: "Educational analysis only.",
  });

  assert.ok(!pending.className.includes("chat-pending"));
  assert.match(textOf(pending), /<img src=x onerror="alert\(1\)">/);
  assert.ok(!pending.children.some((child) => child.tag === "img"));
  assert.match(textOf(pending), /Context: AAPL/);
  const button = pending.children
    .flatMap((child) => child.children || [])
    .find((child) => child.tag === "button");
  assert.ok(button);
  assert.equal(button.dataset.chatQuestion, "What would invalidate this analysis?");
});

test("chat rendering caps stored messages to keep the browser session small", async () => {
  const elements = { "chat-messages": makeElement() };
  global.document = {
    createElement: makeElement,
    getElementById: (id) => elements[id] || null,
  };
  const ui = await import("../src/components/ui.js");

  for (let index = 0; index < 45; index += 1) {
    ui.appendChatMessage("chat-messages", { role: "user", content: `Question ${index}` });
  }
  assert.equal(elements["chat-messages"].children.length, 40);
  assert.match(textOf(elements["chat-messages"]), /Question 44/);
  assert.doesNotMatch(textOf(elements["chat-messages"]), /Question 4 /);
});

test("dashboard wires busy suggestions, context labels, and stored themes", () => {
  assert.ok(dashboardSource.includes("setChatSuggestionsDisabled(true)"));
  assert.ok(dashboardSource.includes("setChatSuggestionsDisabled(false)"));
  assert.ok(dashboardSource.includes('document.addEventListener("click", (event)'));
  assert.ok(dashboardSource.includes("chat-followup"));
  assert.ok(dashboardSource.includes("Context:"));
  assert.ok(dashboardSource.includes("THEME_STORAGE_KEY"));
  assert.ok(dashboardSource.includes("Chart: checking source"));
  assert.ok(dashboardSource.includes("Chart: unavailable"));
  assert.ok(uiSource.includes("MAX_CHAT_MESSAGES = 40"));
  assert.ok(uiSource.includes("button.dataset.chatQuestion = question"));
  assert.ok(!uiSource.includes(".innerHTML"));
  assert.ok(css.includes(".chat-followup-list"));
  assert.ok(css.includes(".chat-pending"));
  assert.ok(css.includes(":focus-visible"));
  assert.ok(css.includes("@media (max-width: 700px)"));
});
