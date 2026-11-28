// Dashboard controller: browser interaction only; all analysis comes from Python.

import * as api from "../services/api.js";
import {
  applyChartsTheme,
  clearAllCharts,
  createCharts,
  renderAllCharts,
  resizeCharts,
} from "../services/chart.js";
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
} from "../components/ui.js";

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
  return {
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

async function loadMarketAndAnalysis() {
  const requestId = ++loadSequence;
  state.market = null;
  state.analysis = null;
  state.interval = null;
  if (state.charts) clearAllCharts(state.charts);

  setBadge("data-status", "Loading…", "pending");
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
      `Chart: ${sourceLabel(market.source, market.provider_status)}`,
      sourceKind(market.source)
    );
    setText("data-source-detail", sourceNote(market));
    setText(
      "data-note",
      `${market.note} ${market.candles.length} candles loaded. ${analysis.summary}`
    );
    renderAnalysis(analysis, state.interval);
    redrawCharts();
  } catch (error) {
    if (requestId !== loadSequence) return;
    setBadge("data-status", "Request failed", "error");
    setText("data-note", error.message);
    showAnalysisError("Analysis could not be loaded: " + error.message);
  }
}

function sourceKind(source) {
  if (source === "live") return "live";
  if (source === "demo") return "demo";
  return "unavailable";
}

function sourceLabel(source, providerStatus) {
  if (source === "live") {
    return providerStatus === "fallback"
      ? "Public data unavailable · demo fallback"
      : "Public market data (Yahoo Finance)";
  }
  if (source === "demo") {
    return providerStatus === "fallback"
      ? "Demo/simulated data (provider fallback)"
      : "Demo/simulated data";
  }
  return "Data unavailable";
}

function humanSource(source, providerStatus) {
  return sourceLabel(source, providerStatus);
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

function chatMetaFromResponse(response) {
  const meta = [];
  const report = response.report;
  const multi = response.multi_timeframe;
  if (report) meta.push(`${report.symbol} · ${report.interval} · ${report.range}`);
  if (multi) meta.push(`${multi.symbol} · ${multi.intervals.join(", ")} · ${multi.range}`);
  const providerStatus = response.provider_status
    || report?.provider_status
    || (response.source === "demo" ? "fallback" : "ok");
  meta.push(humanSource(response.source, providerStatus));
  const providerError = response.provider_error || report?.provider_error;
  if (providerStatus === "fallback" && providerError) {
    meta.push(`Provider failure: ${providerError}`);
  }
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
  setBadge("chat-status", "Thinking…", "pending");
  setText("chat-feedback", "Sending question to the local chat service…");
  appendChatMessage("chat-messages", { role: "user", content: message });
  input.value = "";

  try {
    const params = currentParams();
    const response = await api.sendChatMessage({
      message,
      symbol: params.symbol,
      interval: params.interval,
      range: params.range,
      ...(state.conversationId ? { conversation_id: state.conversationId } : {}),
    });
    state.conversationId = response.conversation_id;
    appendChatMessage("chat-messages", {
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
    appendChatMessage("chat-messages", {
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
    input.focus();
  }
}

function setupChat() {
  document.getElementById("chat-form").addEventListener("submit", handleChatSubmit);
  document.querySelectorAll("[data-chat-question]").forEach((button) => {
    button.addEventListener("click", () => {
      const input = document.getElementById("chat-input");
      input.value = button.dataset.chatQuestion || "";
      document.getElementById("chat-form").requestSubmit();
    });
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

function setupThemeToggle() {
  const button = document.getElementById("theme-toggle");
  button.addEventListener("click", () => {
    const root = document.documentElement;
    root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark";
    if (state.charts) applyChartsTheme(state.charts);
  });
}

function setupEvents() {
  document.getElementById("load-button").addEventListener("click", loadMarketAndAnalysis);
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
}

export function initDashboard() {
  setupEvents();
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
