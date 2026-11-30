import assert from "node:assert/strict";
import { mkdir, readFile, stat, writeFile } from "node:fs/promises";
import path from "node:path";

const apiBaseUrl = process.env.CHATTRADER_API_BASE_URL || "http://127.0.0.1:8000";
const frontendBaseUrl = process.env.CHATTRADER_FRONTEND_BASE_URL || "http://127.0.0.1:5173";
const debugPort = 9226;
const outputDir = path.resolve("QA-results/live-chart/phase5-final");
await mkdir(outputDir, { recursive: true });

const targets = await (await fetch(`http://127.0.0.1:${debugPort}/json/list`)).json();
const page = targets.find((target) => target.type === "page");
assert.ok(page, "No Chrome page target found");
const socket = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((resolve, reject) => {
  socket.addEventListener("open", resolve, { once: true });
  socket.addEventListener("error", reject, { once: true });
});

let nextId = 1;
const pending = new Map();
const consoleMessages = [];
const problems = [];
const webSocketEvents = [];
const apiResponses = [];
const checks = [];

socket.addEventListener("message", (event) => {
  const message = JSON.parse(String(event.data));
  if (message.id && pending.has(message.id)) {
    const { resolve, reject } = pending.get(message.id);
    pending.delete(message.id);
    if (message.error) reject(new Error(message.error.message));
    else resolve(message.result);
    return;
  }
  if (message.method === "Runtime.exceptionThrown") {
    problems.push(`exception: ${message.params.exceptionDetails.text}`);
  }
  if (message.method === "Runtime.consoleAPICalled" && message.params.type === "error") {
    consoleMessages.push(
      message.params.args.map((arg) => arg.value || arg.description || "").join(" ")
    );
  }
  if (message.method === "Log.entryAdded" && message.params.entry.level === "error") {
    consoleMessages.push(
      `${message.params.entry.text} ${message.params.entry.url || ""}`.trim()
    );
  }
  if (message.method === "Network.webSocketCreated") {
    webSocketEvents.push({
      type: "created",
      at: new Date().toISOString(),
      url: message.params.url,
    });
  }
  if (message.method === "Network.webSocketFrameReceived") {
    const payload = message.params.response?.payloadData || "";
    if (/"tick"|"trade"/i.test(payload)) {
      let parsed = null;
      try {
        parsed = JSON.parse(payload);
      } catch {
        parsed = null;
      }
      webSocketEvents.push({
        type: "frame",
        at: new Date().toISOString(),
        url: message.params.url || "",
        provider: parsed?.provider || null,
        symbol: parsed?.symbol || null,
        quote: parsed?.quote ?? null,
        tradeId: parsed?.trade_id ?? null,
        sample: payload.slice(0, 300),
      });
      if (webSocketEvents.length > 200) webSocketEvents.splice(0, 100);
    }
  }
  if (
    message.method === "Network.responseReceived" &&
    /\/api\/(market|analysis|live|integrations|providers)/.test(
      message.params.response.url
    )
  ) {
    apiResponses.push({
      at: new Date().toISOString(),
      url: message.params.response.url,
      status: message.params.response.status,
    });
    if (apiResponses.length > 200) apiResponses.splice(0, 100);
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
    throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text);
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
  await wait(300);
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
  return { fileName, width: size.width, height: size.height };
}

async function backend(provider) {
  const endpoint =
    provider === "deriv" ? "/api/integrations/deriv" : "/api/providers/kraken";
  const body = await (await fetch(apiBaseUrl + endpoint)).json();
  return { provider: body.provider, live: provider === "deriv" ? body.live_stream : body.streaming };
}

async function waitForBackendLive(provider, timeoutMs = 60000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const status = await backend(provider);
    if (
      status.live.active === true &&
      status.live.status === "live" &&
      Number(status.live.connections) >= 1
    ) {
      return status;
    }
    await wait(500);
  }
  throw new Error(`Backend ${provider} stream did not become live`);
}

async function waitForBackendInactive(provider, timeoutMs = 10000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const status = await backend(provider);
    if (status.live.active === false && Number(status.live.connections) === 0) return status;
    await wait(250);
  }
  throw new Error(`Backend ${provider} stream did not close`);
}

function check(name, passed, detail) {
  const entry = { name, passed: Boolean(passed), detail };
  checks.push(entry);
  return entry.passed;
}

function countFrames(provider) {
  return webSocketEvents.filter(
    (event) =>
      event.type === "frame" &&
      new RegExp(provider, "i").test(`${event.provider || ""} ${event.sample || ""}`)
  ).length;
}

async function openApp(suffix, hash = "overview") {
  const url = `${frontendBaseUrl}/?phase5final=${suffix}-${Date.now()}#${hash}`;
  await send("Page.navigate", { url });
  await waitFor(
    `document.getElementById("load-button")
      && document.getElementById("provider-select")
      && !/checking backend/i.test(document.getElementById("backend-status")?.textContent || "Checking backend…")`,
    30000,
    "dashboard ready with navigation wired"
  );
  const token = `phase5-final-${suffix}-${Date.now()}`;
  await evaluate(`window.__phase5FinalToken = ${JSON.stringify(token)}; true`);
  return token;
}

async function clickMarketsViaUi() {
  await evaluate(
    `document.querySelector('button[data-view-target="markets"]')?.click() || true`
  );
  await waitFor(
    '!document.getElementById("view-markets")?.hidden',
    5000,
    "Markets view visible after Adjust market click"
  );
}

async function goMarketsViaUi() {
  await evaluate(
    `document.querySelector('.nav-item[data-view-target="markets"]')?.click() || true`
  );
  await waitFor(
    '!document.getElementById("view-markets")?.hidden',
    5000,
    "Markets nav view visible"
  );
}

async function goChartViaUi() {
  await evaluate(
    `document.querySelector('button[data-view-target="charts"]')?.click() || true`
  );
  await waitFor(
    '!document.querySelector(\'[data-view="charts"]\')?.hidden',
    5000,
    "Charts view visible after Open chart click"
  );
}

async function goPaperViaUi() {
  await evaluate(
    `document.querySelector('.nav-item[data-view-target="paper"]')?.click() || true`
  );
  await waitFor(
    '!document.querySelector(\'[data-view="paper"]\')?.hidden',
    5000,
    "Paper view visible"
  );
}

async function setControls({ provider, symbol, interval = "1m", range = "1d" }) {
  const changed = await evaluate(`(() => {
    const setValue = (id, value) => {
      const element = document.getElementById(id);
      if (!element) return false;
      element.value = value;
      element.dispatchEvent(new Event("change", { bubbles: true }));
      return true;
    };
    setValue("symbol-input", ${JSON.stringify(symbol)});
    setValue("interval-select", ${JSON.stringify(interval)});
    setValue("range-select", ${JSON.stringify(range)});
    const select = document.getElementById("provider-select");
    const changed = select.value !== ${JSON.stringify(provider)};
    if (changed) {
      select.value = ${JSON.stringify(provider)};
      select.dispatchEvent(new Event("change", { bubbles: true }));
    } else {
      document.getElementById("load-button").click();
    }
    return changed;
  })()`);
  await waitFor(
    `(() => {
      const status = document.getElementById("data-status")?.textContent.trim() || "";
      return status !== "Idle" && status !== "Loading…" && !/loading/i.test(status);
    })()`,
    30000,
    `market load for ${provider}/${symbol}`
  );
  return changed;
}

async function domSnapshot() {
  return evaluate(`(() => {
    const badge = document.getElementById("live-status-badge");
    const select = document.getElementById("provider-select");
    const rect = select?.getBoundingClientRect();
    const style = select ? getComputedStyle(select) : null;
    const markets = document.getElementById("view-markets");
    const charts = document.querySelector('[data-view="charts"]');
    return {
      badge: badge?.textContent.trim(),
      badgeClass: badge?.className,
      state: document.getElementById("live-status")?.dataset.state,
      source: document.getElementById("live-status-source")?.textContent.trim(),
      updated: document.getElementById("live-status-updated")?.textContent.trim(),
      detail: document.getElementById("live-status-detail")?.textContent.trim(),
      note: (document.getElementById("data-note")?.textContent || "").trim(),
      price: document.getElementById("overview-price")?.textContent.trim(),
      chartSource: document.getElementById("data-source")?.textContent.trim(),
      dataStatus: document.getElementById("data-status")?.textContent.trim(),
      provider: select?.value,
      providerText: select?.selectedOptions?.[0]?.textContent.trim(),
      providerOptions: select ? [...select.options].map((o) => ({ value: o.value, text: o.textContent.trim() })) : [],
      symbol: document.getElementById("symbol-input")?.value.trim(),
      interval: document.getElementById("interval-select")?.value,
      range: document.getElementById("range-select")?.value,
      marketsVisible: Boolean(markets && !markets.hidden),
      chartsVisible: Boolean(charts && !charts.hidden),
      overflow: document.documentElement.scrollWidth > window.innerWidth + 1,
      selectVisible: Boolean(select && rect && rect.width > 0 && rect.height > 0 && style?.display !== "none" && style?.visibility !== "hidden"),
      selectRect: rect ? { x: rect.x, y: rect.y, width: rect.width, height: rect.height } : null,
      hint: document.querySelector("#view-markets .panel-heading .fine-print")?.textContent.trim(),
      token: window.__phase5FinalToken || null,
    };
  })()`);
}

async function waitForLive(provider, timeoutMs = 60000) {
  await waitFor(
    'document.getElementById("live-status-badge")?.textContent.trim() === "Live"',
    timeoutMs,
    `${provider} Live badge`
  );
  return waitForBackendLive(provider, timeoutMs);
}

const evidence = {
  startedAt: new Date().toISOString(),
  apiBaseUrl,
  frontendBaseUrl,
  viewports: [
    { label: "desktop", width: 1440, height: 1000, mobile: false },
    { label: "tablet", width: 834, height: 1112, mobile: false },
    { label: "mobile", width: 390, height: 844, mobile: true },
  ],
  selectorChecks: [],
  screenshots: [],
  switching: {},
  lifecycle: {},
  priceDiscrepancy: {},
  unsupported: {},
  checks,
  consoleMessages,
  problems,
  webSocketEvents,
  apiResponses,
};

let fatal = null;
try {
  await send("Runtime.enable");
  await send("Log.enable");
  await send("Page.enable");
  await send("Network.enable");
  await send("Page.addScriptToEvaluateOnNewDocument", {
    source: `window.CHART_APP_API_BASE_URL = ${JSON.stringify(apiBaseUrl)};`,
  });

  const health = await (await fetch(`${apiBaseUrl}/api/health`)).json();
  check("backend health ok", health.status === "ok", health);

  // Provider selector at all three viewports, reached through the real UI.
  for (const viewport of evidence.viewports) {
    await setViewport(viewport.width, viewport.height, viewport.mobile);
    await openApp(`selector-${viewport.label}`);
    await clickMarketsViaUi();

    await setControls({ provider: "deriv", symbol: "R50" });
    const derivSnapshot = await domSnapshot();
    const derivShot = await captureScreenshot(`markets-deriv-${viewport.label}.png`);
    evidence.screenshots.push(derivShot);

    await setControls({ provider: "kraken", symbol: "BTCUSD" });
    const krakenSnapshot = await domSnapshot();
    const krakenShot = await captureScreenshot(`markets-kraken-${viewport.label}.png`);
    evidence.screenshots.push(krakenShot);

    const entry = { viewport, derivSnapshot, krakenSnapshot };
    evidence.selectorChecks.push(entry);
    check(`${viewport.label}: Adjust market opened Markets view`, derivSnapshot.marketsVisible === true, derivSnapshot.marketsVisible);
    check(`${viewport.label}: provider selector visible (Deriv)`, derivSnapshot.selectVisible === true, derivSnapshot.selectRect);
    check(`${viewport.label}: provider selector visible (Kraken)`, krakenSnapshot.selectVisible === true, krakenSnapshot.selectRect);
    check(`${viewport.label}: Deriv and Kraken options present`, JSON.stringify(derivSnapshot.providerOptions) === JSON.stringify(krakenSnapshot.providerOptions) && derivSnapshot.providerOptions.length >= 2, derivSnapshot.providerOptions);
    check(`${viewport.label}: Deriv selected and indicated`, derivSnapshot.provider === "deriv" && /deriv/i.test(derivSnapshot.providerText || ""), { value: derivSnapshot.provider, text: derivSnapshot.providerText });
    check(`${viewport.label}: Kraken selected and indicated`, krakenSnapshot.provider === "kraken" && /kraken/i.test(krakenSnapshot.providerText || ""), { value: krakenSnapshot.provider, text: krakenSnapshot.providerText });
    check(`${viewport.label}: provider hint discloses defaults/curated pairs`, /Deriv is the default/i.test(derivSnapshot.hint || "") && /Kraken supports curated crypto pairs/i.test(derivSnapshot.hint || ""), derivSnapshot.hint);
    check(`${viewport.label}: no horizontal overflow on Markets view`, derivSnapshot.overflow === false && krakenSnapshot.overflow === false, { deriv: derivSnapshot.overflow, kraken: krakenSnapshot.overflow });
    check(`${viewport.label}: Deriv source label matches selection`, /deriv/i.test(derivSnapshot.chartSource || ""), derivSnapshot.chartSource);
    check(`${viewport.label}: Kraken source label matches selection`, /kraken/i.test(krakenSnapshot.chartSource || ""), krakenSnapshot.chartSource);
    check(`${viewport.label}: selector touch target at least 28px`, Number(derivSnapshot.selectRect?.height) >= 28, derivSnapshot.selectRect?.height);
  }

  // Unsupported explicit Kraken combinations must be rejected honestly.
  const unsupportedCases = [
    { key: "unsupportedSymbol", params: { provider: "kraken", symbol: "AAPL", interval: "1m", range: "1d" }, expect: /curated symbols/i },
    { key: "unsupportedInterval", params: { provider: "kraken", symbol: "BTCUSD", interval: "1mo", range: "1d" }, expect: /calendar-month/i },
  ];
  for (const item of unsupportedCases) {
    const response = await fetch(`${apiBaseUrl}/api/market/data?${new URLSearchParams(item.params)}`);
    const body = await response.json().catch(() => ({}));
    evidence.unsupported[item.key] = { status: response.status, detail: body.detail || null };
    check(`Kraken ${item.key} rejected`, response.status === 400 && item.expect.test(body.detail || ""), body.detail);
  }

  // Provider switching without a browser refresh.
  const switchingViewport = evidence.viewports[0];
  await setViewport(switchingViewport.width, switchingViewport.height, switchingViewport.mobile);
  const token = await openApp("switching");

  await clickMarketsViaUi();
  await setControls({ provider: "deriv", symbol: "R50" });
  await goChartViaUi();
  const derivFirstBackend = await waitForLive("deriv");
  const derivFirstSnapshot = await domSnapshot();
  evidence.switching.derivFirst = { backend: derivFirstBackend, snapshot: derivFirstSnapshot };
  evidence.screenshots.push(await captureScreenshot("switch-1-deriv-live.png"));
  const derivFramesAtSwitch = countFrames("deriv");

  await goMarketsViaUi();
  await setControls({ provider: "kraken", symbol: "BTCUSD" });
  await goChartViaUi();
  const krakenBackend = await waitForLive("kraken");
  const krakenSnapshot = await domSnapshot();
  const derivAfterSwitch = await backend("deriv");
  evidence.switching.afterKraken = {
    kraken: krakenBackend,
    deriv: derivAfterSwitch,
    snapshot: krakenSnapshot,
  };
  evidence.screenshots.push(await captureScreenshot("switch-2-kraken-live.png"));
  const krakenFramesAfterSwitch = countFrames("kraken");
  const derivFramesAfterSwitch = countFrames("deriv") - derivFramesAtSwitch;
  evidence.switching.frameCounts = {
    derivFramesAtSwitch,
    krakenFramesAfterSwitch,
    derivFramesAfterSwitch,
  };

  await goMarketsViaUi();
  await setControls({ provider: "deriv", symbol: "R50" });
  await goChartViaUi();
  const derivBackend = await waitForLive("deriv");
  const derivSnapshot = await domSnapshot();
  const krakenAfterSwitch = await backend("kraken");
  evidence.switching.afterDeriv = {
    deriv: derivBackend,
    kraken: krakenAfterSwitch,
    snapshot: derivSnapshot,
  };
  evidence.screenshots.push(await captureScreenshot("switch-3-deriv-live.png"));

  check("no browser refresh during provider switching", derivFirstSnapshot.token === token && krakenSnapshot.token === token && derivSnapshot.token === token, { token, snapshots: [derivFirstSnapshot.token, krakenSnapshot.token, derivSnapshot.token] });
  check("Deriv initial stream live with frames", derivFirstBackend.live.active === true && derivFramesAtSwitch > 0, { active: derivFirstBackend.live.active, frames: derivFramesAtSwitch });
  check("Kraken stream live after switch", krakenBackend.live.active === true && krakenBackend.live.status === "live", krakenBackend.live);
  check("Deriv closed when Kraken opened", derivAfterSwitch.live.active === false && Number(derivAfterSwitch.live.connections) === 0, derivAfterSwitch.live);
  check("only one live connection after Kraken switch", Number(krakenBackend.live.connections) + Number(derivAfterSwitch.live.connections) === 1, { kraken: krakenBackend.live.connections, deriv: derivAfterSwitch.live.connections });
  check("Kraken genuine frame observed", krakenFramesAfterSwitch > 0, { frames: krakenFramesAfterSwitch });
  check("no Deriv frames after switching to Kraken", derivFramesAfterSwitch === 0, { frames: derivFramesAfterSwitch });
  const createdSocketUrls = webSocketEvents.filter((e) => e.type === "created").map((e) => e.url);
  check("Kraken socket URL carries explicit provider", createdSocketUrls.some((url) => /provider=kraken/.test(url)), createdSocketUrls);
  check("Deriv default socket URL has no provider override", createdSocketUrls.some((url) => /symbol=R50/.test(url) && !/provider=/.test(url)), createdSocketUrls);
  check("Deriv resumed after switch back", derivBackend.live.active === true && derivBackend.live.status === "live", derivBackend.live);
  check("Kraken closed when Deriv resumed", krakenAfterSwitch.live.active === false && Number(krakenAfterSwitch.live.connections) === 0, krakenAfterSwitch.live);
  check("only one live connection after Deriv switch back", Number(derivBackend.live.connections) + Number(krakenAfterSwitch.live.connections) === 1, { deriv: derivBackend.live.connections, kraken: krakenAfterSwitch.live.connections });
  check("source label matches selected provider after each switch", /deriv/i.test(derivFirstSnapshot.chartSource || "") && /kraken/i.test(krakenSnapshot.chartSource || "") && /deriv/i.test(derivSnapshot.chartSource || ""), { derivFirst: derivFirstSnapshot.chartSource, kraken: krakenSnapshot.chartSource, derivBack: derivSnapshot.chartSource });

  // Chart-view lifecycle for both providers.
  await goMarketsViaUi();
  await setControls({ provider: "deriv", symbol: "R50" });
  await goChartViaUi();
  await waitForLive("deriv");
  await goPaperViaUi();
  await waitFor(
    'document.getElementById("live-status-badge")?.textContent.trim() === "Historical"',
    5000,
    "Deriv historical badge after exit"
  );
  const derivInactive = await waitForBackendInactive("deriv");
  await goChartViaUi();
  const derivResumed = await waitForLive("deriv");
  evidence.lifecycle.deriv = { inactive: derivInactive, resumed: derivResumed };
  check("Deriv cleanup and resume", derivInactive.live.connections === 0 && derivResumed.live.connections === 1, evidence.lifecycle.deriv);

  await goMarketsViaUi();
  await setControls({ provider: "kraken", symbol: "BTCUSD" });
  await goChartViaUi();
  await waitForLive("kraken");
  await goPaperViaUi();
  await waitFor(
    'document.getElementById("live-status-badge")?.textContent.trim() === "Historical"',
    5000,
    "Kraken historical badge after exit"
  );
  const krakenInactive = await waitForBackendInactive("kraken");
  await goChartViaUi();
  const krakenResumed = await waitForLive("kraken");
  evidence.lifecycle.kraken = { inactive: krakenInactive, resumed: krakenResumed };
  check("Kraken cleanup and resume", krakenInactive.live.connections === 0 && krakenResumed.live.connections === 1, evidence.lifecycle.kraken);

  // Fresh Kraken price observation with timestamps.
  const original = JSON.parse(await readFile("QA-results/live-chart/phase5-providers-check.json", "utf8"));
  const originalKrakenDesktop = original.results.find((r) => r.provider === "kraken" && r.viewport === "desktop");
  const originalPng = await stat("QA-results/live-chart/phase5-kraken-desktop.png");
  const samples = [];
  for (let i = 0; i < 12; i += 1) {
    const snapshot = await domSnapshot();
    const status = await backend("kraken");
    samples.push({
      at: new Date().toISOString(),
      price: snapshot.price,
      updated: snapshot.updated,
      note: (snapshot.note || "").slice(0, 240),
      backendLastSuccess: status.live.last_success_at,
      backendQuote: status.live.last_quote,
      backendError: status.live.last_error,
      connections: status.live.connections,
    });
    await wait(1000);
  }
  evidence.priceDiscrepancy = {
    originalJson: {
      updated: originalKrakenDesktop.updated,
      price: originalKrakenDesktop.price,
      backendLastSuccess: originalKrakenDesktop.backendLive.last_success_at,
      backendQuote: originalKrakenDesktop.backendLive.last_quote,
    },
    originalScreenshot: {
      file: "phase5-kraken-desktop.png",
      mtime: originalPng.mtime.toISOString(),
      ocrObservedPrice: "60,577.90",
      secondsAfterBackendSnapshot:
        (originalPng.mtimeMs - Date.parse(originalKrakenDesktop.backendLive.last_success_at)) / 1000,
    },
    freshSamples: samples,
    distinctPrices: [...new Set(samples.map((s) => s.price))],
    distinctUpdated: [...new Set(samples.map((s) => s.updated))],
  };
  evidence.screenshots.push(await captureScreenshot("kraken-price-check.png"));
  check("Kraken displayed price updates with live observations", evidence.priceDiscrepancy.distinctPrices.length > 1 || evidence.priceDiscrepancy.distinctUpdated.length > 1, { prices: evidence.priceDiscrepancy.distinctPrices, updated: evidence.priceDiscrepancy.distinctUpdated });

  const filteredConsole = consoleMessages.filter(
    (message) => !/favicon\.ico|Failed to load resource.*404/i.test(message)
  );
  evidence.filteredConsoleMessages = filteredConsole;
  check("no browser exceptions", problems.length === 0, problems);
  check("no unfiltered console errors", filteredConsole.length === 0, filteredConsole);
} catch (error) {
  fatal = String(error?.stack || error);
  evidence.fatal = fatal;
} finally {
  evidence.completedAt = new Date().toISOString();
  evidence.summary = {
    checksTotal: checks.length,
    checksPassed: checks.filter((c) => c.passed).length,
    checksFailed: checks.filter((c) => !c.passed).map((c) => c.name),
    screenshots: evidence.screenshots.length,
    fatal,
  };
  await writeFile(
    path.join(outputDir, "phase5-final-check.json"),
    JSON.stringify(evidence, null, 2)
  );
  console.log(JSON.stringify(evidence.summary, null, 2));
  socket.close();
  if (fatal || evidence.summary.checksFailed.length) process.exitCode = 1;
}
