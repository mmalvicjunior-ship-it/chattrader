import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

const port = 9225;
const outputDir = path.resolve("QA-results/connections-hub");
await mkdir(outputDir, { recursive: true });

let targets;
for (let attempt = 0; attempt < 40; attempt += 1) {
  try {
    targets = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
    break;
  } catch {
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
}
if (!targets) throw new Error("Chrome debugging endpoint did not start");

const page = targets.find((target) => target.type === "page");
if (!page) throw new Error("No Chrome page target found");

const socket = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((resolve, reject) => {
  socket.addEventListener("open", resolve, { once: true });
  socket.addEventListener("error", reject, { once: true });
});

let nextId = 1;
const pending = new Map();
const problems = [];
socket.addEventListener("message", (event) => {
  const message = JSON.parse(String(event.data));
  if (message.id && pending.has(message.id)) {
    const { resolve, reject } = pending.get(message.id);
    pending.delete(message.id);
    if (message.error) reject(new Error(message.error.message));
    else resolve(message.result);
  }
  if (message.method === "Runtime.exceptionThrown") {
    problems.push(`exception: ${message.params.exceptionDetails.text}`);
  }
  if (message.method === "Log.entryAdded" && message.params.entry.level === "error") {
    problems.push(`console: ${message.params.entry.text} ${message.params.entry.url || ""}`);
  }
});

function send(method, params = {}) {
  const id = nextId++;
  return new Promise((resolve, reject) => {
    pending.set(id, { resolve, reject });
    socket.send(JSON.stringify({ id, method, params }));
  });
}

async function evaluate(expression) {
  const result = await send("Runtime.evaluate", {
    expression,
    returnByValue: true,
    awaitPromise: true,
  });
  if (result.exceptionDetails) {
    throw new Error(result.exceptionDetails.text || "Runtime evaluation failed");
  }
  return result.result.value;
}

function wait(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function waitFor(expression, timeoutMs = 5000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await evaluate(expression)) return true;
    await wait(100);
  }
  throw new Error(`Timed out waiting for browser state: ${expression}`);
}

async function navigate(hash = "#connections", query = "connections") {
  await send("Page.navigate", {
    url: `http://127.0.0.1:5173/?${query}=${Date.now()}-${Math.random()}${hash}`,
  });
  await wait(1800);
}

async function setViewport(width, height, mobile) {
  await send("Emulation.setDeviceMetricsOverride", {
    width,
    height,
    deviceScaleFactor: 1,
    mobile,
  });
}

async function captureScreenshot(fileName) {
  await evaluate("window.scrollTo(0, 0)");
  await wait(250);
  const metrics = await send("Page.getLayoutMetrics");
  const size = metrics.cssContentSize;
  const result = await send("Page.captureScreenshot", {
    format: "png",
    captureBeyondViewport: true,
    clip: {
      x: 0,
      y: 0,
      width: Math.max(1, Math.min(size.width, 4000)),
      height: Math.max(1, Math.min(size.height, 6000)),
      scale: 1,
    },
  });
  await writeFile(path.join(outputDir, fileName), Buffer.from(result.data, "base64"));
}

await send("Runtime.enable");
await send("Log.enable");
await send("Page.enable");

// The QA runner can point at a clean backend on an alternate local port without
// changing application source. The default remains the documented port 8000.
const apiBaseUrl = process.env.CHATTRADER_API_BASE_URL || "http://127.0.0.1:8000";
await send("Page.addScriptToEvaluateOnNewDocument", {
  source: `window.CHART_APP_API_BASE_URL = ${JSON.stringify(apiBaseUrl)};`,
});

const cases = [
  { label: "desktop", width: 1440, height: 1000, mobile: false },
  { label: "tablet", width: 834, height: 1112, mobile: false },
  { label: "mobile", width: 390, height: 844, mobile: true },
];

const viewportResults = [];
for (const item of cases) {
  await setViewport(item.width, item.height, item.mobile);
  await navigate();
  const result = await evaluate(`(() => {
    const visible = [...document.querySelectorAll("[data-view]")].find((section) => !section.hidden);
    const button = document.getElementById("floating-start-trade");
    const rect = button.getBoundingClientRect();
    const nav = document.querySelector(".sidebar-nav").getBoundingClientRect();
    const cardTitles = [...document.querySelectorAll("#platform-grid .platform-card h3")].map((node) => node.textContent.trim());
    return {
      activeView: visible ? visible.dataset.view : null,
      cards: cardTitles.length,
      innerWidth: window.innerWidth,
      scrollWidth: document.documentElement.scrollWidth,
      overflow: document.documentElement.scrollWidth > window.innerWidth,
      gridColumns: getComputedStyle(document.getElementById("platform-grid")).gridTemplateColumns.split(" ").length,
      floatingCount: document.querySelectorAll("#floating-start-trade").length,
      floatingPosition: getComputedStyle(button).position,
      floatingRightGap: Math.round(window.innerWidth - rect.right),
      floatingBottomGap: Math.round(window.innerHeight - rect.bottom),
      floatingAboveNav: rect.bottom <= nav.top + 1,
      chartError: (document.getElementById("chart-error")?.textContent || "").trim(),
      resultCount: (document.getElementById("platform-result-count")?.textContent || "").trim(),
      cardTitles,
    };
  })()`);
  assert.equal(result.activeView, "connections");
  assert.equal(result.cards, 7);
  assert.equal(result.floatingCount, 1);
  assert.equal(result.overflow, false, `${item.label} has horizontal overflow`);
  assert.equal(result.chartError, "");
  assert.match(result.resultCount, /^7 of 7 platforms$/);
  await captureScreenshot(`connections-${item.label}.png`);
  viewportResults.push({ viewport: item.label, ...result });
}

await setViewport(1440, 1000, false);
await navigate();
const directory = await evaluate(`(() => {
  const cards = [...document.querySelectorAll("#platform-grid .platform-card")];
  const links = cards.flatMap((card) => [...card.querySelectorAll("a")]);
  const text = document.getElementById("view-connections").textContent;
  return {
    names: cards.map((card) => card.querySelector("h3").textContent.trim()),
    badges: cards.map((card) => card.querySelector(".platform-badge").textContent.trim()),
    statuses: cards.map((card) => card.dataset.platformId),
    linkCount: links.length,
    allLinksSecure: links.every((link) => link.href.startsWith("https://")),
    allLinksOpenNewTab: links.every((link) => link.target === "_blank" && link.rel.includes("noopener")),
    integrationNotes: cards.filter((card) => card.textContent.includes("Integration not yet available.")).length,
    fakeSuccess: /Connection successful|Connected successfully|Connect now|You are connected/i.test(text),
    supportedNote: document.getElementById("platform-supported-count").textContent.trim(),
    emptyHidden: document.getElementById("platform-empty").hidden,
  };
})()`);
assert.deepEqual(directory.names, [
  "cTrader",
  "Deriv",
  "Interactive Brokers",
  "MetaTrader 4",
  "MetaTrader 5",
  "OANDA",
  "TradingView",
]);
assert.equal(directory.badges.filter((badge) => badge === "Supported").length, 1);
assert.equal(directory.linkCount, 14);
assert.equal(directory.allLinksSecure, true);
assert.equal(directory.allLinksOpenNewTab, true);
assert.equal(directory.integrationNotes, 6);
assert.equal(directory.fakeSuccess, false);
assert.equal(directory.emptyHidden, true);
assert.match(directory.supportedNote, /^1 live Chattrader integration\(s\) implemented\.$/);

await evaluate(`(() => {
  const input = document.getElementById("platform-search");
  input.value = "ctrader";
  input.dispatchEvent(new Event("input", { bubbles: true }));
})()`);
const searchResult = await evaluate(`[...document.querySelectorAll("#platform-grid h3")].map((node) => node.textContent.trim())`);
assert.deepEqual(searchResult, ["cTrader"]);

await evaluate(`(() => {
  document.getElementById("platform-empty-reset").click();
  document.querySelector('[data-market-filter="Stocks"]').click();
})()`);
const stocksResult = await evaluate(`[...document.querySelectorAll("#platform-grid h3")].map((node) => node.textContent.trim())`);
assert.deepEqual(stocksResult, ["Interactive Brokers", "MetaTrader 5", "TradingView"]);

await evaluate(`(() => {
  document.getElementById("platform-empty-reset").click();
  const select = document.getElementById("platform-status-filter");
  select.value = "Planned";
  select.dispatchEvent(new Event("change", { bubbles: true }));
})()`);
const plannedResult = await evaluate(`[...document.querySelectorAll("#platform-grid h3")].map((node) => node.textContent.trim())`);
assert.deepEqual(plannedResult, ["cTrader", "OANDA"]);

await evaluate(`(() => {
  document.getElementById("platform-empty-reset").click();
  const select = document.getElementById("platform-demo-filter");
  select.value = "no";
  select.dispatchEvent(new Event("change", { bubbles: true }));
})()`);
const noDemoResult = await evaluate(`[...document.querySelectorAll("#platform-grid h3")].map((node) => node.textContent.trim())`);
assert.deepEqual(noDemoResult, ["TradingView"]);

await evaluate(`(() => {
  document.getElementById("platform-empty-reset").click();
  const select = document.getElementById("platform-sort");
  select.value = "readiness";
  select.dispatchEvent(new Event("change", { bubbles: true }));
})()`);
const readinessResult = await evaluate(`[...document.querySelectorAll("#platform-grid h3")].map((node) => node.textContent.trim())`);
assert.deepEqual(readinessResult.slice(0, 3), ["Deriv", "cTrader", "OANDA"]);

await evaluate(`document.querySelector('#platform-grid [data-platform-id="ctrader"]').click()`);
await wait(700);
const details = await evaluate(`(() => {
  const dialog = document.getElementById("platform-dialog");
  const body = document.getElementById("platform-details");
  const links = [...body.querySelectorAll("a")];
  return {
    open: dialog.open,
    title: document.getElementById("platform-dialog-title")?.textContent.trim() || "",
    sections: [...body.querySelectorAll(".detail-section h3")].map((node) => node.textContent.trim()),
    integrationNote: body.textContent.includes("Integration not yet available."),
    apiNote: body.textContent.includes("API availability does not mean Chattrader support."),
    statusBadge: document.getElementById("provider-ctrader-connection-badge")?.textContent.trim() || "",
    connectionType: document.getElementById("provider-ctrader-connection-type")?.textContent.trim() || "",
    testButtonDisabled: document.getElementById("provider-ctrader-test-button")?.disabled,
    testButtonLabel: document.getElementById("provider-ctrader-test-button")?.textContent.trim() || "",
    freshness: document.getElementById("provider-ctrader-freshness")?.textContent.trim() || "",
    links: links.map((link) => ({ text: link.textContent.trim(), href: link.href })),
  };
})()`);
assert.equal(details.open, true);
assert.equal(details.title, "cTrader");
assert.equal(details.integrationNote, true);
assert.equal(details.apiNote, true);
assert.ok(details.sections.includes("Integration methods"));
assert.ok(details.sections.includes("Official API availability"));
assert.ok(details.sections.includes("What Chattrader could potentially retrieve"));
assert.ok(details.links.some((link) => link.href === "https://ctrader.com/"));
assert.ok(details.links.some((link) => link.href === "https://help.ctrader.com/open-api/"));
assert.equal(details.statusBadge, "Requires credentials");
assert.equal(details.connectionType, "authenticated_websocket");
assert.equal(details.testButtonDisabled, true);
assert.equal(details.testButtonLabel, "Test unavailable");
assert.equal(details.freshness, "Not available");
await captureScreenshot("connections-details-desktop.png");

await evaluate(`document.getElementById("platform-dialog-close").click()`);
assert.equal(await evaluate(`document.getElementById("platform-dialog").open`), false);

await evaluate(`document.querySelector('[data-platform-id="deriv"]').click()`);
await wait(700);
const derivBeforeTest = await evaluate(`(() => {
  const body = document.getElementById("platform-details");
  return {
    open: document.getElementById("platform-dialog").open,
    title: document.getElementById("platform-dialog-title").textContent.trim(),
    sections: [...body.querySelectorAll(".detail-section h3")].map((node) => node.textContent.trim()),
    hasStatusBadge: Boolean(document.getElementById("deriv-connection-badge")),
    hasTestButton: Boolean(document.getElementById("deriv-test-button")),
    unimplementedNote: body.textContent.includes("Integration not yet available."),
    readOnlyBanner: body.textContent.includes("Read-only market data is implemented; trading is not."),
  };
})()`);
assert.equal(derivBeforeTest.open, true);
assert.equal(derivBeforeTest.title, "Deriv");
assert.equal(derivBeforeTest.unimplementedNote, false);
assert.equal(derivBeforeTest.hasStatusBadge, true);
assert.equal(derivBeforeTest.hasTestButton, true);
assert.equal(derivBeforeTest.readOnlyBanner, true);
assert.ok(derivBeforeTest.sections.includes("Live integration status"));
assert.ok(derivBeforeTest.sections.includes("Compatibility limitations"));

await evaluate(`document.getElementById("deriv-test-button").click()`);
await waitFor(`(() => {
  const feedback = document.getElementById("deriv-test-feedback");
  const button = document.getElementById("deriv-test-button");
  return Boolean(feedback && button && feedback.textContent.includes("Verified with a real public market-data request") && !button.disabled && button.textContent === "Test connection");
})()`, 25000);

const deriv = await evaluate(`(() => {
  const body = document.getElementById("platform-details");
  const dialog = document.getElementById("platform-dialog");
  const button = document.getElementById("deriv-test-button");
  const links = [...body.querySelectorAll("a")];
  return {
    badge: document.getElementById("deriv-connection-badge").textContent.trim(),
    detail: document.getElementById("deriv-connection-detail").textContent.trim(),
    lastSuccess: document.getElementById("deriv-last-success").textContent.trim(),
    lastData: document.getElementById("deriv-last-data").textContent.trim(),
    successCount: Number(document.getElementById("deriv-success-count").textContent.trim()),
    markets: document.getElementById("deriv-markets").textContent.trim(),
    timeframes: document.getElementById("deriv-timeframes").textContent.trim(),
    lastError: document.getElementById("deriv-last-error").textContent.trim(),
    provider: document.getElementById("deriv-provider").textContent.trim(),
    readiness: document.getElementById("deriv-readiness").textContent.trim(),
    capabilities: document.getElementById("deriv-capabilities").textContent.trim(),
    connectionType: document.getElementById("deriv-connection-type").textContent.trim(),
    dataMode: document.getElementById("deriv-data-mode").textContent.trim(),
    freshness: document.getElementById("deriv-freshness").textContent.trim(),
    feedback: document.getElementById("deriv-test-feedback").textContent.trim(),
    buttonDisabled: button.disabled,
    buttonLabel: button.textContent.trim(),
    apiNote: body.textContent.includes("API availability does not mean Chattrader support."),
    fakeSuccess: /Connect broker|Real money|You are connected/i.test(body.textContent),
    docsLink: links.some((link) => link.href === "https://developers.deriv.com/docs/data/ticks-history/"),
    overflow: document.documentElement.scrollWidth > window.innerWidth || dialog.scrollWidth > dialog.clientWidth + 1,
  };
})()`);
assert.equal(deriv.badge, "Connected (verified)");
assert.match(deriv.detail, /Verified against the free public WebSocket market-data endpoint/);
assert.notEqual(deriv.lastSuccess, "Not yet verified");
assert.match(deriv.lastSuccess, /UTC$/);
assert.match(deriv.lastData, /^R_50 · \d+ candles$/);
assert.ok(deriv.successCount >= 1);
assert.ok(deriv.markets.includes("Synthetic indices") && deriv.markets.includes("Crypto/CFD"));
assert.ok(deriv.timeframes.includes("1m") && deriv.timeframes.includes("1mo"));
assert.equal(deriv.lastError, "None");
assert.equal(deriv.provider, "Deriv public market data");
assert.equal(deriv.readiness, "Supported");
assert.match(deriv.capabilities, /Historical candles/);
assert.match(deriv.capabilities, /Live ticks enabled in charts/);
assert.match(deriv.capabilities, /Order placement disabled/);
assert.equal(deriv.connectionType, "public_websocket");
assert.equal(deriv.dataMode, "Historical snapshots + live tick updates");
assert.notEqual(deriv.freshness, "Not available");
assert.match(deriv.feedback, /^Verified with a real public market-data request/);
assert.equal(deriv.buttonDisabled, false);
assert.equal(deriv.buttonLabel, "Test connection");
assert.equal(deriv.apiNote, false);
assert.equal(deriv.fakeSuccess, false);
assert.equal(deriv.docsLink, true);
assert.equal(deriv.overflow, false, "Deriv details have horizontal overflow");
await captureScreenshot("connections-deriv-status-desktop.png");

await evaluate(`document.getElementById("platform-dialog-close").click()`);
assert.equal(await evaluate(`document.getElementById("platform-dialog").open`), false);

await evaluate(`(() => {
  document.getElementById("platform-empty-reset").click();
  document.querySelectorAll("#platform-grid img").forEach((img) => { img.loading = "eager"; });
})()`);
await wait(600);
const logos = await evaluate(`[...document.querySelectorAll("#platform-grid img")].map((img) => ({
  src: img.getAttribute("src"),
  loaded: img.complete && img.naturalWidth > 0,
  width: img.naturalWidth,
}))`);
assert.equal(logos.length, 7);
assert.ok(logos.every((logo) => logo.loaded), "one or more official platform marks did not load");

await navigate("", "default-view");
const defaultView = await evaluate(`(() => {
  const visible = [...document.querySelectorAll("[data-view]")].find((section) => !section.hidden);
  return visible ? visible.dataset.view : null;
})()`);
assert.equal(defaultView, "overview");

await evaluate(`document.getElementById("floating-start-trade").click()`);
await wait(300);
const floatingClick = await evaluate(`(() => {
  const visible = [...document.querySelectorAll("[data-view]")].find((section) => !section.hidden);
  const start = document.getElementById("workspace-start");
  return {
    activeView: visible ? visible.dataset.view : null,
    disabled: start.disabled,
    label: (start.textContent || "").replace(/\\s+/g, " ").trim(),
  };
})()`);
assert.equal(floatingClick.activeView, "workspace");
assert.equal(floatingClick.disabled, true);
assert.equal(floatingClick.label, "Start Trade · Demo integration pending");

assert.deepEqual(problems, []);
console.log(JSON.stringify({ viewportResults }, null, 2));
console.log(JSON.stringify({ directory, searchResult, stocksResult, plannedResult, noDemoResult, readinessResult, details: { title: details.title, sections: details.sections }, derivBeforeTest, deriv, logos, defaultView, floatingClick, problems }, null, 2));
console.log("connections-hub browser checks passed");
socket.close();
