import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

const port = 9226;
const outputDir = path.resolve("QA-results/live-chart");
const apiBaseUrl = process.env.CHATTRADER_API_BASE_URL || "http://127.0.0.1:8000";
const frontendBaseUrl = process.env.CHATTRADER_FRONTEND_BASE_URL || "http://127.0.0.1:5173";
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
const consoleMessages = [];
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
  if (message.method === "Runtime.consoleAPICalled" && message.params.type === "error") {
    const text = message.params.args
      .map((arg) => arg.value || arg.description || "")
      .join(" ");
    consoleMessages.push(text);
  }
  if (message.method === "Log.entryAdded" && message.params.entry.level === "error") {
    consoleMessages.push(
      `${message.params.entry.text} ${message.params.entry.url || ""}`.trim()
    );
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

async function waitFor(expression, timeoutMs = 30000, label = expression) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await evaluate(expression)) return true;
    await wait(200);
  }
  throw new Error(`Timed out waiting for browser state: ${label}`);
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
await send("Page.addScriptToEvaluateOnNewDocument", {
  source: `window.CHART_APP_API_BASE_URL = ${JSON.stringify(apiBaseUrl)};`,
});

const health = await (await fetch(`${apiBaseUrl}/api/health`)).json();
assert.equal(health.status, "ok");

const providers = [
  {
    id: "deriv",
    name: "Deriv public market data",
    symbol: "R50",
    statusEndpoint: "/api/integrations/deriv",
    statusKey: "live_stream",
  },
  {
    id: "kraken",
    name: "Kraken public market data",
    symbol: "BTCUSD",
    statusEndpoint: "/api/providers/kraken",
    statusKey: "streaming",
  },
];

const viewports = [
  { label: "desktop", width: 1440, height: 1000, mobile: false },
  { label: "tablet", width: 834, height: 1112, mobile: false },
  { label: "mobile", width: 390, height: 844, mobile: true },
];

function selectControlsExpression(provider) {
  return `(() => {
    const select = document.getElementById("provider-select");
    select.value = ${JSON.stringify(provider.id)};
    document.getElementById("symbol-input").value = ${JSON.stringify(provider.symbol)};
    document.getElementById("interval-select").value = "1m";
    document.getElementById("range-select").value = "1d";
    select.dispatchEvent(new Event("change", { bubbles: true }));
    return true;
  })()`;
}

function backendStatusExpression(provider) {
  return `(async () => {
    const response = await fetch(${JSON.stringify(apiBaseUrl + provider.statusEndpoint)});
    const body = await response.json();
    return { provider: body.provider, live: body[${JSON.stringify(provider.statusKey)}] || {} };
  })()`;
}

async function openAndLoad(provider, suffix) {
  await send("Page.navigate", {
    url: `${frontendBaseUrl}/?phase5=${provider.id}-${suffix}-${Date.now()}#overview`,
  });
  await waitFor(
    `document.getElementById("load-button")
      && document.getElementById("data-status")?.textContent.trim() !== "Idle"
      && document.getElementById("data-status")?.textContent.trim() !== "Loading…"`,
    30000,
    `${provider.id} dashboard ready`
  );
  await evaluate(selectControlsExpression(provider));
  await waitFor(
    `document.getElementById("live-status-badge")?.textContent.trim() === "Live"`,
    60000,
    `${provider.id} live badge`
  );
  await waitFor(
    `(document.getElementById("data-note")?.textContent || "").includes(${JSON.stringify(`Validated ${provider.name} tick`)})`,
    20000,
    `${provider.id} validated tick note`
  );
}

async function checkProviderViewport(provider, item) {
  await setViewport(item.width, item.height, item.mobile);
  await openAndLoad(provider, item.label);

  const snapshot = await evaluate(`(async () => {
    const badge = document.getElementById("live-status-badge");
    const panel = document.getElementById("live-status");
    const source = document.getElementById("live-status-source");
    const updated = document.getElementById("live-status-updated");
    const detail = document.getElementById("live-status-detail");
    const note = document.getElementById("data-note");
    const backend = await ${backendStatusExpression(provider)};
    return {
      badge: badge?.textContent.trim(),
      badgeClass: badge?.className,
      state: panel?.dataset.state,
      source: source?.textContent.trim(),
      updated: updated?.textContent.trim(),
      detail: detail?.textContent.trim(),
      note: note?.textContent.trim(),
      price: document.getElementById("overview-price")?.textContent.trim(),
      chartSource: document.getElementById("data-source")?.textContent.trim(),
      overflow: document.documentElement.scrollWidth > window.innerWidth + 1,
      badgeVisible: Boolean(badge && badge.getBoundingClientRect().width > 0),
      backendProvider: backend.provider,
      backendLive: backend.live,
      apiBaseUrl: window.CHART_APP_API_BASE_URL,
    };
  })()`);

  assert.equal(snapshot.badge, "Live");
  assert.match(snapshot.badgeClass, /status-ok/);
  assert.equal(snapshot.state, "live");
  assert.ok(
    snapshot.source.includes(`${provider.name} · ${provider.symbol} · live tick`),
    `unexpected source: ${snapshot.source}`
  );
  assert.match(snapshot.updated, /^Latest tick:/);
  assert.match(snapshot.detail, /Validated public tick is updating the current candle/);
  assert.ok(snapshot.note.includes(`Validated ${provider.name} tick at`));
  assert.ok(snapshot.note.includes("indicators stay on completed historical candles"));
  assert.equal(snapshot.chartSource, `Chart: ${provider.name} (live tick)`);
  assert.equal(snapshot.overflow, false);
  assert.equal(snapshot.badgeVisible, true);
  assert.equal(snapshot.backendProvider, provider.name);
  assert.equal(snapshot.backendLive.active, true);
  assert.ok(
    snapshot.backendLive.last_tick_at || snapshot.backendLive.last_success_at,
    "backend has no verified live timestamp"
  );
  assert.equal(snapshot.apiBaseUrl, apiBaseUrl);

  await captureScreenshot(`phase5-${provider.id}-${item.label}.png`);
  return { provider: provider.id, viewport: item.label, ...snapshot };
}

async function checkLifecycle(provider) {
  await setViewport(1440, 1000, false);
  await openAndLoad(provider, "lifecycle");

  await evaluate(`document.querySelector('[data-view-target="paper"]').click()`);
  await waitFor(
    `document.getElementById("live-status-badge")?.textContent.trim() === "Historical"`,
    5000,
    `${provider.id} historical badge after exit`
  );
  const inactive = await evaluate(backendStatusExpression(provider));
  assert.equal(inactive.live.active, false);
  assert.equal(inactive.live.connections, 0);

  await evaluate(`document.querySelector('[data-view-target="overview"]').click()`);
  await waitFor(
    `document.getElementById("live-status-badge")?.textContent.trim() === "Live"`,
    60000,
    `${provider.id} live badge after return`
  );
  const resumed = await evaluate(`(async () => {
    const backend = await ${backendStatusExpression(provider)};
    return {
      live: backend.live,
      badge: document.getElementById("live-status-badge").textContent.trim(),
    };
  })()`);
  assert.equal(resumed.live.active, true);
  assert.equal(resumed.live.connections, 1);
  assert.equal(resumed.badge, "Live");
  return { inactive, resumed };
}

const results = [];
for (const provider of providers) {
  for (const item of viewports) {
    results.push(await checkProviderViewport(provider, item));
  }
}

const lifecycle = {};
for (const provider of providers) {
  lifecycle[provider.id] = await checkLifecycle(provider);
}

const filteredConsole = consoleMessages.filter(
  (message) => !/favicon\.ico|Failed to load resource.*404/i.test(message)
);
assert.deepEqual(problems, []);
assert.deepEqual(filteredConsole, []);

const report = {
  checkedAt: new Date().toISOString(),
  apiBaseUrl,
  frontendBaseUrl,
  results,
  lifecycle,
  problems,
  consoleMessages: filteredConsole,
};
await writeFile(
  path.join(outputDir, "phase5-providers-check.json"),
  JSON.stringify(report, null, 2)
);
console.log(
  JSON.stringify(
    {
      checkedAt: report.checkedAt,
      providers: providers.map((provider) => ({
        provider: provider.id,
        viewports: results
          .filter((result) => result.provider === provider.id)
          .map((result) => ({
            viewport: result.viewport,
            badge: result.badge,
            source: result.source,
            updated: result.updated,
            backendActive: result.backendLive.active,
            overflow: result.overflow,
          })),
        lifecycle: {
          inactiveConnections: lifecycle[provider.id].inactive.live.connections,
          resumedActive: lifecycle[provider.id].resumed.live.active,
        },
      })),
      problems: filteredConsole.length + problems.length,
    },
    null,
    2
  )
);
socket.close();
