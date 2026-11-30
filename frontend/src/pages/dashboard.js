// Dashboard controller: browser interaction only; all analysis comes from Python.

import * as api from "../services/api.js";
import {
  applyChartsTheme,
  clearAllCharts,
  createCharts,
  renderAllCharts,
  resizeCharts,
  updateLiveCandle,
} from "../services/chart.js";
import { createLiveTickClient } from "../services/live.js";
import {
  appendChatMessage,
  formatMoney,
  formatNumber,
  renderBotActivity,
  renderExplanationCards,
  renderList,
  renderPatternCards,
  renderTable,
  setBadge,
  setSourceBadge,
  setText,
  updateChatMessage,
} from "../components/ui.js";

const DERIV_PROVIDER_NAME = "Deriv public market data";
const KRAKEN_PROVIDER_NAME = "Kraken public market data";
const DERIV_NATIVE_SYMBOLS = {
  R25: "R_25",
  R50: "R_50",
  R75: "R_75",
  R100: "R_100",
  BOOM500: "BOOM500",
  CRASH500: "CRASH500",
  XAUUSD: "frxXAUUSD",
  BTCUSD: "cryBTCUSD",
  ETHUSD: "cryETHUSD",
  DJI: "OTC_DJI",
};
const DERIV_LIVE_INTERVALS = new Set(["1m", "5m", "15m", "30m", "1h", "4h", "1d"]);
const KRAKEN_LIVE_SYMBOLS = {
  BTCUSD: "BTC/USD",
  ETHUSD: "ETH/USD",
  SOLUSD: "SOL/USD",
  ADAUSD: "ADA/USD",
  XRPUSD: "XRP/USD",
  LTCUSD: "LTC/USD",
  DOTUSD: "DOT/USD",
  LINKUSD: "LINK/USD",
};
const KRAKEN_LIVE_INTERVALS = new Set(["1m", "5m", "15m", "30m", "1h", "4h", "1d"]);
const LIVE_PROVIDERS = {
  [DERIV_PROVIDER_NAME]: {
    id: "deriv",
    symbols: DERIV_NATIVE_SYMBOLS,
    intervals: DERIV_LIVE_INTERVALS,
  },
  [KRAKEN_PROVIDER_NAME]: {
    id: "kraken",
    symbols: KRAKEN_LIVE_SYMBOLS,
    intervals: KRAKEN_LIVE_INTERVALS,
  },
};

const state = {
  charts: null,
  market: null,
  analysis: null,
  interval: null,
  conversationId: null,
  chatBusy: false,
  botBusy: false,
  botRefreshing: false,
  botRefreshController: null,
  botPolling: null,
  botStatus: null,
  recentActivity: [],
  liveClient: null,
  liveTick: null,
  liveStatus: "historical",
};

let loadSequence = 0;

function display(value, fallback = "—") {
  return value === null || value === undefined || value === "" ? fallback : String(value);
}

function humanize(value, fallback = "—") {
  return display(value, fallback).replaceAll("_", " ");
}

function formatSignedMoney(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
  const amount = Number(value);
  return `${amount >= 0 ? "+" : "-"}${formatMoney(Math.abs(amount))}`;
}

function currentParams() {
  const provider = document.getElementById("provider-select");
  return {
    provider: provider ? provider.value : "deriv",
    symbol: document.getElementById("symbol-input").value.trim() || "AAPL",
    interval: document.getElementById("interval-select").value,
    range: document.getElementById("range-select").value,
  };
}

function visibility() {
  return {
    ma: [
      document.getElementById("toggle-sma-short").checked,
      document.getElementById("toggle-sma-long").checked,
      document.getElementById("toggle-ema").checked,
    ],
    rsi: document.getElementById("toggle-rsi").checked,
    macd: document.getElementById("toggle-macd").checked,
    volume: document.getElementById("toggle-volume-panel").checked,
    atr: document.getElementById("toggle-atr-panel").checked,
    patternMarkers: document.getElementById("toggle-pattern-markers").checked,
  };
}

function redrawCharts() {
  const visible = visibility();
  const panels = {
    "rsi-panel": visible.rsi,
    "macd-panel": visible.macd,
    "volume-panel": visible.volume,
    "atr-panel": visible.atr,
  };
  Object.entries(panels).forEach(([id, show]) => {
    document.getElementById(id).hidden = !show;
  });
  const charts = state.charts;
  if (charts) requestAnimationFrame(() => resizeCharts(charts));
  if (state.market && state.analysis && charts) {
    renderAllCharts(charts, {
      market: state.market,
      analysis: state.analysis,
      interval: state.interval,
      visibility: visible,
    });
  }
}

async function refreshHealth() {
  try {
    const health = await api.checkHealth();
    setBadge("backend-status", `Backend ${health.status} · v${health.version}`, "ok");
    setText(
      "connection-detail",
      `Connected to ${health.service}. Educational analysis only; no guaranteed predictions or real trades.`
    );
  } catch (error) {
    setBadge("backend-status", "Backend offline", "error");
    setText("connection-detail", `${error.message}. Start the API with uvicorn (see README).`);
  }
}

function renderAnalysis(analysis, interval) {
  setText("trend-direction", humanize(analysis.trend?.direction, "unavailable").toUpperCase());
  setText("trend-detail", analysis.explanations?.trend || analysis.trend?.detail || "Unavailable.");

  const levels = [
    ...(analysis.support_resistance?.supports || []).map(
      (level) => `Support near ${formatNumber(level)}`
    ),
    ...(analysis.support_resistance?.resistances || []).map(
      (level) => `Resistance near ${formatNumber(level)}`
    ),
  ];
  renderList("levels-list", levels, "No clear swing-based levels in this sample.");

  const volume = analysis.volume || {};
  const relativeVolume = volume.relative_volume === null || volume.relative_volume === undefined
    ? "—"
    : `${formatNumber(volume.relative_volume, 2)}x`;
  setText("volume-observation", humanize(volume.observation, "unavailable"));
  renderList(
    "volume-metrics",
    [
      `Volume MA: ${formatNumber(volume.volume_ma, 0)}`,
      `Relative volume: ${relativeVolume}`,
      `Volume trend: ${humanize(volume.trend, "unavailable")}`,
    ],
    "Volume metrics are unavailable in this sample."
  );
  setText("volume-detail", display(volume.detail, "Volume analysis is unavailable."));
  setText("volume-method", display(volume.method, "Volume methodology unavailable."));

  const volatility = analysis.volatility || {};
  const atrPercent = volatility.atr_percent === null || volatility.atr_percent === undefined
    ? "—"
    : `${formatNumber(volatility.atr_percent)}%`;
  setText("volatility-classification", humanize(volatility.classification, "insufficient"));
  renderList(
    "volatility-metrics",
    [
      `Interval: ${display(volatility.interval, interval)}`,
      `Annualization basis: ${display(volatility.annualization_periods, "unknown")} bars/year`,
      `ATR: ${formatNumber(volatility.atr)}`,
      `ATR %: ${atrPercent}`,
      `Historical volatility: ${formatNumber(volatility.historical_volatility, 4)}`,
    ],
    "Volatility metrics are unavailable for this interval."
  );
  setText("volatility-detail", display(volatility.detail, "Volatility analysis is unavailable."));
  setText("volatility-method", display(volatility.method, "Volatility methodology unavailable."));

  const patterns = analysis.patterns || {};
  const count = Number.isFinite(patterns.count) ? patterns.count : (patterns.patterns || []).length;
  renderPatternCards("pattern-cards", patterns);
  setBadge("pattern-count", `${count} detected`, count > 0 ? "ok" : "pending");
  setText("pattern-method", display(patterns.method, "Pattern methodology unavailable."));

  const explanations = analysis.explanations || {};
  setText("synthesis-observations", display(explanations.observations, "Unavailable."));
  setText("synthesis-bullish", display(explanations.bullish_evidence, "Unavailable."));
  setText("synthesis-bearish", display(explanations.bearish_evidence, "Unavailable."));
  setText("synthesis-conflicting", display(explanations.conflicting_signals, "Unavailable."));
  setText("synthesis-data-quality", display(explanations.data_quality, "Unavailable."));
  renderExplanationCards("explanation-cards", explanations);
}

function showAnalysisError(message) {
  setText("trend-direction", "—");
  setText("trend-detail", message);
  renderList("levels-list", [], message);
  setText("volume-observation", "unavailable");
  renderList("volume-metrics", [], message);
  setText("volume-detail", message);
  setText("volume-method", message);
  setText("volatility-classification", "insufficient");
  renderList("volatility-metrics", [], message);
  setText("volatility-detail", message);
  setText("volatility-method", message);
  setBadge("pattern-count", "Unavailable", "error");
  renderPatternCards("pattern-cards", {}, message);
  setText("pattern-method", message);
  [
    "synthesis-observations",
    "synthesis-bullish",
    "synthesis-bearish",
    "synthesis-conflicting",
    "synthesis-data-quality",
  ].forEach((id) => setText(id, message));
  renderExplanationCards("explanation-cards", { summary: message });
}

function liveTarget(market) {
  if (!market || market.source !== "live" || market.provider_status !== "ok") {
    return null;
  }
  const config = LIVE_PROVIDERS[market.provider];
  if (!config) return null;
  const providerSymbol = config.symbols[market.symbol];
  if (!providerSymbol || !config.intervals.has(market.interval)) return null;
  return {
    symbol: market.symbol,
    providerSymbol,
    interval: market.interval,
    provider: market.provider,
    providerId: config.id,
    baseUrl: api.backendBaseUrl,
  };
}

function renderLiveStatus(status, detail = {}) {
  const labels = {
    connecting: "Connecting",
    live: "Live",
    historical: "Historical",
    reconnecting: "Reconnecting",
    stale: "Stale",
    disconnected: "Disconnected",
    unavailable: "Unavailable",
  };
  const kinds = {
    live: "ok",
    connecting: "pending",
    reconnecting: "pending",
    historical: "pending",
    disconnected: "pending",
    stale: "error",
    unavailable: "error",
  };
  state.liveStatus = status;
  setBadge("live-status-badge", labels[status] || "Unavailable", kinds[status] || "error");
  const panel = document.getElementById("live-status");
  if (panel) panel.dataset.state = status;

  const target = liveTarget(state.market);
  const provider = detail.provider || target?.provider || state.market?.provider || "Data unavailable";
  const symbol = detail.symbol || target?.symbol || state.market?.symbol || "—";
  const mode = status === "live" ? "live tick" : "historical snapshot";
  setText("live-status-source", `${provider} · ${symbol} · ${mode}`);
  const latest = detail.lastTickAt || state.liveTick?.received_at;
  setText(
    "live-status-updated",
    latest ? `Latest tick: ${formatUtcShort(latest)}` : (
      state.market?.fetched_at
        ? `Snapshot: ${formatUtcShort(state.market.fetched_at)}`
        : "Latest update: —"
    )
  );
  const fallback = status === "historical"
    ? "Indicators and reports use completed historical candles only."
    : status === "unavailable"
      ? "Live ticks are unavailable for this symbol or timeframe."
      : status === "stale"
        ? "The chart keeps the last validated tick and is clearly marked stale."
        : detail.message || "Waiting for validated public market data.";
  setText("live-status-detail", detail.message || fallback);
}

function setMarketStatusBadge(kind) {
  if (!state.market) return;
  const suffix = kind === "ok" ? " · Live tick" : "";
  setBadge(
    "data-status",
    `${state.market.symbol} · ${state.market.interval}${suffix}`,
    kind === "error" ? "error" : kind === "ok" ? "ok" : "pending"
  );
}

function handleLiveStatus(frame) {
  const status = frame.status || "disconnected";
  renderLiveStatus(status, frame);
  setMarketStatusBadge(
    status === "live" ? "ok" : ["stale", "unavailable"].includes(status) ? "error" : "pending"
  );
}

function liveDataNote(tick) {
  const parts = [sourceNote(state.market || {})];
  const provider = tick.provider || state.market?.provider || DERIV_PROVIDER_NAME;
  parts.push(`Validated ${providerLabel(provider)} tick at ${formatUtcShort(tick.received_at)}: ${formatNumber(tick.quote, 2)}.`);
  if (state.market?.latest_candle_complete === false) {
    parts.push("The newest historical candle is incomplete and is not used for bot decisions.");
  }
  parts.push("This tick updates only the current chart candle; indicators stay on completed historical candles.");
  if (state.analysis?.summary) parts.push(state.analysis.summary);
  return parts.join(" ");
}

function handleLiveTick(frame) {
  if (!state.market || frame.symbol !== state.market.symbol || frame.interval !== state.interval) return;
  if (frame.provider && state.market.provider && frame.provider !== state.market.provider) return;
  const updated = state.charts ? updateLiveCandle(state.charts, frame, state.interval) : false;
  if (!updated) return;
  state.liveTick = frame;
  setText("overview-price", formatNumber(frame.quote, 2));
  const liveProvider = frame.provider || state.market.provider;
  setSourceBadge(
    "data-source",
    `Chart: ${providerLabel(liveProvider)} (live tick)`,
    "live"
  );
  setText("data-source-detail", liveDataNote(frame));
  setText("data-note", liveDataNote(frame));
  renderLiveStatus("live", {
    provider: liveProvider,
    message: "Validated public tick is updating the current candle.",
    lastTickAt: frame.received_at,
  });
  setMarketStatusBadge("ok");
}

function startLiveStream(market) {
  stopLiveStream({ render: false });
  const target = liveTarget(market);
  if (!target) {
    const unavailable = Boolean(market) && (
      market.source !== "demo"
      && market.provider_status !== "ok"
    );
    renderLiveStatus(unavailable ? "unavailable" : "historical", {
      message: unavailable
        ? "The historical provider was unavailable, so no live tick stream is started."
        : "Live ticks are not available for this provider, instrument, or locally aggregated timeframe.",
    });
    setMarketStatusBadge(unavailable ? "error" : "pending");
    return;
  }
  if (!state.liveClient) {
    state.liveClient = createLiveTickClient({
      onTick: handleLiveTick,
      onStatus: handleLiveStatus,
    });
  }
  state.liveClient.start(target);
}

function stopLiveStream({ render = true } = {}) {
  if (state.liveClient) state.liveClient.stop();
  if (render && state.market) {
    renderLiveStatus("historical", {
      message: "Live ticks stopped. Indicators and reports use completed historical candles only.",
    });
    setMarketStatusBadge("pending");
  }
}

function resumeLiveStream() {
  if (state.market && state.charts) startLiveStream(state.market);
}

async function loadMarketAndAnalysis() {
  const requestId = ++loadSequence;
  stopLiveStream({ render: false });
  state.market = null;
  state.analysis = null;
  state.interval = null;
  state.liveTick = null;
  if (state.charts) clearAllCharts(state.charts);
  renderLiveStatus("connecting", { message: "Loading historical candles…" });
  renderOverview();

  setBadge("data-status", "Loading…", "pending");
  setSourceBadge("data-source", "Chart: checking source…", "unavailable");
  setText("data-source-detail", "Loading source details…");
  setText("data-note", "Requesting historical candles and indicator calculations…");
  try {
    const params = currentParams();
    const [market, analysis] = await Promise.all([
      api.getMarketData(params),
      api.getAnalysis(params),
    ]);
    if (requestId !== loadSequence) return;

    state.market = market;
    state.analysis = analysis;
    state.interval = market.interval;

    setBadge(
      "data-status",
      `${market.symbol} · ${market.interval}`,
      market.source === "live" ? "ok" : "pending"
    );
    setSourceBadge(
      "data-source",
      `Chart: ${sourceLabel(market.source, market.provider_status, market.provider)}`,
      sourceKind(market.source)
    );
    setText("data-source-detail", sourceNote(market));
    setText(
      "data-note",
      `${market.note} ${market.candles.length} candles loaded. ${analysis.summary}`
    );
    renderAnalysis(analysis, state.interval);
    pushRecentActivity(`Loaded ${market.symbol} · ${market.interval} (${sourceLabel(market.source, market.provider_status, market.provider)})`);
    renderOverview();
    syncWorkspaceContext();
    redrawCharts();
    startLiveStream(market);
  } catch (error) {
    if (requestId !== loadSequence) return;
    setBadge("data-status", "Request failed", "error");
    setSourceBadge("data-source", "Chart: unavailable", "unavailable");
    setText("data-source-detail", "The chart source could not be verified.");
    setText("data-note", error.message);
    renderLiveStatus("unavailable", {
      message: "Historical data could not be loaded; no live tick stream was started.",
    });
    showAnalysisError("Analysis could not be loaded: " + error.message);
    pushRecentActivity("Market analysis could not be loaded.");
    renderOverview();
  }
}

function sourceKind(source) {
  if (source === "live") return "live";
  if (source === "demo") return "demo";
  return "unavailable";
}

function providerLabel(provider) {
  if (provider === DERIV_PROVIDER_NAME) return DERIV_PROVIDER_NAME;
  if (provider === KRAKEN_PROVIDER_NAME) return KRAKEN_PROVIDER_NAME;
  if (provider === "Yahoo Finance") return "Public market data (Yahoo Finance)";
  if (provider === "Demo data") return "Demo/simulated data";
  return provider || "Public market data";
}

function sourceLabel(source, providerStatus, provider) {
  if (source === "live") {
    const label = providerLabel(provider);
    return providerStatus === "fallback" ? `${label} (fallback)` : label;
  }
  if (source === "demo") {
    return providerStatus === "fallback"
      ? "Demo/simulated data (provider fallback)"
      : "Demo/simulated data";
  }
  return "Data unavailable";
}

function humanSource(source, providerStatus, provider) {
  return sourceLabel(source, providerStatus, provider);
}

function formatUtcShort(value) {
  if (!value) return "—";
  return `${String(value).slice(0, 19).replace("T", " ")} UTC`;
}

function completionLabel(value) {
  if (value === true) return "Completed";
  if (value === false) return "In progress";
  return "Unknown";
}

function sourceNote(data) {
  const parts = [];
  if (data.provider_status === "fallback" && data.provider_error) {
    parts.push(`Provider failure: ${data.provider_error}.`);
  }
  if (data.provider === DERIV_PROVIDER_NAME) {
    parts.push("Deriv candles have no volume, so volume indicators are unavailable.");
  }
  if (data.provider === KRAKEN_PROVIDER_NAME) {
    parts.push("Kraken supplies volume; the newest daily or shorter candle is not yet committed.");
  }
  if (data.latest_candle_complete === false) {
    parts.push("The newest chart candle may still be in progress; bot decisions use completed candles only.");
  } else if (data.latest_candle_complete === true) {
    parts.push("Newest candle is complete; bot decisions still require confirmed completed candles.");
  } else if (data.source === "live") {
    parts.push("Public market data may be delayed; bot decisions use completed candles only.");
  } else if (data.source === "demo") {
    parts.push("Simulated data is not real market prices.");
  }
  return parts.join(" ");
}

function pushRecentActivity(message) {
  state.recentActivity.unshift({ time: new Date().toISOString(), message });
  state.recentActivity = state.recentActivity.slice(0, 6);
}

function renderOverview() {
  const market = state.market;
  const analysis = state.analysis;
  const latest = market?.candles?.length ? market.candles[market.candles.length - 1] : null;

  setText(
    "overview-headline",
    market ? `${market.symbol} · ${market.interval}` : "Waiting for market data…"
  );
  setText(
    "overview-description",
    market
      ? `${market.note} ${analysis?.summary || ""}`.trim()
      : "Choose a symbol, timeframe, and history window to build the briefing."
  );
  setText(
    "overview-price",
    state.liveTick ? formatNumber(state.liveTick.quote, 2) : latest ? formatNumber(latest.close, 2) : "—"
  );
  setText(
    "overview-source",
    state.liveTick && state.liveStatus === "live"
      ? `${providerLabel(state.liveTick.provider || market?.provider || DERIV_PROVIDER_NAME)} (live tick)`
      : market ? sourceLabel(market.source, market.provider_status, market.provider) : "Data source pending"
  );
  setText("overview-market-candles", market ? `${market.candles.length} candles` : "—");
  setText(
    "overview-updated",
    state.recentActivity.length ? formatUtcShort(state.recentActivity[0].time) : "Not loaded yet"
  );
  setText(
    "overview-trend",
    analysis ? humanize(analysis.trend?.direction, "unavailable").toUpperCase() : "—"
  );
  setText(
    "overview-patterns",
    analysis
      ? `${Number.isFinite(analysis.patterns?.count) ? analysis.patterns.count : (analysis.patterns?.patterns || []).length} found`
      : "—"
  );
  setText(
    "overview-volatility",
    analysis ? humanize(analysis.volatility?.classification, "insufficient") : "—"
  );
  setText("overview-trend-detail", analysis ? display(analysis.explanations?.observations, "Unavailable.") : "—");
  setText("overview-volume-detail", analysis ? display(analysis.explanations?.volume, "Unavailable.") : "—");
  setText("overview-quality-detail", analysis ? display(analysis.explanations?.data_quality, "Unavailable.") : "—");
  renderList(
    "overview-recent",
    state.recentActivity.map((item) => `${formatUtcShort(item.time)} · ${item.message}`),
    "No activity yet."
  );
}

function syncWorkspaceContext() {
  const params = currentParams();
  setText("workspace-symbol", params.symbol);
  setText("workspace-interval", params.interval);
}

// Ordinary question words must never be promoted to ticker symbols. The selected
// chart stays in control unless the question names a symbol in an unmistakable
// form ($AAPL, "symbol AAPL", "for AAPL", or a token the user wrote in caps).
const CHAT_STOPWORDS = new Set([
  "A", "ABOUT", "AGAIN", "ALL", "AM", "AN", "AND", "ANALYSE", "ANALYZE", "ANALYSIS",
  "ANALYSES", "ANOTHER", "ARE", "ATR", "AVERAGE", "BE", "BECAUSE", "BEEN", "BEFORE",
  "BEARISH", "BEGINNER", "BETWEEN", "BOTH", "BOT", "BROKER", "BULLISH", "BUY",
  "CAN", "CANDLE", "CANDLES", "CANDLESTICK", "CHANGE", "CHANGED", "CHANGES", "CHART",
  "COMPARE", "CONCLUSION", "CONFLICT", "CONFLICTING", "COULD", "CURRENT", "DAILY",
  "DETAILS", "DIFFER", "DIFFERS", "DIRECTION", "DO", "DOES", "DOING", "EACH", "EMA",
  "EVEN", "EVERY", "EVIDENCE", "EXPLAIN", "FALSE", "FEW", "FOR", "FRAME", "FRAMES",
  "FURTHER", "GOOD", "BAD", "GIVE", "GUARANTEE", "HERE", "HELP", "HOUR", "HOURLY",
  "HOW", "IF", "IN",
  "INCOMPLETE", "INDICATOR", "INDICATORS", "IS", "IT", "ITS", "LAST", "LEVEL",
  "LEVELS", "LIVE", "MACD", "MAKE", "MAKES", "MANY", "MARKET", "MAY", "ME", "MEAN",
  "MEANS", "MISSING", "MIGHT", "MINUTE", "MONEY", "MONTH", "MONTHLY", "MORE", "MOST",
  "MOVING", "MUCH", "MULTI", "MUST", "MY", "NEITHER", "NEW", "NEXT", "NO", "NOW",
  "ACROSS", "ONE", "OF", "OK", "ON", "ONCE", "ONLY", "ORDER", "ORDERS", "OTHER",
  "OWN", "PAST", "PATTERN",
  "PATTERNS", "PLACE", "PLEASE", "PREVIOUS", "PREDICT", "PRICE", "REAL", "RESISTANCE",
  "RISK", "RISKS", "RIGHT", "RSI", "SAID", "SAME", "SELL", "SHALL", "SHAPE", "SHAPES",
  "SHOULD", "SHOW", "SIGNAL", "SIGNALS", "SIMPLE", "SIMPLER", "SMA", "SO", "SOME",
  "STAND", "SURE", "SYMBOL", "TICKER", "TRUE", "WRONG",
  "SUBMIT", "SUCH", "SUMMARY", "SUPPORT", "TERMS", "THAN", "THAT", "THE", "THEIR",
  "THEM", "THESE", "THINK", "THIS", "THOSE", "THOUGH", "THUS", "TIME", "TIMEFRAME",
  "TIMEFRAMES", "TO", "TODAY", "TOO", "TRADE", "TREND", "UNDER", "UNCERTAIN",
  "UNCERTAINTY", "UNTIL", "UPON", "VERY", "VOLUME", "VOLATILITY", "WAS", "WE",
  "WEEK", "WEEKLY", "WERE", "WHAT", "WHEN", "WHERE", "WHICH", "WHILE", "WHO", "WHOM",
  "WHOSE", "WHY", "WILL", "WITH", "WITHIN", "WOULD", "WORK", "YOU",
]);

// Indicator acronyms are topics, never ticker symbols.
const CHAT_INDICATOR_TOKENS = new Set([
  "RSI", "MACD", "SMA", "EMA", "ATR", "ADX", "OBV", "VWAP", "BB", "BBANDS",
  "PSAR", "STOCH", "DONCHIAN", "ICHIMOKU",
]);

const CHAT_DOLLAR_SYMBOL = /\$([A-Za-z][A-Za-z0-9.-]{0,19})\b/g;

const CHAT_NAMED_SYMBOL =
  /\b(?:symbol|ticker)\s+(?:the\s+)?([A-Za-z][A-Za-z0-9.-]{0,19})\b/gi;

const CHAT_SYMBOL_CONTEXT =
  /\b(?:analyse|analyze|show|explain|compare|for|of|on|about|ticker|symbol)\s+(?:the\s+)?([A-Za-z][A-Za-z0-9.-]{0,19})\b/gi;

const CHAT_INTERVAL_PATTERNS = [
  [/\b4\s*[- ]?h(?:ours?)?\b|\b4h\b/i, "4h"],
  [/\b1\s*[- ]?h(?:ours?)?\b|\b1h\b|\bhourly\b/i, "1h"],
  [/\b30\s*m(?:in(?:ute)?s?)?\b|\b30m\b/i, "30m"],
  [/\b15\s*m(?:in(?:ute)?s?)?\b|\b15m\b/i, "15m"],
  [/\b5\s*m(?:in(?:ute)?s?)?\b|\b5m\b/i, "5m"],
  [/\b1\s*m(?:in(?:ute)?s?)?\b|\b1m\b/i, "1m"],
  [/\b1\s*wk\b|\b1wk\b|\bweekly\b/i, "1wk"],
  [/\b1\s*d\b|\b1d\b|\bdaily\b/i, "1d"],
  [/\b1\s*mo(?:nth)?\b|\bmonthly\b/i, "1mo"],
];

const CHAT_RANGE_PATTERNS = [
  [/\b(?:1|one)\s*(?:mo|month)\b|\b(?:last|past)\s+month\b/i, "1mo"],
  [/\b(?:3|three)\s*mo(?:nths)?\b/i, "3mo"],
  [/\b(?:6|six)\s*mo(?:nths)?\b/i, "6mo"],
  [/\b(?:1|one)\s*(?:y|yr|year)\b/i, "1y"],
  [/\b(?:5|five)\s*(?:d|days)\b|\b(?:last|past)\s+week\b/i, "5d"],
  [/\b(?:1|one)\s*day\b|\b(?:last|past)\s+day\b|\btoday\b/i, "1d"],
];

function looksLikeChatTicker(value) {
  const token = String(value || "").toUpperCase();
  if (token.length < 2 || token.length > 6) return false;
  if (!/^[A-Z][A-Z0-9.-]*$/.test(token)) return false;
  return !CHAT_STOPWORDS.has(token) && !CHAT_INDICATOR_TOKENS.has(token);
}

function explicitChatSymbol(message) {
  // Highest confidence: an explicit dollar-prefixed ticker.
  for (const match of message.matchAll(CHAT_DOLLAR_SYMBOL)) {
    const candidate = match[1];
    if (looksLikeChatTicker(candidate)) return candidate.toUpperCase();
  }
  // Next: an explicitly named ticker ("symbol AAPL", "ticker MSFT").
  for (const match of message.matchAll(CHAT_NAMED_SYMBOL)) {
    const candidate = match[1];
    if (looksLikeChatTicker(candidate)) return candidate.toUpperCase();
  }
  // Then: a ticker following another cue such as "for" or "compare".
  for (const match of message.matchAll(CHAT_SYMBOL_CONTEXT)) {
    const candidate = match[1];
    if (looksLikeChatTicker(candidate)) return candidate.toUpperCase();
  }
  // Last: only tokens the user actually wrote in capitals. Uppercasing the whole
  // question for detection is what previously turned "is", "which", or "make"
  // into fake symbols and replaced the selected chart.
  for (const token of message.match(/\b[A-Z][A-Z0-9.-]{0,19}\b/g) || []) {
    if (looksLikeChatTicker(token)) return token;
  }
  return null;
}

function explicitChatInterval(message) {
  // One typed interval is a context instruction. Several intervals form a
  // comparison, which the backend should parse as a whole; sending the first one
  // as the selected chart would reject the request before it can be clarified.
  const found = new Set(
    CHAT_INTERVAL_PATTERNS.filter(([pattern]) => pattern.test(message)).map(
      ([, value]) => value
    )
  );
  if (found.size === 0) return undefined;
  if (found.size === 1) return [...found][0];
  return null; // Explicitly suppress the selected-chart interval for comparisons.
}

function explicitChatRange(message) {
  const found = CHAT_RANGE_PATTERNS.find(([pattern]) => pattern.test(message));
  return found ? found[1] : null;
}

// The selected chart is a fallback, never an override of a symbol or timeframe
// that the user just typed into the question.
export function buildChatPayload(message, selected = {}, conversationId = null) {
  const payload = { message };
  const symbol = explicitChatSymbol(message) || selected.symbol;
  const typedInterval = explicitChatInterval(message);
  const interval = typedInterval === undefined ? selected.interval : typedInterval;
  const range = explicitChatRange(message) || selected.range;
  if (symbol) payload.symbol = symbol;
  if (interval) payload.interval = interval;
  if (range) payload.range = range;
  if (conversationId) payload.conversation_id = conversationId;
  return payload;
}

export function chatMetaFromResponse(response) {
  // Educational/refusal answers need no chart data. Showing "Context … Data
  // unavailable" for them mislabels both the question and the data state.
  if (response.source === "none") return ["No market data needed for this answer"];
  const meta = [];
  const report = response.report;
  const multi = response.multi_timeframe;
  const resolved = [
    response.resolved_symbol,
    response.resolved_interval,
    response.resolved_range,
  ].filter(Boolean);
  if (resolved.length > 0) {
    meta.push(
      `Context: ${resolved.join(" · ")}${response.context_inferred ? " (inferred)" : ""}`
    );
  } else if (report) {
    meta.push(`${report.symbol} · ${report.interval} · ${report.range}`);
  } else if (multi) {
    meta.push(`${multi.symbol} · ${multi.intervals.join(", ")} · ${multi.range}`);
  }
  const providerStatus = response.provider_status
    || report?.provider_status
    || (response.source === "demo" ? "fallback" : "ok");
  const provider = response.provider || report?.provider || multi?.provider || null;
  const sourceText = humanSource(response.source, providerStatus, provider);
  meta.push(response.source === "live" ? `${sourceText} (historical snapshot)` : sourceText);
  const providerError = response.provider_error || report?.provider_error;
  if (providerStatus === "fallback" && providerError) {
    meta.push(`Provider failure: ${providerError}`);
  }
  const snapshotTime = report?.fetched_at
    || response.multi_timeframe?.timeframe_reports?.[0]?.report?.fetched_at;
  if (snapshotTime) meta.push(`Snapshot: ${formatUtcShort(snapshotTime)}`);
  const freshness = report?.freshness_seconds
    ?? response.multi_timeframe?.timeframe_reports?.[0]?.report?.freshness_seconds;
  if (Number.isFinite(Number(freshness))) {
    meta.push(`freshness: ${Math.max(0, Math.round(Number(freshness)))}s ago`);
  }
  const dataMode = report?.data_mode
    || response.multi_timeframe?.timeframe_reports?.[0]?.report?.data_mode;
  if (dataMode) meta.push(`data mode: ${humanize(dataMode)}`);
  if (report) {
    meta.push(`uncertainty: ${report.uncertainty}`);
    meta.push(`data quality: ${report.data_quality}`);
  }
  if (multi) meta.push(`agreement: ${humanize(multi.agreement)}`);
  return meta;
}

function chatEvidenceFromResponse(response) {
  if (response.report?.evidence) {
    return response.report.evidence.map((item) => ({
      category: item.category,
      label: item.label,
      detail: item.detail,
    }));
  }
  if (response.multi_timeframe?.timeframe_reports) {
    return response.multi_timeframe.timeframe_reports.map((item) => ({
      category: item.lean === "mixed" ? "conflicting" : item.lean,
      label: `${item.interval} evidence`,
      detail: item.report.source_label,
    }));
  }
  return [];
}

function setChatSuggestionsDisabled(disabled) {
  document.querySelectorAll(".chat-suggestion, .chat-followup").forEach((button) => {
    button.disabled = disabled;
  });
}

async function handleChatSubmit(event) {
  event.preventDefault();
  if (state.chatBusy) return;

  const input = document.getElementById("chat-input");
  const sendButton = document.getElementById("chat-send");
  const message = input.value.trim();
  if (!message) {
    setText("chat-feedback", "Type a chart question first.");
    return;
  }

  state.chatBusy = true;
  input.disabled = true;
  sendButton.disabled = true;
  setChatSuggestionsDisabled(true);
  setBadge("chat-status", "Thinking…", "pending");
  setText("chat-feedback", "Waiting for the local chart assistant…");
  appendChatMessage("chat-messages", { role: "user", content: message });
  const pending = appendChatMessage("chat-messages", {
    role: "assistant",
    pending: true,
  });
  input.value = "";

  try {
    const response = await api.sendChatMessage(
      buildChatPayload(message, currentParams(), state.conversationId)
    );
    state.conversationId = response.conversation_id;
    updateChatMessage(pending, {
      role: "assistant",
      content: response.answer,
      meta: chatMetaFromResponse(response),
      evidence: chatEvidenceFromResponse(response),
      followUps: response.follow_up_questions,
      disclaimer: response.disclaimer,
    });
    setBadge(
      "chat-status",
      response.needs_clarification ? "Needs detail" : "Answered",
      response.needs_clarification ? "pending" : "ok"
    );
    const chatProviderStatus = response.provider_status
      || response.report?.provider_status
      || (response.source === "demo" ? "fallback" : "ok");
    setText(
      "chat-feedback",
      chatProviderStatus === "fallback" && response.report?.provider_error
        ? `Answer uses labelled demo data because the provider failed: ${response.report.provider_error}`
        : response.source === "demo"
          ? "Answer uses labelled demo data, not real market prices."
          : response.source === "live"
            ? "Answer uses public chart data; values may be delayed."
            : "No market data was needed for this answer."
    );
  } catch (error) {
    updateChatMessage(pending, {
      role: "assistant",
      content: `I could not complete that request: ${error.message}`,
      meta: ["error"],
    });
    setBadge("chat-status", "Error", "error");
    setText("chat-feedback", error.message);
  } finally {
    state.chatBusy = false;
    input.disabled = false;
    sendButton.disabled = false;
    setChatSuggestionsDisabled(false);
    input.focus?.();
  }
}

function setupChat() {
  document.getElementById("chat-form").addEventListener("submit", handleChatSubmit);
  // Delegated handler also covers follow-up buttons created after page load.
  document.addEventListener("click", (event) => {
    const button = event.target?.closest?.("[data-chat-question]");
    if (!button || button.disabled) return;
    const input = document.getElementById("chat-input");
    input.value = button.dataset.chatQuestion || "";
    document.getElementById("chat-form").requestSubmit();
  });
}

function renderAccount(account) {
  setText("account-cash", formatMoney(account.cash));
  setText("account-equity", formatMoney(account.total_equity));
  setText("account-realized", formatMoney(account.total_realized_pnl));
  setSourceBadge(
    "account-source",
    `Last price: ${humanSource(account.last_price_source)}`,
    sourceKind(account.last_price_source)
  );

  renderTable(
    "positions-table",
    [
      { label: "Symbol", key: "symbol" },
      { label: "Qty", key: "quantity", render: (row) => formatNumber(row.quantity, 4) },
      { label: "Avg entry", key: "average_entry_price", render: (row) => formatMoney(row.average_entry_price) },
      { label: "Last", key: "last_price", render: (row) => formatMoney(row.last_price) },
      { label: "Unrealized P/L", key: "unrealized_pnl", render: (row) => formatMoney(row.unrealized_pnl) },
    ],
    account.positions,
    "No virtual positions yet. Try a simulated buy below."
  );

  renderTable(
    "trades-table",
    [
      { label: "#", key: "id" },
      { label: "Symbol", key: "symbol" },
      { label: "Side", key: "side" },
      { label: "Qty", key: "quantity", render: (row) => formatNumber(row.quantity, 4) },
      { label: "Price", key: "price", render: (row) => formatMoney(row.price) },
      {
        label: "Realized P/L",
        key: "realized_pnl",
        render: (row) =>
          row.realized_pnl === null ? "—" : formatMoney(row.realized_pnl),
      },
      { label: "Time (UTC)", key: "time", render: (row) => row.time.slice(0, 19).replace("T", " ") },
    ],
    account.trades,
    "No simulated trades yet."
  );

  renderList("risk-notes", account.risk_notes, "");
}

async function refreshAccount() {
  try {
    renderAccount(await api.getPaperAccount());
  } catch (error) {
    setText("trade-feedback", error.message);
  }
}

// Virtual account state lives in the backend database. Re-read it when the user
// returns to the tab so positions and history stay current across page switches.
function setupAccountRefresh() {
  window.addEventListener("focus", () => refreshAccount());
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshAccount();
  });
}

async function handleTrade(event) {
  event.preventDefault();
  const priceValue = document.getElementById("trade-price").value.trim();
  const payload = {
    symbol: document.getElementById("trade-symbol").value.trim() || "AAPL",
    side: document.getElementById("trade-side").value,
    quantity: Number(document.getElementById("trade-quantity").value),
    ...(priceValue ? { price: Number(priceValue) } : {}),
  };
  try {
    const account = await api.placePaperTrade(payload);
    renderAccount(account);
    pushRecentActivity(`Simulated ${payload.side} recorded for ${payload.symbol}.`);
    renderOverview();
    setText(
      "trade-feedback",
      `Simulated ${payload.side} recorded at ${priceValue ? formatMoney(payload.price) : "the latest close"} and saved locally. No real order was placed.`
    );
  } catch (error) {
    setText("trade-feedback", error.message);
  }
}

async function handleReset() {
  try {
    renderAccount(await api.resetPaperAccount());
    setText("trade-feedback", "Virtual account reset to the starting balance.");
  } catch (error) {
    setText("trade-feedback", error.message);
  }
}

function botBadgeKind(status) {
  if (status === "Running") return "ok";
  if (status === "Risk Limit Reached") return "error";
  if (status === "Starting" || status === "Paused") return "pending";
  return "pending";
}

function botSettingsPayload() {
  return {
    max_session_loss: Number(document.getElementById("bot-max-loss").value),
    stop_policy: document.getElementById("bot-stop-policy").value,
  };
}

function setBotControlsDisabled(status) {
  const botActive = ["Starting", "Running", "Paused"].includes(status);
  const botStoppable = botActive || status === "Risk Limit Reached";
  document.getElementById("bot-start").disabled = state.botBusy || botStoppable;
  document.getElementById("bot-stop").disabled = state.botBusy || !botStoppable;
  document.getElementById("bot-max-loss").disabled = state.botBusy || botStoppable;
  document.getElementById("bot-stop-policy").disabled = state.botBusy || botStoppable;
  // Manual paper trades and resets share the same virtual account, so keep them
  // locked while any bot session can still place or own simulated orders.
  [
    "trade-symbol",
    "trade-side",
    "trade-quantity",
    "trade-price",
    "trade-submit",
    "account-reset",
  ].forEach((id) => {
    const element = document.getElementById(id);
    if (element) element.disabled = state.botBusy || botStoppable;
  });
}

function renderBotStatus(status) {
  state.botStatus = status;
  setBadge("bot-status", status.status, botBadgeKind(status.status));
  setText("bot-symbol", display(status.current_symbol));
  setText("bot-interval", display(status.current_interval));
  setText("bot-range", display(status.current_range));
  setText("bot-balance", formatMoney(status.account?.cash));
  setText("bot-session-start", status.starting_balance === null || status.starting_balance === undefined
    ? "—"
    : formatMoney(status.starting_balance));
  setText("bot-session-pnl", formatSignedMoney(status.session_pnl));
  setText("bot-account-pnl", formatSignedMoney(status.account_pnl));
  setText("bot-open-positions", String((status.open_positions || []).length));
  setText("bot-completed-trades", String((status.completed_trades || []).length));
  setText("bot-reason", display(status.stop_reason, ""));

  const botSource = status.data_source || status.session?.source || "none";
  const providerStatus = status.provider_status || status.session?.provider_status || "none";
  const providerError = status.provider_error || status.session?.provider_error || null;
  setSourceBadge(
    "bot-source",
    `Bot source: ${sourceLabel(botSource, providerStatus)}`,
    sourceKind(botSource)
  );
  setText("bot-source-label", sourceLabel(botSource, providerStatus));
  setText(
    "bot-provider",
    providerStatus === "fallback"
      ? `Fallback${providerError ? `: ${providerError}` : ""}`
      : providerStatus === "unavailable"
        ? "Unavailable"
        : providerStatus === "ok"
          ? "OK (may be delayed)"
          : display(providerStatus)
  );
  setText("bot-candle-state", completionLabel(status.latest_candle_complete));
  const sourceDetails = [];
  if (providerError) sourceDetails.push(`Provider failure: ${providerError}.`);
  if (status.last_source_change) {
    sourceDetails.push(`Last source change: ${formatUtcShort(status.last_source_change)}.`);
  }
  if (status.latest_candle_complete === false) {
    sourceDetails.push("The newest candle is still in progress; no entry uses it.");
  }
  setText("bot-source-detail", sourceDetails.join(" "));

  renderTable(
    "bot-trades-table",
    [
      { label: "Symbol", key: "symbol" },
      { label: "Side", key: "side" },
      { label: "Qty", key: "quantity", render: (row) => formatNumber(row.quantity, 4) },
      { label: "Price", key: "price", render: (row) => formatMoney(row.price) },
      {
        label: "Realized P/L",
        key: "realized_pnl",
        render: (row) => row.realized_pnl === null ? "—" : formatMoney(row.realized_pnl),
      },
      { label: "Time (UTC)", key: "time", render: (row) => String(row.time).slice(0, 19).replace("T", " ") },
      {
        label: "Explanation",
        key: "explanation",
        render: (row) => {
          const text = String(row.explanation || "");
          return text.length > 110 ? `${text.slice(0, 107)}…` : text;
        },
      },
    ],
    status.completed_trades,
    "No completed bot trades in this session yet."
  );

  renderTable(
    "bot-positions-table",
    [
      { label: "Symbol", key: "symbol" },
      { label: "Qty", key: "quantity", render: (row) => formatNumber(row.quantity, 4) },
      { label: "Avg entry", key: "average_entry_price", render: (row) => formatMoney(row.average_entry_price) },
      { label: "Last", key: "last_price", render: (row) => formatMoney(row.last_price) },
      { label: "Unrealized P/L", key: "unrealized_pnl", render: (row) => formatMoney(row.unrealized_pnl) },
    ],
    status.open_positions,
    "No virtual positions are open."
  );

  renderBotActivity(
    "bot-activity",
    status.activity,
    "No bot activity yet. Start the bot to see explained decisions."
  );
  renderList("bot-risk-notes", status.risk_notes || [], "");

  if (status.settings?.max_session_loss !== undefined) {
    document.getElementById("bot-max-loss").value = Number(status.settings.max_session_loss).toFixed(2);
  }
  if (status.settings?.stop_policy) {
    document.getElementById("bot-stop-policy").value = status.settings.stop_policy;
  }
  setBotControlsDisabled(status.status);
}

function scheduleBotPolling(status) {
  if (state.botPolling) {
    window.clearInterval(state.botPolling);
    state.botPolling = null;
  }
  if (["Starting", "Running", "Paused", "Risk Limit Reached"].includes(status)) {
    state.botPolling = window.setInterval(() => refreshBotStatus(), 3000);
  }
}

async function refreshBotStatus() {
  if (state.botRefreshing && state.botRefreshController) {
    state.botRefreshController.abort();
  }
  const controller = new AbortController();
  state.botRefreshController = controller;
  state.botRefreshing = true;
  try {
    const status = await api.getBotStatus({ signal: controller.signal });
    if (controller.signal.aborted) return;
    renderBotStatus(status);
    scheduleBotPolling(status.status);
  } catch (error) {
    if (error.message === "The request was cancelled.") return;
    setBadge("bot-status", "Backend unavailable", "error");
    setText("bot-feedback", error.message);
  } finally {
    if (state.botRefreshController === controller) {
      state.botRefreshing = false;
      state.botRefreshController = null;
    }
  }
}

async function handleBotStart() {
  if (state.botBusy) return;
  const params = currentParams();
  state.botBusy = true;
  setBotControlsDisabled(state.botStatus?.status || "Stopped");
  setText("bot-feedback", "Starting the educational paper-trading bot…");
  try {
    const status = await api.startBot({ ...params, ...botSettingsPayload() });
    renderBotStatus(status);
    scheduleBotPolling(status.status);
    pushRecentActivity("Educational paper-trading bot started.");
    renderOverview();
    setText(
      "bot-feedback",
      "Bot started. It analyses one selected-chart candle at a time; all orders are simulated."
    );
  } catch (error) {
    setText("bot-feedback", error.message);
    await refreshBotStatus();
  } finally {
    state.botBusy = false;
    setBotControlsDisabled(state.botStatus?.status || "Stopped");
  }
}

async function handleBotStop() {
  if (state.botBusy) return;
  if (state.botPolling) {
    window.clearInterval(state.botPolling);
    state.botPolling = null;
  }
  if (state.botRefreshController) state.botRefreshController.abort();
  state.botBusy = true;
  setBotControlsDisabled(state.botStatus?.status || "Stopped");
  setText("bot-feedback", "Stopping the bot…");
  try {
    const status = await api.stopBot();
    renderBotStatus(status);
    scheduleBotPolling(status.status);
    pushRecentActivity("Educational paper-trading bot stopped.");
    renderOverview();
    setText("bot-feedback", "Bot stopped. No further simulated orders will be submitted.");
  } catch (error) {
    setText("bot-feedback", error.message);
  } finally {
    state.botBusy = false;
    setBotControlsDisabled(state.botStatus?.status || "Stopped");
  }
}

async function handleBotSettings() {
  if (state.botBusy) return;
  state.botBusy = true;
  setBotControlsDisabled(state.botStatus?.status || "Stopped");
  setText("bot-feedback", "Saving virtual risk settings…");
  try {
    const status = await api.updateBotSettings(botSettingsPayload());
    renderBotStatus(status);
    setText(
      "bot-feedback",
      `Maximum session loss set to ${formatMoney(status.settings.max_session_loss)} virtual dollars.`
    );
  } catch (error) {
    setText("bot-feedback", error.message);
    await refreshBotStatus();
  } finally {
    state.botBusy = false;
    setBotControlsDisabled(state.botStatus?.status || "Stopped");
  }
}

function setupBot() {
  document.getElementById("bot-start").addEventListener("click", handleBotStart);
  document.getElementById("bot-stop").addEventListener("click", handleBotStop);
  document.getElementById("bot-max-loss").addEventListener("change", handleBotSettings);
  document.getElementById("bot-stop-policy").addEventListener("change", handleBotSettings);
  window.addEventListener("focus", () => refreshBotStatus());
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshBotStatus();
  });
}

const THEME_STORAGE_KEY = "chattrader-theme";

function savedTheme() {
  try {
    if (typeof localStorage === "undefined") return null;
    const value = localStorage.getItem(THEME_STORAGE_KEY);
    return value === "light" || value === "dark" ? value : null;
  } catch {
    return null;
  }
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  const button = document.getElementById("theme-toggle");
  if (button) {
    button.textContent = theme === "dark" ? "Use light theme" : "Use dark theme";
  }
  if (state.charts) applyChartsTheme(state.charts);
}

function setupThemeToggle() {
  applyTheme(savedTheme() || "light");
  const button = document.getElementById("theme-toggle");
  button.addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    applyTheme(next);
    try {
      if (typeof localStorage !== "undefined") {
        localStorage.setItem(THEME_STORAGE_KEY, next);
      }
    } catch {
      // Private browsing can block storage; the theme still works for this session.
    }
  });
}

const VIEW_META = {
  overview: ["Overview", "A clear view of the market you are studying."],
  markets: ["Markets", "Select the symbol, timeframe, and history behind every reading."],
  charts: ["Charts", "Interactive candlesticks and optional technical panels."],
  analysis: ["Market Analysis", "Evidence, patterns, and plain-language observations."],
  workspace: ["Trading Workspace", "Plan a future demo trade. No order is placed here."],
  connections: ["Connections", "Platform linking is a future capability, not an active integration."],
  paper: ["Paper Trading", "Virtual funds and the educational robot, kept separate."],
  settings: ["Settings", "Appearance and workspace preferences."],
};

const CHART_SLOTS = {
  overview: "overview-chart-slot",
  charts: "charts-chart-slot",
  workspace: "workspace-chart-slot",
};

function showView(view, scrollToTop = false) {
  const target = Object.prototype.hasOwnProperty.call(VIEW_META, view) ? view : "overview";
  document.querySelectorAll("[data-view]").forEach((section) => {
    section.hidden = section.dataset.view !== target;
  });
  document.querySelectorAll(".nav-item[data-view-target]").forEach((button) => {
    const active = button.dataset.viewTarget === target;
    button.classList.toggle("is-active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });

  const chart = document.getElementById("chart-section");
  const slotId = CHART_SLOTS[target];
  const slot = slotId ? document.getElementById(slotId) : null;
  if (chart && slot && chart.parentElement !== slot) slot.appendChild(chart);
  if (state.charts) {
    requestAnimationFrame(() => resizeCharts(state.charts));
  }

  if (slot) {
    if (!["connecting", "live", "reconnecting", "stale"].includes(state.liveStatus)) {
      resumeLiveStream();
    }
  } else {
    stopLiveStream();
  }

  const title = document.getElementById("page-title");
  const subtitle = document.getElementById("page-subtitle");
  if (title) setText("page-title", VIEW_META[target][0]);
  if (subtitle) setText("page-subtitle", VIEW_META[target][1]);
  if (scrollToTop) window.scrollTo({ top: 0, behavior: "smooth" });
  if (window.history?.replaceState) window.history.replaceState(null, "", `#${target}`);
}

function setupNavigation() {
  document.querySelectorAll("[data-view-target]").forEach((button) => {
    button.addEventListener("click", () => showView(button.dataset.viewTarget, true));
  });
  const initial = window.location.hash.replace(/^#/, "");
  showView(Object.prototype.hasOwnProperty.call(VIEW_META, initial) ? initial : "overview");
}

function setupWatchlist() {
  document.querySelectorAll("[data-watch-symbol]").forEach((button) => {
    button.addEventListener("click", () => {
      const symbol = button.dataset.watchSymbol;
      if (!symbol) return;
      document.getElementById("symbol-input").value = symbol;
      document.getElementById("trade-symbol").value = symbol;
      document.querySelectorAll("[data-watch-symbol]").forEach((item) => {
        item.classList.toggle("is-selected", item === button);
      });
      syncWorkspaceContext();
      showView("overview");
      loadMarketAndAnalysis();
    });
  });
}

function setupWorkspaceContext() {
  syncWorkspaceContext();
  ["symbol-input", "interval-select"].forEach((id) => {
    const element = document.getElementById(id);
    element.addEventListener("input", syncWorkspaceContext);
    element.addEventListener("change", syncWorkspaceContext);
  });
  document.getElementById("settings-theme-toggle").addEventListener("click", () => {
    document.getElementById("theme-toggle").click();
  });
}

function setupLiveLifecycle() {
  window.addEventListener("pagehide", () => stopLiveStream({ render: false }));
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      stopLiveStream({ render: false });
      return;
    }
    const visible = [...document.querySelectorAll("[data-view]")].find((section) => !section.hidden);
    if (visible && CHART_SLOTS[visible.dataset.view]) resumeLiveStream();
  });
}

function setupEvents() {
  document.getElementById("load-button").addEventListener("click", loadMarketAndAnalysis);
  const providerSelect = document.getElementById("provider-select");
  if (providerSelect) {
    providerSelect.addEventListener("change", () => loadMarketAndAnalysis());
  }
  document.getElementById("trade-form").addEventListener("submit", handleTrade);
  document.getElementById("account-reset").addEventListener("click", handleReset);
  setupAccountRefresh();
  setupChat();
  setupBot();
  [
    "toggle-sma-short",
    "toggle-sma-long",
    "toggle-ema",
    "toggle-rsi",
    "toggle-macd",
    "toggle-volume-panel",
    "toggle-atr-panel",
    "toggle-pattern-markers",
  ].forEach((id) => document.getElementById(id).addEventListener("change", redrawCharts));
  setupThemeToggle();
  setupWorkspaceContext();
  setupWatchlist();
  setupNavigation();
  setupLiveLifecycle();
}

export function initDashboard() {
  setupEvents();
  renderLiveStatus("historical");
  renderOverview();
  try {
    state.charts = createCharts({
      priceElement: document.getElementById("price-chart"),
      rsiElement: document.getElementById("rsi-chart"),
      macdElement: document.getElementById("macd-chart"),
      volumeElement: document.getElementById("volume-chart"),
      atrElement: document.getElementById("atr-chart"),
    });
    redrawCharts();
  } catch (error) {
    setText("chart-error", error.message);
  }
  refreshHealth();
  loadMarketAndAnalysis();
  refreshAccount();
  refreshBotStatus();
}
