// Dashboard controller: browser interaction only; all analysis comes from Python.

import * as api from "../services/api.js";
import {
  applyChartsTheme,
  clearAllCharts,
  createCharts,
  fitCharts,
  renderAllCharts,
  subscribeChartLegend,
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
import { updateOnboardingCompletionSummaries } from "./onboarding.js";
import { refreshPaymentProfiles } from "./payment_profile.js";

const ACCOUNT_TICK_REFRESH_MS = 5000;
const PROVIDER_STATUS_REFRESH_MS = 30000;
const OVERVIEW_INTELLIGENCE_REFRESH_MS = 2 * 60 * 1000;
const OVERVIEW_INTELLIGENCE_STALE_MS = 5 * 60 * 1000;

const state = {
  charts: null,
  market: null,
  analysis: null,
  interval: null,
  conversationId: null,
  chatBusy: false,
  botBusy: false,
  botAction: null,
  botRefreshing: false,
  botRefreshController: null,
  botPolling: null,
  botStatus: null,
  botActivityCount: null,
  demoBusy: false,
  demoAction: null,
  demoPolling: null,
  demoRefreshController: null,
  demoStatus: null,
  demoActivityCount: null,
  account: null,
  recentActivity: [],
  previousSourceLabel: null,
  liveClient: null,
  liveTick: null,
  liveStatus: "historical",
  liveTickCount: 0,
  providerDirectory: { providers: [], statuses: [] },
  providerDirectoryError: null,
  providerStatus: {},
  providerStatusError: null,
  providerStatusFetchedAt: null,
  onboardingStatus: null,
  onboardingProviderId: null,
  marketCatalog: { markets: [], asset_classes: [], provider_count: 0 },
  marketCatalogError: null,
  overviewIntelligenceResult: null,
  overviewIntelligenceError: null,
  overviewIntelligenceLoading: false,
  overviewIntelligenceFetchedAt: null,
  explorer: {
    asset_class: "",
    provider_id: "",
    search: "",
    interval: "",
    range: "1mo",
    limit: 16,
  },
  explorerResult: null,
  explorerError: null,
  explorerLoading: false,
  comparisonSelection: [],
  comparisonResult: null,
  comparisonError: null,
  comparisonLoading: false,
  useMarketsForChat: false,
  accountRefreshing: false,
  accountRefreshPending: false,
  accountRefreshedAt: 0,
  pendingTradeIntent: null,
};

let loadSequence = 0;
let accountRefreshTimer = null;
let liveTickUiFrame = null;
let queuedLiveTickUi = null;
let providerDirectoryLoading = false;
let providerStatusRefreshing = false;
let marketCatalogLoading = false;
let overviewIntelligenceRefreshTimer = null;

function display(value, fallback = "—") {
  return value === null || value === undefined || value === "" ? fallback : String(value);
}

function humanize(value, fallback = "—") {
  return display(value, fallback).replaceAll("_", " ");
}

function makeElement(tag, className = "", text = "") {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== "") element.textContent = String(text);
  return element;
}

function formatPercent(value, fallback = "—") {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return fallback;
  const number = Number(value);
  return `${number >= 0 ? "+" : ""}${number.toFixed(2)}%`;
}

function formatAge(seconds, fallback = "—") {
  if (seconds === null || seconds === undefined || !Number.isFinite(Number(seconds))) return fallback;
  const value = Math.max(0, Number(seconds));
  if (value < 60) return `${Math.round(value)}s ago`;
  if (value < 3600) return `${Math.floor(value / 60)}m ${Math.round(value % 60)}s ago`;
  return `${Math.floor(value / 3600)}h ${Math.floor((value % 3600) / 60)}m ago`;
}

function formatSignedMoney(value) {
  if (
    value === null
    || value === undefined
    || value === ""
    || !Number.isFinite(Number(value))
  ) return "—";
  const amount = Number(value);
  return `${amount >= 0 ? "+" : "-"}${formatMoney(Math.abs(amount))}`;
}

function formatAccountMoney(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) {
    return "Unavailable";
  }
  return formatMoney(value);
}

function formatAccountPnl(value) {
  return value === null || value === undefined || !Number.isFinite(Number(value))
    ? "Unavailable"
    : formatSignedMoney(value);
}

function moneyTone(value) {
  if (value === null || value === undefined || value === "" || !Number.isFinite(Number(value))) {
    return "unavailable";
  }
  const amount = Number(value);
  return amount > 0 ? "positive" : amount < 0 ? "negative" : "zero";
}

// Apply the tone class and keep the textual sign/word as the primary signal.
// ``tone`` lets non-P/L figures (cash, equity) use only the unavailable state.
function setAccountValue(id, text, value = null, { tone = null } = {}) {
  const element = document.getElementById(id);
  if (!element) return;
  const resolvedTone = tone || moneyTone(value);
  element.textContent = text;
  element.classList.remove(
    "value-positive",
    "value-negative",
    "value-zero",
    "value-unavailable",
    "value-neutral"
  );
  element.classList.add(`value-${resolvedTone}`);
  element.dataset.valueState = resolvedTone;
}

function amountTone(value) {
  return moneyTone(value) === "unavailable" ? "unavailable" : "neutral";
}

function accountPnlExplanation(account) {
  const openCount = Number(account.open_position_count ?? account.positions?.length ?? 0);
  const closedCount = Number(account.closed_trade_count ?? 0);
  if (openCount === 0 && closedCount === 0) {
    return "P/L is zero because no open positions or completed simulated trades are recorded. Market movement alone does not change virtual P/L.";
  }
  if (openCount === 0) {
    return "Unrealized P/L is zero because there are no open positions. Realized P/L comes only from completed simulated sells.";
  }
  return "Unrealized P/L applies only to open positions; realized P/L records completed simulated sells.";
}

function accountValuationMessage(account) {
  const openCount = Number(account.open_position_count ?? account.positions?.length ?? 0);
  if (openCount === 0) {
    return "No open positions need a market-price valuation.";
  }
  if (account.valuation_status === "fresh") {
    const source = [account.valuation_provider, valuationLabel(account.valuation_source)]
      .filter(Boolean)
      .join(" · ");
    const age = formatAge(account.valuation_age_seconds, "age unavailable");
    return `Current equity uses fresh public prices from ${source} (${age}).`;
  }
  if (account.valuation_status === "bot_mark") {
    return "Open positions are marked with the latest price used by the bot's completed-candle evaluation. A separate account refresh may show a newer 1-minute market mark.";
  }
  const missing = Number(account.unavailable_position_count ?? 0);
  const missingNote = missing > 0
    ? ` ${missing} of ${openCount} open positions lack a fresh public price.`
    : "";
  if (account.valuation_status === "stale") {
    return `Market prices are stale. Current equity and unrealized P/L are unavailable until fresh prices arrive.${missingNote}`;
  }
  if (account.valuation_status === "unavailable") {
    return `Current market prices are unavailable. Last fills are shown separately and are not treated as current prices.${missingNote}`;
  }
  return "Only recorded fill prices are available; they are not current market prices.";
}

function valuationBadge(account) {
  const status = account?.valuation_status || "last_fill";
  if (status === "fresh") return { text: "Valuation: fresh", kind: "ok" };
  if (status === "stale") return { text: "Valuation: stale", kind: "error" };
  if (status === "unavailable") return { text: "Valuation: unavailable", kind: "error" };
  if (status === "not_required") return { text: "Valuation: not required", kind: "pending" };
  return { text: "Valuation: fill only", kind: "pending" };
}

function renderValuationBadge(id, account) {
  const badge = valuationBadge(account);
  setBadge(id, badge.text, badge.kind);
}

function accountValuationUpdatedText(account) {
  if (!Number(account.open_position_count ?? account.positions?.length ?? 0)) {
    return "No position valuation required.";
  }
  if (account.valuation_status === "bot_mark") {
    return account.valuation_timestamp
      ? `Bot valuation candle: ${formatUtcShort(account.valuation_timestamp)}.`
      : "Bot valuation candle: unavailable.";
  }
  if (!account.valuation_timestamp) return "Last current-price valuation: unavailable.";
  return `Last current-price valuation: ${formatUtcShort(account.valuation_timestamp)} (${formatAge(account.valuation_age_seconds)}).`;
}

const PROVIDER_SELECT_IDS = ["provider-select", "overview-provider-select", "workspace-provider-select"];
const SYMBOL_INPUT_IDS = ["symbol-input", "overview-symbol-input", "workspace-symbol-input"];
const INTERVAL_SELECT_IDS = ["interval-select", "overview-interval-select", "workspace-interval-select"];
const MARKET_LOAD_BUTTON_IDS = ["load-button", "overview-load-button", "workspace-load-button"];

function providerDescriptors() {
  return Array.isArray(state.providerDirectory.providers) ? state.providerDirectory.providers : [];
}

function providerDescriptor(providerIdOrName) {
  const key = String(providerIdOrName || "").trim();
  if (!key) return null;
  return providerDescriptors().find((item) => item.id === key || item.name === key) || null;
}

function providerIds() {
  return providerDescriptors().map((item) => item.id);
}

function liveProviderDescriptors() {
  return providerDescriptors().filter(
    (item) => item.implemented && item.capabilities && item.capabilities.live_ticks
  );
}

function setElementValue(id, value) {
  const element = document.getElementById(id);
  if (element && String(element.value) !== String(value)) element.value = String(value);
}

function hasRegisteredSymbols(descriptor) {
  return Boolean(
    descriptor?.implemented
    && Object.keys(descriptor.supported_symbols || {}).length > 0
  );
}

function updateMarketLoadControls(descriptor) {
  const enabled = hasRegisteredSymbols(descriptor);
  MARKET_LOAD_BUTTON_IDS.forEach((id) => {
    const button = document.getElementById(id);
    if (button) button.disabled = !enabled;
  });
  return enabled;
}

// The backend registry is the only source of provider labels, defaults and the
// display-to-native symbol mapping. A display symbol or a native code resolves;
// anything else stays unsupported and is never replaced by another instrument.
export function resolveSymbolFromRegistry(descriptors, providerId, symbol) {
  const list = Array.isArray(descriptors) ? descriptors : [];
  const descriptor = list.find(
    (item) => item.id === providerId || item.name === providerId
  ) || null;
  if (!descriptor || !descriptor.implemented) {
    return {
      ok: false,
      reason: "UNSUPPORTED PROVIDER",
      alternatives: [],
      descriptor,
    };
  }
  const supported = descriptor.supported_symbols || {};
  const raw = String(symbol || "").trim().toUpperCase();
  const displayMatch = raw
    ? Object.keys(supported).find((display) => display.toUpperCase() === raw)
    : null;
  if (displayMatch) {
    return {
        ok: true,
        symbol: displayMatch,
        nativeSymbol: supported[displayMatch],
        descriptor,
    };
  }
  const nativeMatch = raw
    ? Object.entries(supported).find(
        ([, native]) => String(native).toUpperCase() === raw
      )
    : null;
  if (nativeMatch) {
    return {
      ok: true,
      symbol: nativeMatch[0],
      nativeSymbol: nativeMatch[1],
      descriptor,
    };
  }
  return {
    ok: false,
    reason: "UNSUPPORTED SYMBOL",
    alternatives: Object.keys(supported),
    descriptor,
  };
}

export function defaultsFromRegistry(descriptors) {
  const list = Array.isArray(descriptors) ? descriptors : [];
  const descriptor = list.find(
    (item) => hasRegisteredSymbols(item) && item.capabilities?.live_ticks
  ) || list.find(hasRegisteredSymbols) || null;
  if (!descriptor) return null;
  const defaultInterval = descriptor.default_interval
    || descriptor.timeframes?.[0]
    || descriptor.live_intervals?.[0]
    || "1m";
  const selection = providerSelectionFromRegistry(
    list,
    descriptor.id,
    descriptor.default_symbol,
    defaultInterval
  );
  return {
    providerId: selection.providerId,
    symbol: selection.symbol,
    interval: selection.interval,
    descriptor,
  };
}

export function compatibleSymbolFromRegistry(descriptors, providerId, symbol) {
  const resolved = resolveSymbolFromRegistry(descriptors, providerId, symbol);
  if (resolved.ok) return resolved.symbol;
  const descriptor = resolved.descriptor;
  if (!descriptor || !hasRegisteredSymbols(descriptor)) return "";
  const defaultSymbol = descriptor.default_symbol
    ? resolveSymbolFromRegistry(descriptors, providerId, descriptor.default_symbol)
    : null;
  if (defaultSymbol?.ok) return defaultSymbol.symbol;
  const firstSymbol = Object.keys(descriptor.supported_symbols)[0];
  return resolveSymbolFromRegistry(descriptors, providerId, firstSymbol).symbol || "";
}

export function providerSelectionFromRegistry(descriptors, providerId, symbol, interval) {
  const list = Array.isArray(descriptors) ? descriptors : [];
  const descriptor = list.find(
    (item) => item.id === providerId || item.name === providerId
  ) || null;
  const available = hasRegisteredSymbols(descriptor);
  const nextSymbol = available
    ? compatibleSymbolFromRegistry(list, providerId, symbol)
    : "";
  const supportedIntervals = descriptor?.timeframes?.length
    ? descriptor.timeframes
    : descriptor?.live_intervals || [];
  let nextInterval = interval;
  if (supportedIntervals.length && !supportedIntervals.includes(interval)) {
    nextInterval = supportedIntervals.includes(descriptor.default_interval)
      ? descriptor.default_interval
      : supportedIntervals[0];
  }
  return {
    providerId: descriptor?.id || providerId,
    symbol: nextSymbol,
    interval: nextInterval,
    available,
    descriptor,
  };
}

function resolveProviderSymbol(providerId, symbol) {
  return resolveSymbolFromRegistry(providerDescriptors(), providerId, symbol);
}

function applyRegistryDefaults() {
  const descriptors = providerDescriptors();
  // Validate before touching the selects. A stale backend process may still
  // answer /api/providers with the old schema (no implemented/supported_symbols
  // fields); without this guard every provider was relabelled NOT IMPLEMENTED,
  // which looked like a product defect instead of an outdated server.
  if (!descriptors.some((descriptor) => descriptor.implemented === true)) {
    throw new Error(
      "The backend provider directory is missing implemented-provider details. "
        + "The running API is likely out of date; restart the backend and reload."
    );
  }
  for (const selectId of PROVIDER_SELECT_IDS) {
    const select = document.getElementById(selectId);
    if (!select) continue;
    descriptors.forEach((descriptor) => {
      let option = [...select.options].find((item) => item.value === descriptor.id);
      if (!option) {
        option = document.createElement("option");
        option.value = descriptor.id;
        select.appendChild(option);
      }
      option.textContent = descriptor.implemented
        ? descriptor.name
        : `${descriptor.name} — NOT IMPLEMENTED`;
      option.disabled = descriptor.implemented !== true;
    });
  }

  const defaults = defaultsFromRegistry(descriptors);
  if (!defaults) {
    throw new Error("The backend provider directory has no implemented market-data provider.");
  }
  PROVIDER_SELECT_IDS.forEach((id) => setElementValue(id, defaults.providerId));
  SYMBOL_INPUT_IDS.forEach((id) => setElementValue(id, defaults.symbol));
  INTERVAL_SELECT_IDS.forEach((id) => setElementValue(id, defaults.interval));
  updateMarketLoadControls(defaults.descriptor);
  return defaults.descriptor;
}

// The provider the user chose during onboarding, when there is one. A
// genuinely verified connection wins over a bare selection; neither ever
// implies a broker account or real-money trading.
export function onboardingProviderCandidate(status) {
  return status?.connected_provider_id || status?.selected_provider_id || null;
}

// A saved onboarding choice may drive the workspace charts only when the
// registry descriptor is implemented and actually registers symbols for
// charting. Anything else stays a saved choice only — never a fake chart.
export function chartCapableProviderId(descriptors, providerId) {
  const list = Array.isArray(descriptors) ? descriptors : [];
  const descriptor = list.find(
    (item) => item.id === providerId || item.name === providerId
  ) || null;
  if (!descriptor?.implemented || !hasRegisteredSymbols(descriptor)) return null;
  return descriptor.id;
}

function renderWorkspaceSelectedProvider() {
  const element = document.getElementById("workspace-selected-provider");
  if (!element) return;
  const select = document.getElementById("workspace-provider-select");
  const currentId = select ? select.value : null;
  const descriptor = currentId ? providerDescriptor(currentId) : null;
  const name = descriptor ? descriptor.name : currentId || "workspace default";
  const status = state.onboardingStatus;
  const candidate = onboardingProviderCandidate(status);
  let suffix = "";
  if (status?.status === "completed" && status.connected_provider_id === currentId) {
    suffix = " — connected in your setup (verified read-only market data)";
  } else if (candidate && candidate === currentId) {
    suffix = " — your saved setup choice";
  } else if (candidate && candidate !== currentId) {
    const saved = providerDescriptor(candidate);
    suffix = ` — your saved setup choice is ${saved ? saved.name : candidate}; pick it above to switch back`;
  }
  const notes = [];
  if (currentId === "yahoo-finance") notes.push("historical data only, delayed snapshots");
  if (currentId === "metatrader-4" || currentId === "metatrader-5") {
    notes.push("uses your local terminal/bridge when it is running");
  }
  element.textContent = `Selected market-data provider: ${name}${suffix}${notes.length ? ` (${notes.join("; ")})` : ""}. Trading stays simulated (paper).`;
}

function applyOnboardingProviderToWorkspace(status) {
  const candidate = onboardingProviderCandidate(status);
  if (!candidate) {
    renderWorkspaceSelectedProvider();
    return false;
  }
  const providerId = chartCapableProviderId(providerDescriptors(), candidate);
  if (!providerId) {
    state.onboardingProviderId = candidate;
    renderWorkspaceSelectedProvider();
    return false;
  }
  const selection = providerSelectionFromRegistry(
    providerDescriptors(),
    providerId,
    document.getElementById("symbol-input")?.value || "",
    document.getElementById("interval-select")?.value || ""
  );
  PROVIDER_SELECT_IDS.forEach((id) => setElementValue(id, selection.providerId));
  if (selection.symbol) {
    SYMBOL_INPUT_IDS.forEach((id) => setElementValue(id, selection.symbol));
  }
  if (selection.interval) {
    INTERVAL_SELECT_IDS.forEach((id) => setElementValue(id, selection.interval));
  }
  updateMarketLoadControls(selection.descriptor);
  state.onboardingProviderId = providerId;
  syncOverviewControls();
  syncWorkspaceContext();
  renderWorkspaceSelectedProvider();
  return true;
}

// Best-effort: the saved onboarding choice is a closed-loop per-user
// preference. Any failure (signed out, older backend, offline) keeps the
// registry defaults and the workspace still opens.
async function loadOnboardingProviderPreference() {
  try {
    const status = await api.getOnboardingStatus();
    if (!status || typeof status !== "object") return;
    state.onboardingStatus = status;
    updateOnboardingCompletionSummaries(status);
    applyOnboardingProviderToWorkspace(status);
  } catch {
    renderWorkspaceSelectedProvider();
  }
}

function renderUnsupportedSymbol(reason, alternatives = [], descriptor = null) {
  const providerName = descriptor ? descriptor.name : "selected provider";
  const message = `${reason} · ${providerName}`;
  const detail = alternatives.length
    ? `Valid alternatives: ${alternatives.join(", ")}. No price or historical data was substituted.`
    : "No compatible symbols are currently registered or available for this provider. Chart loading is disabled; no price or historical data was substituted.";
  for (const prefix of ["overview", "market"]) {
    setText(`${prefix}-unsupported-symbol-text`, message);
    setText(`${prefix}-unsupported-symbol-alternatives`, detail);
    const element = document.getElementById(`${prefix}-unsupported-symbol`);
    if (element) element.hidden = false;
  }
}

function clearUnsupportedSymbol() {
  for (const prefix of ["overview", "market"]) {
    setText(`${prefix}-unsupported-symbol-text`, "");
    setText(`${prefix}-unsupported-symbol-alternatives`, "");
    const element = document.getElementById(`${prefix}-unsupported-symbol`);
    if (element) element.hidden = true;
  }
}

function currentParams() {
  const provider = document.getElementById("provider-select");
  return {
    provider: provider ? provider.value : "deriv",
    symbol: document.getElementById("symbol-input").value.trim(),
    interval: document.getElementById("interval-select").value,
    range: document.getElementById("range-select").value,
  };
}

function providerIdLabel(providerId) {
  const descriptor = providerDescriptor(providerId);
  return descriptor ? descriptor.name : display(providerId, "Public market data");
}

function syncOverviewControls() {
  const params = currentParams();
  const provider = document.getElementById("overview-provider-select");
  const symbol = document.getElementById("overview-symbol-input");
  const interval = document.getElementById("overview-interval-select");
  if (provider && provider.value !== params.provider) provider.value = params.provider;
  if (symbol && symbol.value !== params.symbol) symbol.value = params.symbol;
  if (interval && interval.value !== params.interval) interval.value = params.interval;
}

function setBotFeedback(message) {
  setText("bot-feedback", message);
  setText("overview-bot-feedback", message);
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
  if (charts) requestAnimationFrame(() => fitCharts(charts, visible));
  if (state.market && charts) {
    renderAllCharts(charts, {
      market: state.market,
      analysis: state.analysis || {},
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
  renderAnalysisBriefs(analysis, interval);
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
  renderAnalysisBriefs(null, state.interval);
}

function liveTarget(market) {
  if (!market || market.source !== "live" || market.provider_status !== "ok") {
    return null;
  }
  const resolved = resolveProviderSymbol(market.provider, market.symbol);
  if (!resolved.ok || !resolved.descriptor.implemented) return null;
  if (!resolved.descriptor.capabilities?.live_ticks) return null;
  if (!(resolved.descriptor.live_intervals || []).includes(market.interval)) return null;
  return {
    symbol: resolved.symbol,
    providerSymbol: resolved.nativeSymbol,
    interval: market.interval,
    provider: resolved.descriptor.name,
    providerId: resolved.descriptor.id,
    baseUrl: api.backendBaseUrl,
  };
}

function renderWorkspaceMarket(detail = {}) {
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
  const market = state.market;
  const latestCandle = market?.candles?.length ? market.candles[market.candles.length - 1] : null;
  const tick = state.liveStatus === "live" ? state.liveTick : null;
  const quote = tick ? tick.quote : latestCandle?.close;
  const updated = detail.lastTickAt || tick?.received_at || market?.fetched_at || latestCandle?.time;
  const source = tick
    ? `${providerLabel(tick.provider || market?.provider || "Public market data")} (live tick)`
    : market
      ? sourceLabel(market.source, market.provider_status, market.provider, market.data_stale)
      : "—";

  setText("workspace-market-symbol", market?.symbol || "—");
  setText("workspace-market-price", formatNumber(quote, 2));
  setText("workspace-market-source", source);
  setText("workspace-market-time", formatUtcShort(updated));
  setBadge(
    "workspace-live-badge",
    labels[state.liveStatus] || "Unavailable",
    kinds[state.liveStatus] || "error"
  );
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
  renderWorkspaceMarket(detail);
  renderOverviewChartMeta(detail);
  // Provider cards must follow the same status as the chart, including when a
  // stream stops, so they never keep claiming that live ticks are arriving.
  renderOverviewProviderStatus();
  renderOverviewIntelligence();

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
  const provider = tick.provider || state.market?.provider || "Public market data";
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
  state.liveTickCount += 1;
  queuedLiveTickUi = frame;
  if (liveTickUiFrame !== null) return;
  const sequence = loadSequence;
  const requestFrame = globalThis.requestAnimationFrame || ((callback) => setTimeout(callback, 0));
  liveTickUiFrame = requestFrame(() => {
    liveTickUiFrame = null;
    const latestTick = queuedLiveTickUi;
    queuedLiveTickUi = null;
    if (!latestTick || sequence !== loadSequence || state.liveTick !== latestTick) return;
    renderAcceptedLiveTick(latestTick);
  });
}

function renderAcceptedLiveTick(frame) {
  renderOverviewProviderStatus();
  setText("overview-price", formatNumber(frame.quote, 2));
  setText("overview-market-price", formatNumber(frame.quote, 2));
  renderOverviewChartMeta({ lastTickAt: frame.received_at });
  requestAccountRefresh();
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

// A provider switch or an explicit reload must retire the previous socket and
// every stale quote before a new feed is allowed to claim LIVE on the chart.
function resetMarketDataState({ render = true } = {}) {
  stopLiveStream({ render: false });
  state.market = null;
  state.analysis = null;
  state.interval = null;
  state.liveTick = null;
  state.liveTickCount = 0;
  if (state.charts) clearAllCharts(state.charts);
  clearUnsupportedSymbol();
  setBadge("data-status", "Loading…", "pending");
  setSourceBadge("data-source", "Chart: checking source…", "unavailable");
  setText("data-source-detail", "Loading source details…");
  setText("data-note", "Loading historical candles from the selected provider…");
  setText("chart-error", "");
  setText("workspace-chart-error", "");
  if (render) {
    renderLiveStatus("connecting", { message: "Loading historical candles…" });
    renderOverview();
    renderWorkspaceMarket();
  }
}

function marketLoadErrorMessage(error, params) {
  const provider = providerDescriptor(params.provider)?.name || params.provider || "Selected provider";
  const detail = error instanceof Error ? error.message : String(error || "Unknown error");
  if (detail.toLowerCase().startsWith(String(provider).toLowerCase())) return detail;
  return `${provider} historical data for ${params.symbol} could not be loaded: ${detail}`;
}

function analysisMatchesMarket(analysis, market) {
  return Boolean(
    analysis
    && analysis.symbol === market.symbol
    && analysis.interval === market.interval
    && analysis.source === market.source
    && analysis.provider === market.provider
    && Boolean(analysis.data_stale) === Boolean(market.data_stale)
  );
}

async function loadMarketAndAnalysis() {
  const requestId = ++loadSequence;
  const previousSourceLabel = state.market
    ? sourceLabel(
      state.market.source,
      state.market.provider_status,
      state.market.provider,
      state.market.data_stale
    )
    : null;
  resetMarketDataState();
  const params = currentParams();
  try {
    const resolved = resolveProviderSymbol(params.provider, params.symbol);
    if (!resolved.ok) {
      showSelectionError(resolved.reason, params.symbol, resolved.descriptor, resolved.alternatives);
      return;
    }
    const requestParams = { ...params, symbol: resolved.symbol };
    const analysisPromise = Promise.resolve()
      .then(() => api.getAnalysis(requestParams))
      .then(
        (analysis) => ({ analysis }),
        (error) => ({ error })
      );
    const market = await api.getMarketData(requestParams);
    if (requestId !== loadSequence) return;

    state.market = market;
    state.interval = market.interval;

    setBadge(
      "data-status",
      `${market.symbol} · ${market.interval}`,
      market.data_stale ? "error" : market.source === "live" ? "ok" : "pending"
    );
    setSourceBadge(
      "data-source",
      `Chart: ${sourceLabel(market.source, market.provider_status, market.provider, market.data_stale)}`,
      sourceKind(market.source, market.data_stale)
    );
    setText("data-source-detail", sourceNote(market));
    setText(
      "data-note",
      `${market.note} ${market.candles.length} historical candles loaded.`
    );
    showAnalysisError("Historical candles loaded; analysis is still loading.");
    const nextSourceLabel = sourceLabel(
      market.source,
      market.provider_status,
      market.provider,
      market.data_stale
    );
    if (previousSourceLabel && previousSourceLabel !== nextSourceLabel) {
      pushRecentActivity(`Market source changed to ${nextSourceLabel}.`);
    } else {
      pushRecentActivity(`Historical candles loaded for ${market.symbol} · ${market.interval} from ${nextSourceLabel}.`);
    }
    state.previousSourceLabel = nextSourceLabel;
    renderOverview();
    syncWorkspaceContext();
    renderWorkspaceMarket();
    redrawCharts();
    startLiveStream(market);

    const analysisResult = await analysisPromise;
    if (requestId !== loadSequence) return;
    if (analysisResult.error) {
      const provider = providerDescriptor(params.provider)?.name || params.provider;
      showAnalysisError(
        `${provider} analysis is unavailable: ${analysisResult.error.message || "The backend returned an error."}`
      );
      renderOverview();
      return;
    }
    if (!analysisMatchesMarket(analysisResult.analysis, market)) {
      showAnalysisError("Analysis response did not match the selected historical market.");
      renderOverview();
      return;
    }
    state.analysis = analysisResult.analysis;
    renderAnalysis(state.analysis, state.interval);
    setText(
      "data-note",
      `${market.note} ${market.candles.length} historical candles loaded. ${state.analysis.summary}`
    );
    renderOverview();
    redrawCharts();
  } catch (error) {
    if (requestId !== loadSequence) return;
    const message = marketLoadErrorMessage(error, params);
    setBadge("data-status", "Request failed", "error");
    setSourceBadge("data-source", "Chart: unavailable", "unavailable");
    setText("data-source-detail", "Historical source verification failed.");
    setText("data-note", message);
    setText("chart-error", message);
    setText("workspace-chart-error", `Chart unavailable: ${message}`);
    renderLiveStatus("unavailable", {
      message: "Historical data could not be loaded; no live tick stream was started.",
    });
    showAnalysisError(message);
    pushRecentActivity("Historical market data could not be loaded.");
    renderOverview();
  }
}

function sourceKind(source, dataStale = false) {
  if (dataStale && source === "live") return "unavailable";
  if (source === "live") return "live";
  if (source === "demo") return "demo";
  return "unavailable";
}

function providerLabel(provider) {
  const descriptor = providerDescriptor(provider);
  if (descriptor) return descriptor.name;
  if (provider === "Deriv public market data") return "Deriv public market data";
  if (provider === "Kraken public market data") return "Kraken public market data";
  if (provider === "Yahoo Finance") return "Public market data (Yahoo Finance)";
  if (provider === "Demo data") return "Demo/simulated data";
  return provider || "Public market data";
}

function sourceLabel(source, providerStatus, provider, dataStale = false) {
  if (source === "live") {
    const label = providerLabel(provider);
    if (dataStale) return `Stale historical data · ${label}`;
    return providerStatus === "fallback" ? `${label} (fallback)` : label;
  }
  if (source === "demo") {
    return providerStatus === "fallback"
      ? "Demo/simulated data (provider fallback)"
      : "Demo/simulated data";
  }
  return "Data unavailable";
}

function humanSource(source, providerStatus, provider, dataStale = false) {
  return sourceLabel(source, providerStatus, provider, dataStale);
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
  if (data.data_stale) {
    parts.push("The latest historical candle is stale and is not a current market observation.");
  }
  const providerId = providerDescriptor(data.provider)?.id;
  if (providerId === "deriv") {
    parts.push("Deriv candles have no volume, so volume indicators are unavailable.");
  }
  if (providerId === "kraken") {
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

function clipText(value, limit = 140, fallback = "—") {
  const text = display(value, fallback);
  return text.length > limit ? `${text.slice(0, limit - 1)}…` : text;
}

function marketConnectionLabel(market) {
  if (!market) return "—";
  if (market.provider_status === "fallback") return "Fallback";
  if (market.provider_status === "unavailable") return "Unavailable";
  if (market.source === "demo") return "Simulated data";
  if (market.source === "live") return "Public source OK";
  return "Data unavailable";
}

// Overview describes the one real lightweight-charts instance reparented into
// #overview-chart-slot. No SVG or simulated price series is rendered here.
function renderOverviewChartMeta(detail = {}) {
  const market = state.market;
  const latest = market?.candles?.length ? market.candles[market.candles.length - 1] : null;
  const tick = state.liveStatus === "live" ? state.liveTick : null;
  const quote = tick ? tick.quote : latest?.close;
  const provider = tick?.provider || market?.provider || currentParams().provider;
  const statusLabels = {
    connecting: "Connecting",
    live: "Live",
    historical: "Historical",
    reconnecting: "Reconnecting",
    stale: "Stale",
    disconnected: "Disconnected",
    unavailable: "Unavailable",
  };
  const statusKinds = {
    live: "ok",
    connecting: "pending",
    reconnecting: "pending",
    historical: "pending",
    disconnected: "pending",
    stale: "error",
    unavailable: "error",
  };
  const status = state.liveStatus;
  const updated = detail.lastTickAt || tick?.received_at || market?.fetched_at || latest?.time;

  setBadge(
    "overview-chart-live-badge",
    statusLabels[status] || "Unavailable",
    statusKinds[status] || "error"
  );
  const panel = document.getElementById("overview-chart-meta");
  if (panel) panel.dataset.state = status;
  setText("overview-market-instrument", display(market?.symbol, "—"));
  setText("overview-market-timeframe", display(market?.interval, "—"));
  setText("overview-market-price", formatNumber(quote, 2));
  setText("overview-market-provider", providerIdLabel(provider));
  setText(
    "overview-market-connection",
    tick ? "Live tick" : marketConnectionLabel(market)
  );
  setText("overview-chart-updated", formatUtcShort(updated));
  setText("overview-chart-ticks", String(state.liveTickCount));

  let detailText = "Waiting for market data…";
  if (status === "connecting") {
    detailText = "Loading real historical candles from the selected provider.";
  } else if (status === "live" && tick) {
    detailText = `${providerIdLabel(provider)} validated tick at ${formatUtcShort(
      tick.received_at
    )}. It updates the current candle; indicators stay on completed candles.`;
  } else if (status === "stale") {
    detailText = "The last validated tick is stale. Waiting for fresh market data before trusting live prices.";
  } else if (status === "unavailable") {
    detailText = detail.message || "The selected provider is unavailable. No live ticks are starting.";
  } else if (market) {
    detailText = `Historical candles are shown. ${sourceNote(market)}`;
  }
  setText("overview-preview-detail", clipText(detailText.trim(), 260, detailText));
}

function renderAnalysisBriefs(analysis, interval) {
  const trend = display(
    analysis?.trend?.direction,
    analysis ? "unavailable" : "—"
  ).toUpperCase();
  const observations = clipText(
    analysis?.explanations?.observations || analysis?.summary,
    180,
    analysis ? "No observation available." : "—"
  );
  const source = analysis
    ? sourceLabel(
      analysis.source,
      analysis.provider_status,
      analysis.provider,
      analysis.data_stale
    )
    : "Data unavailable";
  const snapshot = analysis ? formatUtcShort(analysis.fetched_at) : "—";
  const symbol = display(analysis?.symbol, "—");

  setText("overview-analysis-instrument", symbol);
  setText("overview-analysis-trend", trend);
  setText("overview-analysis-observations", observations);
  setText("overview-analysis-source", source);
  setText("overview-analysis-time", snapshot);

  setText("analysis-brief-instrument", symbol || display(state.market?.symbol, "—"));
  setText("analysis-brief-trend", trend);
  setText("analysis-brief-observations", observations);
  setText("analysis-brief-time", snapshot);
  setBadge(
    "analysis-brief-source",
    source,
    analysis?.data_stale ? "error" : analysis?.source === "live" ? "ok" : "pending"
  );

  setText("workspace-analysis-instrument", symbol || display(state.market?.symbol, "—"));
  setText("workspace-analysis-trend", trend);
  setText("workspace-analysis-observations", observations || display(interval, "—"));
}

function pushRecentActivity(message) {
  state.recentActivity.unshift({ time: new Date().toISOString(), message });
  state.recentActivity = state.recentActivity.slice(0, 6);
}

function renderOverview() {
  const market = state.market;
  const analysis = state.analysis;
  const account = state.account;
  const bot = state.botStatus;
  const latest = market?.candles?.length ? market.candles[market.candles.length - 1] : null;
  const quote = state.liveTick && state.liveStatus === "live"
    ? state.liveTick.quote
    : latest?.close;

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
  setText("overview-price", formatNumber(quote, 2));
  setText(
    "overview-source",
    state.liveTick && state.liveStatus === "live"
      ? `${providerLabel(state.liveTick.provider || market?.provider || "Public market data")} (live tick)`
      : market
        ? sourceLabel(market.source, market.provider_status, market.provider, market.data_stale)
        : "Data source pending"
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

  setText("overview-market-instrument", display(market?.symbol, "—"));
  setText("overview-market-timeframe", display(market?.interval, "—"));
  setText("overview-market-price", formatNumber(quote, 2));
  setText("overview-market-provider", market ? providerLabel(market.provider) : "Data unavailable");
  setText("overview-market-connection", marketConnectionLabel(market));
  setText(
    "overview-preview-detail",
    market
      ? clipText(
          [
            `Newest candle: ${completionLabel(market.latest_candle_complete)}.`,
            sourceNote(market),
            `${market.candles.length} candles in the preview.`,
          ].filter(Boolean).join(" "),
          220,
          "Market details unavailable."
        )
      : "Waiting for market data…"
  );
  renderOverviewChartMeta();

  setText("overview-account-starting", account ? formatMoney(account.starting_balance) : "—");
  setText("overview-account-cash", account ? formatMoney(account.cash) : "—");
  setAccountValue(
    "overview-account-available",
    account ? formatMoney(account.available_balance ?? account.cash) : "—",
    account ? account.available_balance ?? account.cash : null,
    { tone: account ? amountTone(account.available_balance ?? account.cash) : "unavailable" }
  );
  setAccountValue(
    "overview-account-equity",
    account ? formatAccountMoney(account.total_equity) : "—",
    account ? account.total_equity : null,
    { tone: account ? amountTone(account.total_equity) : "unavailable" }
  );
  setAccountValue(
    "overview-account-total-pnl",
    account ? formatAccountPnl(account.total_pnl) : "—",
    account ? account.total_pnl : null
  );
  setAccountValue(
    "overview-account-realized",
    account ? formatAccountPnl(account.total_realized_pnl) : "—",
    account ? account.total_realized_pnl : null
  );
  setAccountValue(
    "overview-account-unrealized",
    account ? formatAccountPnl(account.total_unrealized_pnl) : "—",
    account ? account.total_unrealized_pnl : null
  );
  setText("overview-account-open", account ? String(account.open_position_count ?? (account.positions || []).length) : "—");
  setText("overview-account-closed", account ? String(account.closed_trade_count ?? 0) : "—");
  setText(
    "overview-account-explanation",
    account ? accountPnlExplanation(account) : "Loading saved virtual account activity…"
  );
  setText(
    "overview-account-note",
    !account
      ? "Loading the saved paper account…"
      : accountValuationMessage(account)
  );
  setText(
    "overview-account-updated",
    account ? accountValuationUpdatedText(account) : "Last current-price valuation: —"
  );
  if (account) {
    renderValuationBadge("overview-account-valuation-badge", account);
  } else {
    setBadge("overview-account-valuation-badge", "Valuation: loading", "pending");
  }

  const botStatus = display(bot?.status, "Stopped");
  setBadge("overview-bot-status", botStatus, botBadgeKind(botStatus));
  setText(
    "overview-bot-market",
    bot?.current_symbol
      ? `${bot.current_symbol} · ${display(bot.current_interval, "—")}`
      : "Not started"
  );
  setText("overview-bot-session-pnl", bot ? formatSignedMoney(bot.session_pnl) : "—");
  setText(
    "overview-bot-loss-limit",
    bot?.settings?.max_session_loss !== undefined
      ? formatMoney(bot.settings.max_session_loss)
      : "—"
  );
  setText("overview-bot-open", bot ? String((bot.open_positions || []).length) : "—");
  setText("overview-manual-balance", account ? formatMoney(account.cash) : "—");
  setText("overview-manual-open", account ? String(account.open_position_count ?? (account.positions || []).length) : "—");
  setText("overview-manual-realized", account ? formatSignedMoney(account.total_realized_pnl) : "—");
  setText(
    "overview-manual-activity",
    state.recentActivity.length ? clipText(state.recentActivity[0].message, 90, "No activity yet.") : "No activity yet."
  );

  renderAnalysisBriefs(analysis, state.interval);
  renderOverviewProviderStatus();
  renderOverviewIntelligence();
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

  const provider = document.getElementById("workspace-provider-select");
  const symbol = document.getElementById("workspace-symbol-input");
  const interval = document.getElementById("workspace-interval-select");
  if (provider && provider.value !== params.provider) provider.value = params.provider;
  if (symbol && symbol.value !== params.symbol) symbol.value = params.symbol;
  if (interval && interval.value !== params.interval) interval.value = params.interval;

  const tradeSymbol = document.getElementById("trade-symbol");
  if (tradeSymbol) tradeSymbol.value = params.symbol;
  syncOverviewControls();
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
export function buildChatPayload(
  message,
  selected = {},
  conversationId = null,
  context = {}
) {
  const payload = { message };
  const symbol = explicitChatSymbol(message) || selected.symbol;
  const typedInterval = explicitChatInterval(message);
  const interval = typedInterval === undefined ? selected.interval : typedInterval;
  const range = explicitChatRange(message) || selected.range;
  if (symbol) payload.symbol = symbol;
  if (interval) payload.interval = interval;
  if (range) payload.range = range;
  if (conversationId) payload.conversation_id = conversationId;

  // The explorer selection is an explicit multi-market context. It is sent only
  // when the user opts in, and every row keeps its provider, timeframe and range.
  const markets = Array.isArray(context.markets) ? context.markets : [];
  if (context.useMarkets && markets.length > 0) {
    payload.markets = markets.slice(0, 6).map((item) => ({
      provider_id: item.provider_id,
      symbol: item.symbol,
      ...(item.interval ? { interval: item.interval } : {}),
      ...(item.range ? { range: item.range } : {}),
    }));
  }
  return payload;
}

export function chatMetaFromResponse(response) {
  const comparison = response.market_comparison;
  if (comparison) {
    const meta = [
      `Comparison: ${comparison.items?.length || 0} market(s), ${new Set(
        (comparison.items || []).map((item) => item.provider_id)
      ).size} independent provider(s)`,
    ];
    (comparison.items || []).forEach((item) => {
      meta.push(
        `${item.symbol} via ${item.provider} [${item.provider_id}] · candle ${formatUtcShort(
          item.candle_time
        )} · fetched ${formatUtcShort(item.fetched_at)} · freshness ${formatAge(
          item.freshness_seconds
        )}`
      );
    });
    (comparison.failures || []).forEach((item) => {
      meta.push(`Unavailable: ${item.provider_id}/${item.symbol} — ${item.reason}`);
    });
    meta.push("Prices were not blended; missing data is not a neutral signal.");
    return meta;
  }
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
  const sourceText = humanSource(
    response.source,
    providerStatus,
    provider,
    Boolean(response.data_stale || report?.data_stale)
  );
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

export function chatEvidenceFromResponse(response) {
  if (response.market_comparison) {
    const comparison = response.market_comparison;
    const evidence = (comparison.items || []).map((item) => ({
      category: "provider evidence",
      label: `${item.symbol} via ${item.provider} [${item.provider_id}]`,
      detail: [
        item.close === null || item.close === undefined
          ? "price unavailable"
          : `close ${formatNumber(item.close, 2)}`,
        `change ${formatPercent(item.change_percent)} over ${item.range}`,
        `candle ${formatUtcShort(item.candle_time)}`,
        `fetched ${formatUtcShort(item.fetched_at)}`,
        sourceLabel(item.source, item.provider_status, item.provider, item.data_stale),
        item.evidence_summary,
      ].filter(Boolean).join(" · "),
    }));
    (comparison.failures || []).forEach((item) => {
      evidence.push({
        category: "missing data",
        label: `${item.provider_id}/${item.symbol}`,
        detail: `${item.reason}. No substitute price was used.`,
      });
    });
    return evidence;
  }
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
    const useMarkets = Boolean(document.getElementById("chat-use-markets")?.checked);
    const response = await api.sendChatMessage(
      buildChatPayload(message, currentParams(), state.conversationId, {
        useMarkets,
        markets: useMarkets ? state.comparisonSelection : [],
      })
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
    if (response.market_comparison) {
      const compared = response.market_comparison;
      const failed = compared.failures?.length || 0;
      setBadge(
        "chat-status",
        compared.items?.length ? (failed ? "Compared · partial" : "Compared") : "No usable markets",
        compared.items?.length ? (failed ? "pending" : "ok") : "error"
      );
      setText(
        "chat-feedback",
        failed
          ? `Compared ${compared.items.length} market(s); ${failed} were unavailable and are listed with the answer. No price was substituted.`
          : `Compared ${compared.items.length} market(s) using provider-attributed historical snapshots. Values may be delayed; no prices were blended.`
      );
    }
    if (!response.market_comparison) {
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
    }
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

function valuationLabel(source) {
  return humanize(source || "last_fill", "last fill");
}

function valuationStatusLabel(status) {
  if (status === "fresh") return "✓ Fresh";
  if (status === "stale") return "⚠ Stale";
  if (status === "unavailable") return "⚠ Unavailable";
  if (status === "not_required") return "Not required";
  return "Fill only";
}

function priceTone(row) {
  return row.current_price === null || row.current_price === undefined
    ? "unavailable"
    : "neutral";
}

function accountPositionColumns() {
  return [
    { label: "Symbol", key: "symbol" },
    {
      label: "Side",
      key: "direction",
      render: (row) => humanize(row.direction || "long", "long").toUpperCase(),
    },
    { label: "Qty", key: "quantity", render: (row) => formatNumber(row.quantity, 4) },
    {
      label: "Avg entry",
      key: "average_entry_price",
      render: (row) => formatMoney(row.average_entry_price),
    },
    {
      label: "Current",
      key: "current_price",
      render: (row) => formatAccountMoney(row.current_price),
      tone: priceTone,
    },
    {
      label: "Mark",
      key: "current_price_source",
      render: (row) => row.valuation_provider
        ? `${row.valuation_provider} · ${valuationLabel(row.current_price_source)}`
        : valuationLabel(row.current_price_source),
    },
    {
      label: "Price status",
      key: "valuation_status",
      render: (row) => valuationStatusLabel(row.valuation_status),
      tone: (row) => (
        row.valuation_status === "fresh"
          ? "positive"
          : row.valuation_status === "last_fill" || row.valuation_status === "not_required"
            ? "neutral"
            : "unavailable"
      ),
    },
    {
      label: "Price time (UTC)",
      key: "valuation_timestamp",
      render: (row) => row.valuation_timestamp
        ? formatUtcShort(row.valuation_timestamp)
        : "Unavailable",
    },
    {
      label: "Price note",
      key: "price_note",
      render: (row) => row.price_note
        || (row.valuation_status === "fresh"
          ? "Fresh public market price"
          : "Current market price unavailable"),
    },
    {
      label: "Unrealized P/L",
      key: "unrealized_pnl",
      render: (row) => formatAccountPnl(row.unrealized_pnl),
      tone: (row) => moneyTone(row.unrealized_pnl),
    },
  ];
}

function accountTradeColumns() {
  return [
    { label: "#", key: "id" },
    { label: "Symbol", key: "symbol" },
    { label: "Side", key: "side" },
    { label: "Qty", key: "quantity", render: (row) => formatNumber(row.quantity, 4) },
    { label: "Fill", key: "price", render: (row) => formatMoney(row.price) },
    {
      label: "Entry",
      key: "entry_price",
      render: (row) => (row.entry_price === null || row.entry_price === undefined ? "—" : formatMoney(row.entry_price)),
    },
    {
      label: "Exit",
      key: "exit_price",
      render: (row) => (row.exit_price === null || row.exit_price === undefined ? "—" : formatMoney(row.exit_price)),
    },
    {
      label: "Realized P/L",
      key: "realized_pnl",
      render: (row) => (row.realized_pnl === null || row.realized_pnl === undefined ? "—" : formatSignedMoney(row.realized_pnl)),
      tone: (row) => (
        row.realized_pnl === null || row.realized_pnl === undefined
          ? ""
          : moneyTone(row.realized_pnl)
      ),
    },
    { label: "Time (UTC)", key: "time", render: (row) => String(row.time).slice(0, 19).replace("T", " ") },
  ];
}

function renderPerformance(account, prefix) {
  const performance = account.performance || {};
  const noteId = prefix === "account"
    ? "account-performance-note"
    : prefix === "history"
      ? "history-note"
      : "workspace-analytics-note";
  const curvePoints = Array.isArray(performance.equity_curve)
    ? (prefix === "history" ? performance.equity_curve : performance.equity_curve.slice(-8))
    : [];
  const curve = curvePoints.map((point) => ({
    time: String(point.time).slice(0, 19).replace("T", " "),
    label: humanize(point.label, "point"),
    equity: formatMoney(point.equity),
    realized: formatSignedMoney(point.realized_pnl),
    unrealized: formatSignedMoney(point.unrealized_pnl),
    realizedValue: point.realized_pnl,
    unrealizedValue: point.unrealized_pnl,
  }));

  setText(
    `${prefix}-win-rate`,
    Number.isFinite(Number(performance.win_rate)) ? `${formatNumber(performance.win_rate, 1)}%` : "—"
  );
  setAccountValue(`${prefix}-largest-gain`, formatAccountPnl(performance.largest_gain), performance.largest_gain);
  setAccountValue(`${prefix}-largest-loss`, formatAccountPnl(performance.largest_loss), performance.largest_loss);
  setAccountValue(`${prefix}-realized-total`, formatAccountPnl(account.total_realized_pnl), account.total_realized_pnl);

  renderTable(
    `${prefix}-equity-curve`,
    [
      { label: "Time (UTC)", key: "time" },
      { label: "Point", key: "label" },
      { label: "Equity", key: "equity" },
      { label: "Realized", key: "realized", tone: (row) => moneyTone(row.realizedValue) },
      { label: "Unrealized", key: "unrealized", tone: (row) => moneyTone(row.unrealizedValue) },
    ],
    curve,
    "No recorded fills yet. Equity remains at the starting balance."
  );

  if (prefix === "workspace") {
    const history = Array.isArray(performance.realized_pnl_history)
      ? performance.realized_pnl_history.map((point) => ({
          time: String(point.time).slice(0, 19).replace("T", " "),
          symbol: point.symbol,
          entry: formatMoney(point.entry_price),
          exit: formatMoney(point.exit_price),
          trade: formatSignedMoney(point.trade_realized_pnl),
          cumulative: formatSignedMoney(point.cumulative_realized_pnl),
          tradeValue: point.trade_realized_pnl,
          cumulativeValue: point.cumulative_realized_pnl,
        }))
      : [];
    renderTable(
      "workspace-realized-history-table",
      [
        { label: "Time (UTC)", key: "time" },
        { label: "Symbol", key: "symbol" },
        { label: "Entry", key: "entry" },
        { label: "Exit", key: "exit" },
        { label: "Trade P/L", key: "trade", tone: (row) => moneyTone(row.tradeValue) },
        { label: "Cumulative", key: "cumulative", tone: (row) => moneyTone(row.cumulativeValue) },
      ],
      history,
      "No closed simulated trades yet."
    );
    const empty = document.getElementById("workspace-analytics-empty");
    if (empty) empty.hidden = Boolean(performance.has_closed_trades) || Number(account.closed_trade_count) > 0;
  }

  const note = performance.note || "";
  setText(
    noteId,
    note || "Analytics are derived from recorded simulated fills; no results are invented."
  );
}

function renderAccount(account) {
  state.account = account;

  setText("account-starting", formatMoney(account.starting_balance));
  setText("account-cash", formatMoney(account.cash));
  setAccountValue(
    "account-available",
    formatMoney(account.available_balance ?? account.cash),
    account.available_balance ?? account.cash,
    { tone: amountTone(account.available_balance ?? account.cash) }
  );
  setAccountValue(
    "account-equity",
    formatAccountMoney(account.total_equity),
    account.total_equity,
    { tone: amountTone(account.total_equity) }
  );
  setAccountValue("account-unrealized", formatAccountPnl(account.total_unrealized_pnl), account.total_unrealized_pnl);
  setAccountValue("account-realized", formatAccountPnl(account.total_realized_pnl), account.total_realized_pnl);
  setAccountValue("account-total-pnl", formatAccountPnl(account.total_pnl), account.total_pnl);
  setText("account-open-count", String(account.open_position_count ?? (account.positions || []).length));
  setText("account-closed-count", String(account.closed_trade_count ?? 0));
  setText("account-epoch", String(account.account_epoch ?? 1));
  setText("account-pnl-explanation", accountPnlExplanation(account));
  setText("account-valuation-note", accountValuationMessage(account));
  setText("account-valuation-updated", accountValuationUpdatedText(account));
  renderValuationBadge("account-valuation-badge", account);
  setSourceBadge(
    "account-source",
    `Last fill source: ${humanSource(account.last_price_source)}`,
    sourceKind(account.last_price_source)
  );

  setAccountValue(
    "workspace-equity",
    formatAccountMoney(account.total_equity),
    account.total_equity,
    { tone: amountTone(account.total_equity) }
  );
  setAccountValue(
    "workspace-available",
    formatMoney(account.available_balance ?? account.cash),
    account.available_balance ?? account.cash,
    { tone: amountTone(account.available_balance ?? account.cash) }
  );
  setAccountValue("workspace-unrealized", formatAccountPnl(account.total_unrealized_pnl), account.total_unrealized_pnl);
  setAccountValue("workspace-realized", formatAccountPnl(account.total_realized_pnl), account.total_realized_pnl);
  setAccountValue("workspace-total-pnl", formatAccountPnl(account.total_pnl), account.total_pnl);
  setText("workspace-open-count", String(account.open_position_count ?? (account.positions || []).length));
  setText("workspace-closed-count", String(account.closed_trade_count ?? 0));
  setText("workspace-account-epoch", String(account.account_epoch ?? 1));
  setText(
    "workspace-valuation-source",
    account.valuation_status === "fresh"
      ? `${humanize(account.valuation_status)} · ${valuationLabel(account.valuation_source)}`
      : humanize(account.valuation_status || "unavailable")
  );
  setText("workspace-balance-note", accountValuationMessage(account));
  setText("workspace-valuation-updated", accountValuationUpdatedText(account));
  setText("workspace-pnl-explanation", accountPnlExplanation(account));

  setAccountValue(
    "history-equity",
    formatAccountMoney(account.total_equity),
    account.total_equity,
    { tone: amountTone(account.total_equity) }
  );
  setAccountValue("history-total-pnl", formatAccountPnl(account.total_pnl), account.total_pnl);
  setAccountValue("history-realized", formatAccountPnl(account.total_realized_pnl), account.total_realized_pnl);
  setAccountValue("history-unrealized", formatAccountPnl(account.total_unrealized_pnl), account.total_unrealized_pnl);
  setText("history-open", String(account.open_position_count ?? (account.positions || []).length));
  setText("history-closed", String(account.closed_trade_count ?? 0));
  setText(
    "history-valuation",
    `${valuationStatusLabel(account.valuation_status)} · ${valuationLabel(account.valuation_source)}`
  );

  const positions = account.positions || [];
  const trades = account.trades || [];
  renderTable(
    "positions-table",
    accountPositionColumns(),
    positions,
    "No virtual positions yet. Try a simulated buy below."
  );
  renderTable(
    "workspace-positions-table",
    accountPositionColumns(),
    positions,
    "No open virtual positions. The ledger is empty until a simulated buy is recorded."
  );
  renderTable(
    "trades-table",
    accountTradeColumns(),
    trades,
    "No simulated trades yet."
  );
  renderTable(
    "workspace-trades-table",
    accountTradeColumns(),
    [...trades].reverse().slice(0, 8),
    "No simulated fills yet."
  );
  renderTable(
    "history-trades-table",
    accountTradeColumns(),
    [...trades].reverse(),
    "No simulated fills have been recorded yet."
  );

  renderPerformance(account, "account");
  renderPerformance(account, "workspace");
  renderPerformance(account, "history");
  renderList("risk-notes", account.risk_notes || [], "");
  renderOverview();
}

// Ticks arrive far more often than the marked-price endpoint should be called.
// Coalesce them into one bounded read so positions are revalued without polling
// the backend on every socket message.
function requestAccountRefresh({ force = false } = {}) {
  if (state.accountRefreshing) {
    state.accountRefreshPending = true;
    return;
  }
  const elapsed = Date.now() - state.accountRefreshedAt;
  if (!force && elapsed < ACCOUNT_TICK_REFRESH_MS) {
    if (!accountRefreshTimer) {
      accountRefreshTimer = window.setTimeout(() => {
        accountRefreshTimer = null;
        refreshAccount();
      }, ACCOUNT_TICK_REFRESH_MS - elapsed);
    }
    return;
  }
  if (accountRefreshTimer) {
    window.clearTimeout(accountRefreshTimer);
    accountRefreshTimer = null;
  }
  state.accountRefreshedAt = Date.now();
  refreshAccount();
}

async function refreshAccount() {
  if (state.accountRefreshing) {
    state.accountRefreshPending = true;
    return;
  }
  state.accountRefreshing = true;
  try {
    renderAccount(await api.getMarkedPaperAccount());
    state.accountRefreshedAt = Date.now();
  } catch (error) {
    setText("trade-feedback", error.message);
    setText("workspace-balance-note", `Account unavailable: ${error.message}`);
    setText("overview-account-note", `Account unavailable: ${error.message}`);
  } finally {
    state.accountRefreshing = false;
    if (state.accountRefreshPending) {
      state.accountRefreshPending = false;
      requestAccountRefresh();
    }
  }
}

// Virtual account state lives in the backend database. Re-read it when the user
// returns to the tab so positions and history stay current across page switches.
function setupAccountRefresh() {
  window.addEventListener("focus", () => requestAccountRefresh({ force: true }));
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) requestAccountRefresh({ force: true });
  });
}

function providerTickConfirmed(providerId) {
  if (state.liveStatus !== "live" || !state.liveTickCount || !state.liveTick) return false;
  const expected = providerIdLabel(providerId);
  return state.liveTick.provider === expected || state.market?.provider === expected;
}

function providerCardIds() {
  return liveProviderDescriptors().map((item) => item.id).filter(
    (id) => document.getElementById(`overview-${id}-connection`)
  );
}

function providerMarketConfirmed(providerId) {
  const market = state.market;
  if (!market || market.source !== "live") return false;
  if (market.provider_status === "fallback" || market.provider_status === "unavailable") return false;
  if (!Array.isArray(market.candles) || !market.candles.length) return false;
  return market.provider === providerIdLabel(providerId);
}

function renderOverviewProviderStatus() {
  const params = currentParams();
  for (const id of providerCardIds()) {
    const data = state.providerStatus[id];
    const backendStatus = data?.status;
    const streaming = data?.streaming || {};
    const capabilities = data?.capabilities || {};
    const selected = params.provider === id;
    const marketConfirmed = providerMarketConfirmed(id);
    const tickConfirmed = providerTickConfirmed(id);
    // Historical candles loading is NOT a live-feed verification. Keep the two
    // concepts separate so this card can never claim a live connection just
    // because a public historical snapshot was returned.
    const liveVerified = backendStatus === "connected" || tickConfirmed;
    const latestOf = (values) => values.filter(Boolean).reduce(
      (acc, value) => (!acc || String(value) > String(acc) ? value : acc),
      null
    );
    // A live verification timestamp and a historical snapshot timestamp are
    // different successes; never let the latter masquerade as a live update.
    const liveLatest = latestOf([
      streaming.last_success_at,
      data?.last_success_at,
      tickConfirmed ? state.liveTick?.received_at : null,
    ]);
    const historicalLatest = marketConfirmed ? state.market?.fetched_at : null;

    let badgeLabel = "Checking";
    let badgeKind = "pending";
    if (!data && !liveVerified) {
      badgeLabel = "Checking";
    } else if (backendStatus === "stale" && !tickConfirmed) {
      badgeLabel = "Stale";
    } else if (liveVerified) {
      // Only a real read-only request or an accepted live tick earns this.
      badgeLabel = "Live verified";
      badgeKind = "ok";
    } else if (backendStatus === "not_tested") {
      badgeLabel = "Not tested";
    } else if (backendStatus === "requires_credentials") {
      badgeLabel = "Requires credentials";
    } else if (backendStatus === "planned") {
      badgeLabel = "Planned";
    } else if (backendStatus === "unavailable") {
      badgeLabel = "Unavailable";
      badgeKind = "error";
    }
    setBadge(`overview-${id}-connection`, badgeLabel, badgeKind);

    let availability = "Checking…";
    if (data || liveVerified || marketConfirmed) {
      if (backendStatus === "stale" && !tickConfirmed) {
        availability = "Stale live feed — last successful update shown below; latest verification failed";
      } else if (!liveVerified) {
        const liveReason = backendStatus === "unavailable"
          ? "Unavailable — last live verification failed"
          : backendStatus === "requires_credentials"
            ? "Requires credentials"
            : backendStatus === "planned"
              ? "Planned"
              : "Not verified in this server instance yet";
        availability = marketConfirmed
          ? `Historical data: Public candles received in this session; live connection ${liveReason}`
          : `Live connection ${liveReason}; historical data availability is reported separately`;
      } else if (tickConfirmed) {
        availability = "Live ticks arriving on this chart";
      } else if (marketConfirmed) {
        availability = "Live feed verified; historical candles also available in this session";
      } else if (streaming.active && capabilities.live_ticks) {
        availability = "Backend stream active; no tick received in this tab";
      } else if (capabilities.historical_candles) {
        availability = "Historical candles available; live ticks idle";
      } else {
        availability = "Connected; data availability not confirmed";
      }
    }
    setText(`overview-${id}-data`, availability);
    setText(
      `overview-${id}-symbol`,
      selected
        ? params.symbol
        : display(data?.last_symbol || (marketConfirmed ? state.market.symbol : null), "—")
    );
    setText(
      `overview-${id}-updated`,
      liveLatest
        ? `${formatUtcShort(liveLatest)} (live verification)`
        : historicalLatest
          ? `${formatUtcShort(historicalLatest)} (historical snapshot only)`
          : "No update recorded"
    );
    setText(`overview-${id}-selected`, selected ? "Selected chart provider" : "Not selected");
  }
}

async function loadProviderDirectory() {
  if (providerDirectoryLoading) return false;
  providerDirectoryLoading = true;
  try {
    const directory = await api.getProviderDirectory();
    state.providerDirectory = directory && Array.isArray(directory.providers)
      ? directory
      : { providers: [], statuses: [] };
    const statuses = Array.isArray(directory?.statuses) ? directory.statuses : [];
    state.providerStatus = Object.fromEntries(
      statuses.map((status) => [status.provider_id, status])
    );
    state.providerStatusFetchedAt = Date.now();
    state.providerDirectoryError = null;
    applyRegistryDefaults();
    syncOverviewControls();
    syncWorkspaceContext();
    // Apply the signed-in user's saved onboarding provider before the
    // first chart load, so the workspace opens on their chosen feed.
    await loadOnboardingProviderPreference();
    syncOverviewControls();
    syncWorkspaceContext();
    updateWatchlistFromRegistry();
    renderOverviewProviderStatus();
    renderOverviewIntelligence();
    return true;
  } catch (error) {
    state.providerDirectoryError = error.message;
    updateMarketLoadControls(null);
    renderUnsupportedSymbol("PROVIDER DIRECTORY UNAVAILABLE", [], null);
    setBadge("data-status", "PROVIDER DIRECTORY UNAVAILABLE", "error");
    setSourceBadge("data-source", "Chart: provider registry unavailable", "unavailable");
    setText("data-note", error.message);
    setText("chart-error", error.message);
    setText("workspace-chart-error", `Provider registry unavailable: ${error.message}`);
    return false;
  } finally {
    providerDirectoryLoading = false;
  }
}

async function refreshProviderStatus() {
  if (providerStatusRefreshing) return;
  providerStatusRefreshing = true;
  try {
    const ids = providerCardIds();
    const results = await Promise.all(
      ids.map((id) => api.getProviderStatus(id))
    );
    ids.forEach((id, index) => {
      state.providerStatus[id] = results[index];
    });
    state.providerStatusError = null;
    state.providerStatusFetchedAt = Date.now();
  } catch (error) {
    state.providerStatusError = error.message;
  } finally {
    providerStatusRefreshing = false;
    renderOverviewProviderStatus();
    renderOverviewIntelligence();
  }
}

function requestProviderStatusRefresh() {
  if (providerStatusRefreshing) return;
  if (
    state.providerStatusFetchedAt
    && Date.now() - state.providerStatusFetchedAt < PROVIDER_STATUS_REFRESH_MS
  ) {
    return;
  }
  refreshProviderStatus();
}

// ---------------------------------------------------------------------------
// Unified market explorer and independent comparison
// ---------------------------------------------------------------------------

function catalogMarkets() {
  return Array.isArray(state.marketCatalog.markets) ? state.marketCatalog.markets : [];
}

function catalogProviderLabels() {
  const labels = new Map();
  catalogMarkets().forEach((item) => {
    if (!labels.has(item.provider_id)) {
      labels.set(
        item.provider_id,
        providerDescriptor(item.provider_id)?.name || item.provider || item.provider_id
      );
    }
  });
  return [...labels.entries()];
}

function marketKey(item) {
  return `${item.provider_id}:${item.symbol}`;
}

function appendMarketFact(parent, label, value) {
  const row = makeElement("div", "market-fact");
  row.append(makeElement("span", "market-fact-label", label), makeElement("strong", "", value));
  parent.append(row);
}

function populateExplorerFilters() {
  const assetSelect = document.getElementById("explorer-asset-class");
  if (assetSelect) {
    const classes = Array.isArray(state.marketCatalog.asset_classes)
      ? state.marketCatalog.asset_classes
      : [...new Set(catalogMarkets().map((item) => item.asset_class))];
    assetSelect.replaceChildren(
      makeElement("option", "", "All asset classes"),
      ...classes.map((name) => {
        const option = makeElement("option", "", name);
        option.value = name;
        return option;
      })
    );
    setElementValue("explorer-asset-class", state.explorer.asset_class);
  }

  const providerSelect = document.getElementById("explorer-provider-filter");
  if (providerSelect) {
    providerSelect.replaceChildren(
      makeElement("option", "", "All implemented providers"),
      ...catalogProviderLabels().map(([id, label]) => {
        const option = makeElement("option", "", label);
        option.value = id;
        return option;
      })
    );
    setElementValue("explorer-provider-filter", state.explorer.provider_id);
  }

  const intervalSelect = document.getElementById("explorer-interval");
  if (intervalSelect) {
    const intervals = [...new Set(
      catalogMarkets().flatMap((item) => Array.isArray(item.timeframes) ? item.timeframes : [])
    )];
    intervalSelect.replaceChildren(
      makeElement("option", "", "Provider default"),
      ...intervals.map((interval) => {
        const option = makeElement("option", "", interval);
        option.value = interval;
        return option;
      })
    );
    const selected = intervals.includes(state.explorer.interval) ? state.explorer.interval : "";
    state.explorer.interval = selected;
    setElementValue("explorer-interval", selected);
  }

  setElementValue("explorer-search", state.explorer.search);
  setElementValue("explorer-range", state.explorer.range);
  setText(
    "explorer-summary",
    catalogMarkets().length
      ? `${catalogMarkets().length} registered instruments from ${catalogProviderLabels().length} implemented providers. Historical snapshots only; live ticks are shown separately.`
      : "The registry-backed catalogue is not available yet."
  );
}

async function loadMarketCatalog() {
  if (marketCatalogLoading) return false;
  marketCatalogLoading = true;
  try {
    const catalog = await api.getMarketCatalog();
    state.marketCatalog = catalog && Array.isArray(catalog.markets)
      ? catalog
      : { markets: [], asset_classes: [], provider_count: 0 };
    state.marketCatalogError = null;
    populateExplorerFilters();
    renderOverviewIntelligence();
    return true;
  } catch (error) {
    state.marketCatalogError = error.message;
    setText("explorer-summary", `Market catalogue unavailable: ${error.message}`);
    setBadge("explorer-status", "CATALOGUE UNAVAILABLE", "error");
    setText("explorer-error", error.message);
    renderOverviewIntelligence();
    return false;
  } finally {
    marketCatalogLoading = false;
  }
}

function readExplorerFilters() {
  const getValue = (id) => document.getElementById(id)?.value || "";
  state.explorer.asset_class = getValue("explorer-asset-class");
  state.explorer.provider_id = getValue("explorer-provider-filter");
  state.explorer.search = getValue("explorer-search").trim();
  state.explorer.interval = getValue("explorer-interval");
  state.explorer.range = getValue("explorer-range") || "1mo";
  return { ...state.explorer };
}

function renderExplorerError(message) {
  setBadge("explorer-status", "UNAVAILABLE", "error");
  setText("explorer-error", message);
  const grid = document.getElementById("explorer-grid");
  if (grid) {
    grid.replaceChildren(
      makeElement("p", "muted", "No market values were invented. No snapshot is shown for this request.")
    );
  }
}

async function loadMarketExplorer(overrides = {}) {
  if (state.explorerLoading) return;
  const request = { ...state.explorer, ...overrides };
  state.explorer = { ...state.explorer, ...overrides };
  state.explorerLoading = true;
  setBadge("explorer-status", "Loading…", "pending");
  setText("explorer-error", "");
  try {
    const result = await api.exploreMarkets({
      asset_class: request.asset_class || undefined,
      provider_id: request.provider_id || undefined,
      search: request.search || undefined,
      interval: request.interval || undefined,
      range: request.range,
      limit: request.limit,
    });
    state.explorerResult = result;
    state.explorerError = null;
    renderExplorerResult();
    renderOverviewIntelligence();
  } catch (error) {
    state.explorerError = error.message;
    renderExplorerError(error.message);
    renderOverviewIntelligence();
  } finally {
    state.explorerLoading = false;
  }
}

function clearOverviewIntelligenceTimer() {
  if (overviewIntelligenceRefreshTimer !== null) {
    window.clearTimeout(overviewIntelligenceRefreshTimer);
    overviewIntelligenceRefreshTimer = null;
  }
}

function scheduleOverviewIntelligenceRefresh() {
  clearOverviewIntelligenceTimer();
  if (
    document.hidden
    || document.body?.dataset.activeView !== "overview"
    || state.overviewIntelligenceLoading
  ) {
    return;
  }
  overviewIntelligenceRefreshTimer = window.setTimeout(() => {
    overviewIntelligenceRefreshTimer = null;
    void loadOverviewIntelligence();
  }, OVERVIEW_INTELLIGENCE_REFRESH_MS);
}

function requestOverviewIntelligenceRefresh({ force = false } = {}) {
  if (
    document.hidden
    || document.body?.dataset.activeView !== "overview"
    || catalogMarkets().length === 0
    || state.overviewIntelligenceLoading
  ) {
    return;
  }
  const age = state.overviewIntelligenceFetchedAt === null
    ? Infinity
    : Date.now() - state.overviewIntelligenceFetchedAt;
  if (!force && age < OVERVIEW_INTELLIGENCE_REFRESH_MS) {
    scheduleOverviewIntelligenceRefresh();
    return;
  }
  void loadOverviewIntelligence();
}

async function loadOverviewIntelligence() {
  if (state.overviewIntelligenceLoading || catalogMarkets().length === 0) return;
  state.overviewIntelligenceLoading = true;
  state.overviewIntelligenceError = null;
  const refreshButton = document.getElementById("overview-intelligence-refresh");
  if (refreshButton) refreshButton.disabled = true;
  renderOverviewIntelligence();
  try {
    state.overviewIntelligenceResult = await api.exploreMarkets({
      interval: "1d",
      range: "1mo",
      limit: 48,
    });
    state.overviewIntelligenceFetchedAt = Date.now();
  } catch (error) {
    state.overviewIntelligenceError = error.message;
  } finally {
    state.overviewIntelligenceLoading = false;
    if (refreshButton) refreshButton.disabled = false;
    renderOverviewIntelligence();
    scheduleOverviewIntelligenceRefresh();
  }
}

function renderExplorerResult() {
  const result = state.explorerResult;
  if (!result) return;
  const items = Array.isArray(result.items) ? result.items : [];
  const failures = Array.isArray(result.failures) ? result.failures : [];
  setBadge(
    "explorer-status",
    `${result.returned_count ?? items.length} of ${result.requested_count ?? items.length} loaded`,
    failures.length && items.length === 0 ? "error" : failures.length ? "pending" : "ok"
  );
  setText(
    "explorer-summary",
    clipText(
      [
        result.note,
        result.generated_at ? `Generated ${formatUtcShort(result.generated_at)}.` : "",
        result.disclaimer,
      ].filter(Boolean).join(" "),
      280,
      "Historical market snapshot."
    )
  );

  const failureBox = document.getElementById("explorer-failures");
  if (failureBox) {
    failureBox.replaceChildren();
    failures.forEach((failure) => {
      const row = makeElement(
        "p",
        "market-failure",
        `${failure.provider || failure.provider_id} / ${failure.symbol} (${failure.asset_class}): ${failure.reason}`
      );
      failureBox.append(row);
    });
  }

  const grid = document.getElementById("explorer-grid");
  if (!grid) return;
  if (items.length === 0) {
    grid.replaceChildren(makeElement("p", "muted", "No supported market returned usable data for these filters."));
    return;
  }

  grid.replaceChildren(...items.map((item, index) => {
    const card = makeElement("article", "market-card");
    const top = makeElement("div", "market-card-top");
    top.append(
      makeElement("strong", "market-card-symbol", item.symbol),
      makeElement(
        "span",
        item.live_ticks ? "mini-badge" : "mini-badge mini-badge-warning",
        item.live_ticks ? "Live ticks available" : "Historical only"
      )
    );
    card.append(top, makeElement("p", "market-card-provider", `${item.provider} · ${item.asset_class}`));
    card.append(
      makeElement(
        "div",
        "market-card-price",
        item.close === null || item.close === undefined ? "Price unavailable" : formatNumber(item.close, 2)
      )
    );
    card.append(
      makeElement(
        "div",
        item.change_percent !== null && item.change_percent !== undefined && Number(item.change_percent) >= 0
          ? "market-card-change change-positive"
          : "market-card-change change-negative",
        `Historical change ${formatPercent(item.change_percent)} over ${item.range}`
      )
    );
    const facts = makeElement("div", "market-card-facts");
    appendMarketFact(facts, "Native symbol", item.native_symbol);
    appendMarketFact(facts, "Timeframe", item.interval);
    appendMarketFact(facts, "Candle time", formatUtcShort(item.candle_time));
    appendMarketFact(facts, "Fetched", formatUtcShort(item.fetched_at));
    appendMarketFact(facts, "Freshness", formatAge(item.freshness_seconds));
    appendMarketFact(
      facts,
      "Source",
      sourceLabel(item.source, item.provider_status, item.provider, item.data_stale)
    );
    appendMarketFact(facts, "Data mode", humanize(item.data_mode));
    card.append(facts);
    if (item.note) card.append(makeElement("p", "market-card-note", clipText(item.note, 150, "")));

    const actions = makeElement("div", "market-card-actions");
    const chartButton = makeElement("button", "button button-ghost", "Chart this market");
    chartButton.type = "button";
    chartButton.dataset.explorerAction = "chart";
    chartButton.dataset.explorerIndex = String(index);
    const compareButton = makeElement(
      "button",
      "button",
      state.comparisonSelection.some((row) => marketKey(row) === marketKey(item))
        ? "Remove from compare"
        : "Add to compare"
    );
    compareButton.type = "button";
    compareButton.dataset.explorerAction = "compare";
    compareButton.dataset.explorerIndex = String(index);
    actions.append(chartButton, compareButton);
    card.append(actions);
    return card;
  }));
}

function updateChatMarketSummary() {
  const checkbox = document.getElementById("chat-use-markets");
  const count = state.comparisonSelection.length;
  const checked = Boolean(checkbox?.checked);
  state.useMarketsForChat = checked;
  const selected = checked
    ? count
      ? `Using ${count} selected comparison market${count === 1 ? "" : "s"} as data context.`
      : "Using the current chart as the market context."
    : count
      ? `${count} comparison market${count === 1 ? "" : "s"} selected. Tick the checkbox to use them in the answer.`
      : "No comparison markets selected. The current chart is used by default.";
  setText("chat-market-summary", selected);
}

function renderComparisonSelection() {
  const container = document.getElementById("compare-selection");
  if (container) {
    container.replaceChildren();
    if (state.comparisonSelection.length === 0) {
      container.append(makeElement("p", "muted", "No markets selected yet."));
    } else {
      state.comparisonSelection.forEach((item) => {
        const chip = makeElement("div", "compare-chip");
        chip.append(
          makeElement(
            "strong",
            "",
            `${item.symbol} · ${item.provider} · ${item.interval}`
          )
        );
        const remove = makeElement("button", "button button-ghost", "Remove");
        remove.type = "button";
        remove.dataset.compareRemove = marketKey(item);
        chip.append(remove);
        container.append(chip);
      });
    }
  }
  setBadge(
    "compare-status",
    `${state.comparisonSelection.length} of 6 selected`,
    "pending"
  );
  updateChatMarketSummary();
}

function toggleCompareMarket(item) {
  const key = marketKey(item);
  const existing = state.comparisonSelection.findIndex((row) => marketKey(row) === key);
  if (existing >= 0) {
    state.comparisonSelection.splice(existing, 1);
    setText("compare-feedback", `${item.symbol} removed from the comparison.`);
  } else if (state.comparisonSelection.length >= 6) {
    setText("compare-feedback", "A comparison can include at most six markets. Remove one first.");
    return;
  } else {
    state.comparisonSelection.push({
      provider_id: item.provider_id,
      provider: item.provider,
      symbol: item.symbol,
      native_symbol: item.native_symbol,
      asset_class: item.asset_class,
      interval: item.interval,
      range: item.range,
    });
    setText("compare-feedback", `Added ${item.symbol} from ${item.provider}.`);
  }
  renderComparisonSelection();
  if (state.explorerResult) renderExplorerResult();
}

function selectExplorerMarketForChart(item) {
  const resolved = resolveProviderSymbol(item.provider_id, item.symbol);
  if (!resolved.ok) {
    showSelectionError(resolved.reason, item.symbol, resolved.descriptor, resolved.alternatives);
    return;
  }
  setElementValue("range-select", item.range || "1mo");
  writeSelection(resolved.descriptor.id, resolved.symbol, item.interval);
  clearUnsupportedSymbol();
  showView("markets", true);
  loadMarketAndAnalysis();
  requestProviderStatusRefresh();
}

function renderComparisonResult() {
  const result = state.comparisonResult;
  if (!result) return;
  setText("compare-generated", result.generated_at ? formatUtcShort(result.generated_at) : "Generated");
  setText("compare-summary", clipText(result.summary, 420, "Comparison complete."));
  setText("compare-methodology", result.methodology || "Methodology unavailable.");
  setText("compare-disclaimer", result.disclaimer || "");

  renderTable(
    "compare-table",
    [
      { label: "Market", key: "symbol", render: (row) => `${row.symbol} · ${row.asset_class}` },
      {
        label: "Provider",
        key: "provider",
        render: (row) => `${row.provider}${row.native_symbol ? ` (${row.native_symbol})` : ""}`,
      },
      { label: "Last close", key: "close", render: (row) => row.close === null ? "Unavailable" : formatNumber(row.close, 2) },
      { label: "Change", key: "change_percent", render: (row) => formatPercent(row.change_percent) },
      { label: "Candle time", key: "candle_time", render: (row) => formatUtcShort(row.candle_time) },
      { label: "Fetched", key: "fetched_at", render: (row) => formatUtcShort(row.fetched_at) },
      { label: "Freshness", key: "freshness_seconds", render: (row) => formatAge(row.freshness_seconds) },
      {
        label: "Source / status",
        key: "source",
        render: (row) => `${sourceLabel(row.source, row.provider_status, row.provider, row.data_stale)} · ${row.provider_status}`,
      },
      { label: "Evidence", key: "evidence_summary", render: (row) => row.evidence_summary || "—" },
    ],
    result.items,
    "No requested market returned usable data. No prices were invented."
  );

  const groups = document.getElementById("compare-groups");
  if (groups) {
    groups.replaceChildren(...(result.groups || []).map((group) => {
      const section = makeElement("section", "compare-group");
      section.append(makeElement("h3", "", group.asset_class), makeElement("p", "muted", group.summary));
      return section;
    }));
  }

  const differences = document.getElementById("compare-differences");
  if (differences) {
    differences.replaceChildren();
    (result.differences || []).forEach((gap) => {
      differences.append(makeElement(
        "p",
        "market-failure",
        `${gap.symbol}: ${gap.provider_a} ${formatNumber(gap.price_a, 2)} vs ${gap.provider_b} ${formatNumber(gap.price_b, 2)} · gap ${formatNumber(gap.absolute_difference, 2)} (${formatPercent(gap.percent_difference)}). ${gap.note}`
      ));
    });
  }

  const failures = document.getElementById("compare-failures");
  if (failures) {
    failures.replaceChildren(...(result.failures || []).map((failure) => makeElement(
      "p",
      "market-failure",
      `${failure.provider_id} / ${failure.symbol}: ${failure.reason}`
    )));
  }
}

async function runComparison() {
  if (state.comparisonLoading) return;
  if (state.comparisonSelection.length === 0) {
    setBadge("compare-status", "NO MARKETS SELECTED", "error");
    setText("compare-feedback", "Add markets from Explore Markets before running a comparison.");
    return;
  }
  state.comparisonLoading = true;
  const button = document.getElementById("compare-run-button");
  if (button) button.disabled = true;
  setBadge("compare-status", "Comparing…", "pending");
  setText("compare-feedback", "Fetching each selected market through its own registered provider…");
  try {
    const result = await api.compareMarkets({
      markets: state.comparisonSelection.map((item) => ({
        provider_id: item.provider_id,
        symbol: item.symbol,
        interval: item.interval,
        range: item.range,
      })),
      include_evidence: true,
    });
    state.comparisonResult = result;
    state.comparisonError = null;
    renderComparisonResult();
    setBadge("compare-status", `${result.items.length} compared`, result.failures?.length ? "pending" : "ok");
    setText(
      "compare-feedback",
      result.failures?.length
        ? `${result.failures.length} market(s) were unavailable. They are listed separately; no substitute was used.`
        : "Comparison complete. Each row keeps its own provider, price and timestamp."
    );
  } catch (error) {
    state.comparisonError = error.message;
    setBadge("compare-status", "COMPARISON FAILED", "error");
    setText("compare-feedback", error.message);
    setText("compare-summary", `Comparison unavailable: ${error.message}`);
  } finally {
    state.comparisonLoading = false;
    if (button) button.disabled = false;
  }
}

function renderOverviewIntelligence() {
  const markets = catalogMarkets();
  const providerLabels = catalogProviderLabels();
  const providers = providerLabels.length;
  const providerCounts = markets.reduce((counts, market) => {
    counts[market.provider_id] = (counts[market.provider_id] || 0) + 1;
    return counts;
  }, {});
  const providerSummary = providerLabels
    .map(([id, label]) => `${label} ${providerCounts[id] || 0}`)
    .join(" · ");
  setText(
    "overview-intelligence-providers",
    providers ? `${providers}: ${providerSummary}` : "—"
  );
  setText("overview-intelligence-instruments", markets.length ? String(markets.length) : "—");
  const liveLabels = { live: "Live ticks in this chart", connecting: "Connecting", reconnecting: "Reconnecting", stale: "Stale", unavailable: "Unavailable" };
  const selectedProvider = providerDescriptor(currentParams().provider);
  const chartLiveStatus = selectedProvider?.capabilities?.live_ticks
    ? liveLabels[state.liveStatus] || "Historical snapshot"
    : "Historical-only provider";
  setText("overview-intelligence-live", chartLiveStatus);
  setText(
    "overview-intelligence-trend",
    state.analysis ? humanize(state.analysis.trend?.direction, "unavailable").toUpperCase() : "—"
  );

  const snapshot = state.overviewIntelligenceResult;
  const items = (snapshot?.items || []).filter(
    (item) => item.interval === "1d"
      && item.range === "1mo"
      && item.source === "live"
      && item.provider_status === "ok"
      && item.data_mode === "historical_snapshot"
      && item.candle_time
      && item.change_percent !== null
      && item.change_percent !== undefined
      && Number.isFinite(Number(item.change_percent))
  );
  const ranked = [...items].sort((a, b) => Math.abs(Number(b.change_percent)) - Math.abs(Number(a.change_percent)));
  const strongest = ranked[0];
  setText(
    "overview-intelligence-mover",
    strongest
      ? `${strongest.symbol} · ${strongest.provider} ${formatPercent(strongest.change_percent)}`
      : "—"
  );
  setText(
    "overview-intelligence-updated",
    snapshot?.generated_at ? formatUtcShort(snapshot.generated_at) : "—"
  );
  renderList(
    "overview-intelligence-movements",
    ranked.slice(0, 4).map((item) => (
      `${item.symbol} (${item.asset_class}) · ${item.provider} · ${formatPercent(item.change_percent)} over ${item.range} · daily candle ${formatUtcShort(item.candle_time)}`
    )),
    "No comparable historical movement observations are available."
  );
  const providerLoadSummary = new Map();
  providerLabels.forEach(([id, label]) => {
    providerLoadSummary.set(id, { label, loaded: 0, failed: 0, reasons: [] });
  });
  (snapshot?.items || []).forEach((item) => {
    const key = item.provider_id || item.provider;
    if (!providerLoadSummary.has(key)) {
      providerLoadSummary.set(key, { label: item.provider || key, loaded: 0, failed: 0, reasons: [] });
    }
    providerLoadSummary.get(key).loaded += 1;
  });
  (snapshot?.failures || []).forEach((failure) => {
    const key = failure.provider_id || failure.provider;
    if (!providerLoadSummary.has(key)) {
      providerLoadSummary.set(key, { label: failure.provider || key, loaded: 0, failed: 0, reasons: [] });
    }
    const entry = providerLoadSummary.get(key);
    entry.failed += 1;
    if (entry.reasons.length < 2 && failure.reason) entry.reasons.push(failure.reason);
  });
  renderList(
    "overview-intelligence-provider-status",
    snapshot
      ? [...providerLoadSummary.values()].map((entry) => {
        const total = entry.loaded + entry.failed;
        const outcome = entry.failed === 0
          ? "all loaded"
          : entry.loaded === 0
            ? "unavailable"
            : "partial";
        const reason = entry.reasons.length ? ` — ${clipText(entry.reasons.join("; "), 90, "")}` : "";
        // This is historical-snapshot availability only; it says nothing
        // about a live-feed connection being tested in this server instance.
        return `${entry.label}: ${entry.loaded}/${total} historical snapshots loaded (${outcome})${reason}`;
      })
      : [],
    "Provider results appear after the first snapshot."
  );
  const snapshotAge = state.overviewIntelligenceFetchedAt === null
    ? null
    : Date.now() - state.overviewIntelligenceFetchedAt;
  const stale = snapshotAge !== null && snapshotAge > OVERVIEW_INTELLIGENCE_STALE_MS;
  const liveProviders = providerLabels
    .filter(([id]) => providerDescriptor(id)?.capabilities?.live_ticks)
    .map(([, label]) => label);
  const historicalOnlyProviders = providerLabels
    .filter(([id]) => !providerDescriptor(id)?.capabilities?.live_ticks)
    .map(([, label]) => label);
  const providerNote = [
    liveProviders.length ? `Live ticks are available only for the selected chart (${liveProviders.join(", ")}).` : "",
    historicalOnlyProviders.length ? `${historicalOnlyProviders.join(", ")} is historical-only.` : "",
  ].filter(Boolean).join(" ");
  const note = state.marketCatalogError
    ? `Catalogue unavailable: ${state.marketCatalogError}`
    : state.overviewIntelligenceError
      ? `${snapshot ? `Latest refresh failed: ${state.overviewIntelligenceError}. ${stale ? "Showing a stale previous snapshot; its values are not current prices." : "Showing the previous snapshot."}` : `Movement snapshot unavailable: ${state.overviewIntelligenceError}.`}${providerNote ? ` ${providerNote}` : ""}`
      : state.overviewIntelligenceLoading
        ? `Loading comparable daily snapshots for ${markets.length} supported instruments. ${providerNote}`
        : stale
          ? `Cross-market snapshot is stale (${formatAge(snapshotAge / 1000)} old). Its timestamp remains visible; stale values are not current prices. ${providerNote}`
          : snapshot?.failures?.length
            ? `${items.length} of ${snapshot.requested_count} markets returned fresh comparable observations; ${snapshot.failures.length} failed independently. Missing values are not neutral signals. ${providerNote}`
            : snapshot
              ? `${items.length} of ${snapshot.requested_count} markets returned fresh comparable observations; ${snapshot.failures.length} failed independently. Movements are historical daily-candle changes over a common 1-month window, not live prices or forecasts. Auto-refreshes every 2 minutes. ${providerNote}`
              : `Waiting for the automatic cross-market snapshot. ${providerNote}`;
  setText("overview-intelligence-note", note);
}

function setupMarketIntelligence() {
  const assetSelect = document.getElementById("explorer-asset-class");
  if (assetSelect) {
    assetSelect.addEventListener("change", () => loadMarketExplorer(readExplorerFilters()));
  }
  const providerSelect = document.getElementById("explorer-provider-filter");
  if (providerSelect) {
    providerSelect.addEventListener("change", () => loadMarketExplorer(readExplorerFilters()));
  }
  const search = document.getElementById("explorer-search");
  if (search) {
    search.addEventListener("change", () => loadMarketExplorer(readExplorerFilters()));
  }
  const interval = document.getElementById("explorer-interval");
  if (interval) {
    interval.addEventListener("change", () => loadMarketExplorer(readExplorerFilters()));
  }
  const range = document.getElementById("explorer-range");
  if (range) {
    range.addEventListener("change", () => loadMarketExplorer(readExplorerFilters()));
  }
  const loadButton = document.getElementById("explorer-load-button");
  if (loadButton) loadButton.addEventListener("click", () => loadMarketExplorer(readExplorerFilters()));
  const refreshButton = document.getElementById("overview-intelligence-refresh");
  if (refreshButton) {
    refreshButton.addEventListener("click", () => {
      requestOverviewIntelligenceRefresh({ force: true });
    });
  }

  const grid = document.getElementById("explorer-grid");
  if (grid) {
    grid.addEventListener("click", (event) => {
      const button = event.target?.closest?.("[data-explorer-action]");
      if (!button || button.disabled) return;
      const items = state.explorerResult?.items || [];
      const item = items[Number(button.dataset.explorerIndex)];
      if (!item) return;
      if (button.dataset.explorerAction === "chart") selectExplorerMarketForChart(item);
      if (button.dataset.explorerAction === "compare") toggleCompareMarket(item);
    });
  }

  const selection = document.getElementById("compare-selection");
  if (selection) {
    selection.addEventListener("click", (event) => {
      const button = event.target?.closest?.("[data-compare-remove]");
      if (!button) return;
      state.comparisonSelection = state.comparisonSelection.filter(
        (item) => marketKey(item) !== button.dataset.compareRemove
      );
      renderComparisonSelection();
      if (state.explorerResult) renderExplorerResult();
    });
  }
  const runButton = document.getElementById("compare-run-button");
  if (runButton) runButton.addEventListener("click", runComparison);
  const clearButton = document.getElementById("compare-clear-button");
  if (clearButton) {
    clearButton.addEventListener("click", () => {
      state.comparisonSelection = [];
      state.comparisonResult = null;
      setText("compare-summary", "Run a comparison to see independent snapshots.");
      setText("compare-feedback", "Comparison selection cleared.");
      setText("compare-generated", "Not generated");
      renderTable("compare-table", [], [], "No markets selected.");
      renderComparisonSelection();
      if (state.explorerResult) renderExplorerResult();
    });
  }
  const chatMarkets = document.getElementById("chat-use-markets");
  if (chatMarkets) chatMarkets.addEventListener("change", updateChatMarketSummary);
  updateChatMarketSummary();
}

function createTradeIdempotencyKey() {
  const cryptoApi = globalThis.crypto;
  if (typeof cryptoApi?.randomUUID === "function") return cryptoApi.randomUUID();
  if (typeof cryptoApi?.getRandomValues === "function") {
    const bytes = cryptoApi.getRandomValues(new Uint8Array(16));
    return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  }
  throw new Error("Secure transaction retry protection is unavailable in this browser.");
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
    const intent = JSON.stringify(payload);
    const idempotencyKey = state.pendingTradeIntent?.intent === intent
      ? state.pendingTradeIntent.key
      : createTradeIdempotencyKey();
    state.pendingTradeIntent = { intent, key: idempotencyKey };
    await api.placePaperTrade({ ...payload, idempotency_key: idempotencyKey });
    state.pendingTradeIntent = null;
    const account = await api.getMarkedPaperAccount();
    renderAccount(account);
    state.accountRefreshedAt = Date.now();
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
    await api.resetPaperAccount();
    await refreshAccount();
    setText("trade-feedback", "Virtual account reset to the starting balance.");
  } catch (error) {
    setText("trade-feedback", error.message);
  }
}

function botBadgeKind(status) {
  if (status === "Running") return "ok";
  if (status === "Error" || status === "Risk Limit Reached") return "error";
  if (status === "Starting" || status === "Stopping" || status === "Paused") return "pending";
  return "pending";
}

function botSettingsPayload() {
  return {
    max_session_loss: Number(document.getElementById("bot-max-loss").value),
    stop_policy: document.getElementById("bot-stop-policy").value,
  };
}

function botManualPaused() {
  return Boolean(state.botStatus?.session?.manual_paused ?? state.botStatus?.manual_paused);
}

function updateBotButtonLabels(status) {
  const starting = state.botAction === "starting" || status === "Starting";
  const stopping = state.botAction === "stopping" || status === "Stopping";
  const startLabel = status === "Error"
    ? "Restart after error"
    : starting
      ? "Starting…"
      : "Start Bot";
  const stopLabel = stopping ? "Stopping…" : "Stop Bot";
  const pauseLabel = state.botAction === "pausing"
    ? "Pausing…"
    : state.botAction === "resuming"
      ? "Resuming…"
      : botManualPaused()
        ? "Resume Bot"
        : "Pause Bot";
  [
    document.getElementById("bot-start"),
    document.getElementById("overview-bot-start"),
  ].forEach((button) => {
    if (button) button.textContent = startLabel;
  });
  [
    document.getElementById("bot-pause"),
    document.getElementById("overview-bot-pause"),
  ].forEach((button) => {
    if (button) button.textContent = pauseLabel;
  });
  [
    document.getElementById("bot-stop"),
    document.getElementById("overview-bot-stop"),
  ].forEach((button) => {
    if (button) button.textContent = stopLabel;
  });
}

function setBotControlsDisabled(status) {
  const botActive = ["Starting", "Running", "Paused", "Stopping"].includes(status);
  const botStoppable = [
    "Starting",
    "Running",
    "Paused",
    "Risk Limit Reached",
    "Stopping",
    "Error",
  ].includes(status);
  const botPausable = ["Starting", "Running", "Paused"].includes(status);
  document.getElementById("bot-start").disabled = state.botBusy || botActive;
  document.getElementById("bot-stop").disabled = state.botBusy || !botStoppable;
  const botPause = document.getElementById("bot-pause");
  if (botPause) botPause.disabled = state.botBusy || !botPausable;
  const overviewStart = document.getElementById("overview-bot-start");
  const overviewStop = document.getElementById("overview-bot-stop");
  const overviewPause = document.getElementById("overview-bot-pause");
  if (overviewStart) overviewStart.disabled = state.botBusy || botActive;
  if (overviewStop) overviewStop.disabled = state.botBusy || !botStoppable;
  if (overviewPause) overviewPause.disabled = state.botBusy || !botPausable;
  updateBotButtonLabels(status);
  document.getElementById("bot-max-loss").disabled = state.botBusy || botActive || status === "Risk Limit Reached";
  document.getElementById("bot-stop-policy").disabled = state.botBusy || botActive || status === "Risk Limit Reached";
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

function renderOverviewBotActivity(status) {
  const activity = Array.isArray(status?.activity) ? status.activity : [];
  const newest = activity[0] || null;
  const statusText = display(status?.status, "Stopped");
  setBadge("overview-activity-state", statusText, botBadgeKind(statusText));
  setText(
    "overview-activity-message",
    clipText(newest?.message, 130, "No bot action recorded yet.")
  );
  setText("overview-activity-time", newest?.time ? formatUtcShort(newest.time) : "—");
  setText("overview-activity-pnl", formatSignedMoney(status?.session_pnl));
  setText("overview-activity-open", String((status?.open_positions || []).length));

  let risk = "—";
  if (statusText === "Risk Limit Reached") {
    risk = `Limit reached: ${clipText(status?.stop_reason, 80, "New entries stopped.")}`;
  } else if (status?.stop_reason) {
    risk = `Paused: ${clipText(status.stop_reason, 80, "New entries paused.")}`;
  } else if (status?.settings?.max_session_loss !== undefined) {
    const policy = humanize(status.settings.stop_policy, "stop entries");
    risk = `Stop new entries at ${formatMoney(status.settings.max_session_loss)} virtual loss (${policy}).`;
  }
  setText("overview-activity-risk", clipText(risk, 150, "—"));

  renderBotActivity(
    "overview-activity",
    activity.slice(0, 3),
    "No bot activity yet. Start Bot to see explained decisions."
  );
}

function renderBotStatus(status) {
  const activity = Array.isArray(status.activity) ? status.activity : [];
  if (state.botActivityCount !== null && activity.length > state.botActivityCount) {
    const newest = activity[0];
    if (newest?.message) pushRecentActivity(`Bot: ${clipText(newest.message, 110, "New bot event.")}`);
  }
  state.botActivityCount = activity.length;
  state.botStatus = status;
  if (status.account) {
    // Bot status already carries the backend's marked account snapshot. Reuse it
    // instead of issuing a second account request on every three-second poll.
    renderAccount(status.account);
    state.accountRefreshedAt = Date.now();
  }
  const botStatusText = display(status.status, "Stopped");
  setBadge("bot-status", botStatusText, botBadgeKind(botStatusText));
  setBadge("overview-bot-status", botStatusText, botBadgeKind(botStatusText));
  setText(
    "overview-bot-market",
    status.current_symbol
      ? `${status.current_symbol} · ${display(status.current_interval, "—")}`
      : "Not started"
  );
  setText(
    "overview-bot-provider",
    providerIdLabel(status.current_provider || currentParams().provider)
  );
  setText("overview-bot-session-pnl", formatSignedMoney(status.session_pnl));
  setText(
    "overview-bot-loss-limit",
    status.settings?.max_session_loss !== undefined
      ? formatMoney(status.settings.max_session_loss)
      : "—"
  );
  setText("overview-bot-open", String((status.open_positions || []).length));
  setText(
    "overview-bot-updated",
    activity[0]?.time
      ? formatUtcShort(activity[0].time)
      : status.session?.started_at
        ? formatUtcShort(status.session.started_at)
        : "—"
  );
  renderOverviewBotActivity(status);
  setText("bot-symbol", display(status.current_symbol));
  setText("bot-interval", display(status.current_interval));
  setText("bot-range", display(status.current_range));
  const session = status.session || {};
  const signal = session.last_signal;
  setText(
    "bot-last-evaluated",
    session.last_evaluated_at
      ? formatUtcShort(session.last_evaluated_at)
      : status.status === "Starting"
        ? "Awaiting fresh market data"
        : "No successful evaluation"
  );
  const availableChecks = Number(signal?.available_checks) || 9;
  const requiredScore = Number(signal?.required_score) || 7;
  setText(
    "bot-last-signal",
    signal
      ? `${String(signal.action).toUpperCase()} · ${signal.score}/${availableChecks} · ${formatUtcShort(signal.candle_time)}`
      : "No valid strategy signal yet"
  );
  setText(
    "bot-score-detail",
    signal
      ? `${signal.score}/${availableChecks} available checks passed; entry requires ${requiredScore}.`
      : "A valid completed-candle evaluation has not run yet."
  );
  setText(
    "bot-checks",
    Array.isArray(signal?.checks) && signal.checks.length
      ? signal.checks.join(" ")
      : "No passing checks recorded for the latest evaluation."
  );
  const hardBlockers = Array.isArray(signal?.hard_blockers) ? signal.hard_blockers : [];
  const informational = Array.isArray(signal?.informational_signals)
    ? signal.informational_signals
    : [];
  setText(
    "bot-hard-blockers",
    hardBlockers.length ? hardBlockers.join(" ") : "No hard safety blockers."
  );
  setText(
    "bot-informational",
    informational.length
      ? informational.join(" ")
      : "No informational deductions."
  );
  const volumeStatus = signal?.volume_status || "unknown";
  setText(
    "bot-volume-status",
    volumeStatus === "confirmed"
      ? "Confirmed (above average with price rise)."
      : volumeStatus === "not_confirmed"
        ? "Available but not confirming price rise."
        : volumeStatus === "unavailable"
          ? "Unavailable — excluded from score denominator; not treated as confirmed."
          : "Volume status not recorded."
  );
  setText(
    "bot-decision-reason",
    signal?.decision_reason || "No decision reason recorded yet."
  );
  setText(
    "bot-last-signal-detail",
    Array.isArray(signal?.reasons) && signal.reasons.length
      ? signal.reasons.join(" ")
      : "A valid completed-candle evaluation has not run yet."
  );
  setText(
    "bot-mark-price",
    session.last_mark_price !== null && session.last_mark_price !== undefined
      ? `${formatMoney(session.last_mark_price)} (${display(session.last_mark_source, "unknown")} mark)`
      : "No live mark yet"
  );
  setText(
    "bot-sl-tp",
    session.stop_loss_price !== null && session.stop_loss_price !== undefined
      ? `SL ${formatMoney(session.stop_loss_price)} (−1.0%) · TP ${formatMoney(session.take_profit_price)} (+2.0%)`
      : session.id
        ? "No open bot position — levels apply automatically to the next entry"
        : "No open bot position"
  );
  setText(
    "bot-mark-updated",
    session.last_mark_at
      ? `${formatUtcShort(session.last_mark_at)}${session.last_mark_candle_time ? ` · candle ${formatUtcShort(session.last_mark_candle_time)}` : ""}`
      : "No successful live mark refresh"
  );
  setText(
    "bot-mark-error",
    session.last_mark_error ? `Live mark unavailable: ${session.last_mark_error}` : ""
  );
  setText("bot-balance", formatMoney(status.account?.cash));
  setText("bot-session-start", status.starting_balance === null || status.starting_balance === undefined
    ? "—"
    : formatMoney(status.starting_balance));
  setText("bot-session-pnl", formatSignedMoney(status.session_pnl));
  setText("bot-account-pnl", formatSignedMoney(status.account_pnl));
  setText("bot-account-realized", formatSignedMoney(status.account?.total_realized_pnl ?? status.account_realized_pnl));
  setText("bot-account-unrealized", formatSignedMoney(status.account?.total_unrealized_pnl ?? status.account_unrealized_pnl));
  setText("bot-account-equity", formatMoney(status.account?.total_equity ?? status.current_equity));
  setText("bot-open-positions", String((status.open_positions || []).length));
  setText("bot-completed-trades", String((status.completed_trades || []).length));
  setText("history-bot-session-pnl", formatSignedMoney(status.session_pnl));
  setText("history-bot-start", status.starting_balance === null || status.starting_balance === undefined
    ? "—"
    : formatMoney(status.starting_balance));
  setText("history-account-pnl", formatSignedMoney(status.account_pnl));
  setText("history-bot-completed", String((status.completed_trades || []).length));
  setText(
    "bot-reason",
    display(
      status.stop_reason
        || (Number(session.correction_pause_candles_remaining) > 0
          ? session.last_correction_reason
          : ""),
      ""
    )
  );
  const errorMessage = display(status.error, "");
  setText("bot-error", errorMessage);
  setText("overview-bot-error", errorMessage);
  if (errorMessage) {
    setText("bot-feedback", `Bot error: ${errorMessage}`);
    setText("overview-bot-feedback", `Bot error: ${errorMessage}`);
  }

  const botSource = status.data_source || status.session?.source || "none";
  const providerStatus = status.provider_status || status.session?.provider_status || "none";
  const providerError = status.provider_error || status.session?.provider_error || null;
  setSourceBadge(
    "bot-source",
    `Bot source: ${sourceLabel(botSource, providerStatus, status.current_provider)}`,
    sourceKind(botSource)
  );
  setText(
    "bot-source-label",
    sourceLabel(botSource, providerStatus, status.current_provider)
  );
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

  const recentSignals = Array.isArray(session.recent_signals)
    ? [...session.recent_signals].reverse()
    : [];
  renderTable(
    "bot-recent-signals",
    [
      {
        label: "Candle (UTC)",
        key: "candle_time",
        render: (row) => String(row.candle_time || "—").slice(0, 19).replace("T", " "),
      },
      {
        label: "Action",
        key: "action",
        render: (row) => String(row.action || "").toUpperCase() || "—",
      },
      {
        label: "Score",
        key: "score",
        render: (row) => `${row.score}/${row.available_checks || 9} (need ${row.required_score || 7})`,
      },
      {
        label: "Close",
        key: "price",
        render: (row) => (row.price === null || row.price === undefined ? "—" : formatMoney(row.price)),
      },
      {
        label: "Execution / why no position",
        key: "order_result",
        render: (row) => {
          const result = String(row.order_result || "");
          const blockers = Array.isArray(row.blockers) ? row.blockers.join(" ") : "";
          const text = [result, blockers].filter(Boolean).join(" ");
          return text.length > 140 ? `${text.slice(0, 137)}…` : text || "—";
        },
      },
    ],
    recentSignals,
    "No completed-candle evaluations have been recorded yet."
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
  renderOverview();
}

function scheduleBotPolling(status) {
  if (state.botPolling) {
    window.clearInterval(state.botPolling);
    state.botPolling = null;
  }
  if (["Starting", "Running", "Paused", "Risk Limit Reached", "Stopping", "Error"].includes(status)) {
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
    setBadge("overview-bot-status", "Unavailable", "error");
    setBotFeedback(error.message);
  } finally {
    if (state.botRefreshController === controller) {
      state.botRefreshing = false;
      state.botRefreshController = null;
    }
  }
}

async function handleBotStart() {
  if (state.botBusy) return;
  const currentStatus = state.botStatus?.status || "Stopped";
  if (["Starting", "Running", "Paused", "Risk Limit Reached", "Stopping"].includes(currentStatus)) {
    setBotFeedback(
      botManualPaused()
        ? "The bot is already paused. Resume it to continue this session, or stop it before starting a new session."
        : `The bot is already ${currentStatus.toLowerCase()}. Stop it before starting a new session.`
    );
    await refreshBotStatus();
    return;
  }
  const params = currentParams();
  state.botBusy = true;
  state.botAction = "starting";
  setBotControlsDisabled(currentStatus);
  setBadge("overview-bot-status", "Starting…", "pending");
  setBotFeedback("Starting the educational paper-trading bot…");
  try {
    const status = await api.startBot({ ...params, ...botSettingsPayload() });
    renderBotStatus(status);
    scheduleBotPolling(status.status);
    pushRecentActivity("Educational paper-trading bot started.");
    renderOverview();
    setBotFeedback(
      "Bot started. It analyses one selected-chart candle at a time; all orders are simulated."
    );
  } catch (error) {
    setBotFeedback(error.message);
    await refreshBotStatus();
  } finally {
    state.botBusy = false;
    state.botAction = null;
    setBotControlsDisabled(state.botStatus?.status || "Stopped");
  }
}

async function handleBotPauseResume() {
  if (state.botBusy) return;
  const currentStatus = state.botStatus?.status || "Stopped";
  if (!["Starting", "Running", "Paused"].includes(currentStatus)) {
    setBotFeedback("The bot is not running, so it cannot be paused or resumed. Start the bot first.");
    await refreshBotStatus();
    return;
  }
  const manuallyPaused = botManualPaused();
  state.botBusy = true;
  state.botAction = manuallyPaused ? "resuming" : "pausing";
  setBotControlsDisabled(currentStatus);
  setBotFeedback(manuallyPaused ? "Resuming the bot…" : "Pausing the bot…");
  try {
    const status = manuallyPaused ? await api.resumeBot() : await api.pauseBot();
    renderBotStatus(status);
    scheduleBotPolling(status.status);
    pushRecentActivity(
      manuallyPaused
        ? "Educational paper-trading bot resumed."
        : "Educational paper-trading bot paused."
    );
    renderOverview();
    setBotFeedback(
      manuallyPaused
        ? "Bot resumed. It evaluates the next completed candle; candles already processed are not traded again. All orders remain simulated."
        : status.session?.manual_paused
          ? "Bot paused. No further simulated orders will be submitted until you resume or stop it."
          : "Bot paused."
    );
  } catch (error) {
    setBotFeedback(error.message);
    await refreshBotStatus();
  } finally {
    state.botBusy = false;
    state.botAction = null;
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
  state.botAction = "stopping";
  setBotControlsDisabled(state.botStatus?.status || "Stopped");
  setBadge("overview-bot-status", "Stopping…", "pending");
  setBotFeedback("Stopping the bot…");
  try {
    const status = await api.stopBot();
    renderBotStatus(status);
    scheduleBotPolling(status.status);
    pushRecentActivity("Educational paper-trading bot stopped.");
    renderOverview();
    setBotFeedback("Bot stopped. No further simulated orders will be submitted.");
  } catch (error) {
    setBotFeedback(error.message);
    await refreshBotStatus();
  } finally {
    state.botBusy = false;
    state.botAction = null;
    setBotControlsDisabled(state.botStatus?.status || "Stopped");
  }
}

async function handleBotSettings() {
  if (state.botBusy) return;
  state.botBusy = true;
  setBotControlsDisabled(state.botStatus?.status || "Stopped");
  setBotFeedback("Saving virtual risk settings…");
  try {
    const status = await api.updateBotSettings(botSettingsPayload());
    renderBotStatus(status);
    setBotFeedback(
      `Maximum session loss set to ${formatMoney(status.settings.max_session_loss)} virtual dollars.`
    );
  } catch (error) {
    setBotFeedback(error.message);
    await refreshBotStatus();
  } finally {
    state.botBusy = false;
    setBotControlsDisabled(state.botStatus?.status || "Stopped");
  }
}

function setupBot() {
  document.getElementById("bot-start").addEventListener("click", handleBotStart);
  document.getElementById("bot-pause")?.addEventListener("click", handleBotPauseResume);
  document.getElementById("bot-stop").addEventListener("click", handleBotStop);
  document.getElementById("overview-bot-start").addEventListener("click", handleBotStart);
  document.getElementById("overview-bot-pause")?.addEventListener("click", handleBotPauseResume);
  document.getElementById("overview-bot-stop").addEventListener("click", handleBotStop);
  document.getElementById("bot-max-loss").addEventListener("change", handleBotSettings);
  document.getElementById("bot-stop-policy").addEventListener("change", handleBotSettings);
  window.addEventListener("focus", () => refreshBotStatus());
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshBotStatus();
  });
}

function setDemoControls(status) {
  const running = status === "Running";
  const paused = status === "Paused";
  const start = document.getElementById("demo-start");
  const pause = document.getElementById("demo-pause");
  const resume = document.getElementById("demo-resume");
  const reset = document.getElementById("demo-reset");
  if (start) start.disabled = state.demoBusy || running || paused;
  if (pause) pause.disabled = state.demoBusy || !running;
  if (resume) resume.disabled = state.demoBusy || !paused;
  if (reset) reset.disabled = state.demoBusy;
}

function renderDemoStatus(status) {
  state.demoStatus = status;
  state.demoActivityCount = Array.isArray(status?.activity) ? status.activity.length : 0;
  const statusText = display(status?.status, "Stopped");
  setBadge("demo-status", statusText, botBadgeKind(statusText));
  setText(
    "demo-simulated-label",
    display(status?.simulation_label, "SIMULATED — NOT REAL MARKET DATA OR REAL PROFITS")
  );
  setText(
    "demo-symbol",
    status?.symbol ? `${status.symbol} · synthetic` : "—"
  );
  setText("demo-price", status?.current_price === null || status?.current_price === undefined
    ? "—"
    : formatMoney(status.current_price));
  const change = status?.price_change;
  const changePercent = status?.price_change_percent;
  setText(
    "demo-change",
    change === null || change === undefined
      ? "—"
      : `${change >= 0 ? "+" : ""}${formatNumber(change, 4)} (${changePercent >= 0 ? "+" : ""}${formatNumber(changePercent, 3)}%)`
  );
  setText("demo-signal", display(status?.strategy_signal, "HOLD"));
  setText("demo-cash", formatMoney(status?.cash));
  setText("demo-equity", formatMoney(status?.total_equity));
  setText("demo-realized", formatSignedMoney(status?.realized_pnl));
  setText("demo-unrealized", formatSignedMoney(status?.unrealized_pnl));
  setText("demo-total-pnl", formatSignedMoney(status?.total_pnl));
  setText("demo-open", String(status?.open_position_count ?? 0));
  setText("demo-closed", String(status?.closed_trade_count ?? 0));
  setText(
    "demo-updated",
    status?.last_updated_at
      ? `Step ${status.step ?? 0} · ${formatUtcShort(status.last_updated_at)}`
      : "Not started"
  );
  setText(
    "demo-signal-reason",
    display(status?.signal_reason, "The demo simulation is stopped.")
  );
  setText("demo-note", display(status?.disclaimer, "Deterministic offline synthetic prices only."));
  const demoTrades = Array.isArray(status?.account?.trades) ? status.account.trades : [];
  renderTable(
    "demo-trades-table",
    [
      { label: "#", key: "id" },
      { label: "Side", key: "side", render: (row) => String(row.side || "").toUpperCase() },
      { label: "Qty", key: "quantity", render: (row) => formatNumber(row.quantity, 4) },
      { label: "Fill", key: "price", render: (row) => formatMoney(row.price) },
      {
        label: "Entry",
        key: "entry_price",
        render: (row) => (row.entry_price === null || row.entry_price === undefined
          ? "—"
          : formatMoney(row.entry_price)),
      },
      {
        label: "Exit",
        key: "exit_price",
        render: (row) => (row.exit_price === null || row.exit_price === undefined
          ? "—"
          : formatMoney(row.exit_price)),
      },
      {
        label: "Realized P/L",
        key: "realized_pnl",
        render: (row) => (row.realized_pnl === null || row.realized_pnl === undefined
          ? "—"
          : formatSignedMoney(row.realized_pnl)),
        tone: (row) => (row.realized_pnl === null || row.realized_pnl === undefined
          ? ""
          : moneyTone(row.realized_pnl)),
      },
      {
        label: "Cash after",
        key: "cash_after",
        render: (row) => (row.cash_after === null || row.cash_after === undefined
          ? "—"
          : formatMoney(row.cash_after)),
      },
      {
        label: "Equity after",
        key: "equity_after",
        render: (row) => (row.equity_after === null || row.equity_after === undefined
          ? "—"
          : formatMoney(row.equity_after)),
      },
      { label: "Time (UTC)", key: "time", render: (row) => String(row.time || "—").slice(0, 19).replace("T", " ") },
    ],
    demoTrades,
    "No simulated demo trades yet. Start Demo to generate them."
  );
  renderBotActivity(
    "demo-activity",
    status?.activity,
    "The demo simulation has not run yet."
  );
  setDemoControls(statusText);
}

function scheduleDemoPolling(status) {
  if (state.demoPolling) {
    window.clearInterval(state.demoPolling);
    state.demoPolling = null;
  }
  if (["Running", "Paused"].includes(status)) {
    state.demoPolling = window.setInterval(() => refreshDemoStatus(), 2000);
  }
}

async function refreshDemoStatus() {
  // A cold Render instance can take longer than the 2s polling interval to
  // answer; supersede the previous status poll instead of piling up requests.
  if (state.demoRefreshController) {
    state.demoRefreshController.abort();
  }
  const controller = new AbortController();
  state.demoRefreshController = controller;
  try {
    const status = await api.getDemoStatus({ signal: controller.signal });
    if (controller.signal.aborted) return;
    renderDemoStatus(status);
    scheduleDemoPolling(status.status);
    setText("demo-error", "");
  } catch (error) {
    if (error.message === "The request was cancelled.") return;
    setBadge("demo-status", "Unavailable", "error");
    setText("demo-error", `Demo simulation backend unavailable: ${error.message}`);
  } finally {
    if (state.demoRefreshController === controller) {
      state.demoRefreshController = null;
    }
  }
}

async function handleDemoAction(action) {
  if (state.demoBusy) return;
  const actions = {
    start: { call: api.startDemo, busy: "Starting the isolated demo simulation…" },
    pause: { call: api.pauseDemo, busy: "Pausing the demo simulation…" },
    resume: { call: api.resumeDemo, busy: "Resuming the demo simulation…" },
    reset: { call: api.resetDemo, busy: "Resetting only the isolated demo account…" },
  };
  const selected = actions[action];
  if (!selected) return;
  state.demoBusy = true;
  state.demoAction = action;
  setDemoControls(state.demoStatus?.status || "Stopped");
  setText("demo-feedback", selected.busy);
  setText("demo-error", "");
  try {
    const status = await selected.call();
    renderDemoStatus(status);
    scheduleDemoPolling(status.status);
    setText(
      "demo-feedback",
      action === "reset"
        ? "Demo account reset. The live paper account was not touched."
        : `Demo simulation is ${display(status.status, "Stopped").toLowerCase()}.`
    );
  } catch (error) {
    setText("demo-error", error.message);
    setText("demo-feedback", "");
  } finally {
    state.demoBusy = false;
    state.demoAction = null;
    setDemoControls(state.demoStatus?.status || "Stopped");
  }
}

function setupDemo() {
  document.getElementById("demo-start").addEventListener("click", () => handleDemoAction("start"));
  document.getElementById("demo-pause").addEventListener("click", () => handleDemoAction("pause"));
  document.getElementById("demo-resume").addEventListener("click", () => handleDemoAction("resume"));
  document.getElementById("demo-reset").addEventListener("click", () => handleDemoAction("reset"));
  setDemoControls("Stopped");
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
  overview: ["Overview", "Your account, market and analysis at a glance."],
  markets: ["Markets", "Charts, controls, source attribution and connection status."],
  explorer: ["Explore Markets", "Search the registry-backed universe by asset class and provider."],
  compare: ["Compare Markets", "Independent provider prices, timestamps and freshness kept separate."],
  charts: ["Focused chart", "The full interactive chart without other panels."],
  analysis: ["AI Analysis", "Historical evidence, explanations and chart observations."],
  workspace: ["Trading Workspace", "Review charts and virtual positions. No broker order is placed."],
  paper: ["Paper Trading", "Automated and manual virtual trading, kept clearly separate."],
  history: ["History & Performance", "Saved simulated results, trade records and account analytics."],
  connections: ["Connections", "Public market-data providers and future integration research."],
  settings: ["Settings", "Appearance and workspace preferences."],
};

const NAV_PARENT = { charts: "markets" };

const CHART_SLOTS = {
  overview: "overview-chart-slot",
  markets: "markets-chart-slot",
  charts: "charts-chart-slot",
  workspace: "workspace-chart-slot",
};

function showView(view, scrollToTop = false) {
  const target = Object.prototype.hasOwnProperty.call(VIEW_META, view) ? view : "overview";
  const activeNav = NAV_PARENT[target] || target;
  if (document.body) document.body.dataset.activeView = target;
  document.querySelectorAll("[data-view]").forEach((section) => {
    section.hidden = section.dataset.view !== target;
  });
  document.querySelectorAll(".nav-item[data-view-target]").forEach((button) => {
    const active = button.dataset.viewTarget === activeNav;
    button.classList.toggle("is-active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });

  const chart = document.getElementById("chart-section");
  const slotId = CHART_SLOTS[target];
  const slot = slotId ? document.getElementById(slotId) : null;
  if (chart && slot && chart.parentElement !== slot) slot.appendChild(chart);
  if (slot && state.charts) {
    // The chart is reparented after the destination view becomes visible. Fit
    // on the next frame so candles are never left outside the new container.
    requestAnimationFrame(() => fitCharts(state.charts, visibility()));
  }

  syncOverviewControls();
  if (["overview", "workspace", "paper", "history"].includes(target)) {
    requestAccountRefresh({ force: true });
  }
  if (["overview", "paper", "history"].includes(target)) refreshBotStatus();
  if (["paper", "history"].includes(target)) refreshDemoStatus();
  // Settings is the only private surface that presents the owner merchant
  // profile. Refresh on entry so a newly signed-in owner is recognised and a
  // non-owner never receives those fields.
  if (target === "settings" && !window.CHATTRADER_PREVIEW) {
    void refreshPaymentProfiles();
  }
  if (target === "overview") {
    requestProviderStatusRefresh();
    requestOverviewIntelligenceRefresh();
  } else {
    clearOverviewIntelligenceTimer();
  }
  if (
    target === "explorer"
    && !state.explorerResult
    && !state.explorerLoading
    && !state.explorerError
  ) {
    loadMarketExplorer();
  }
  if (target === "compare") {
    renderComparisonSelection();
    if (state.comparisonResult) renderComparisonResult();
  }

  // The one live tick subscription follows the single chart instance, which is
  // now mounted on Overview by default and still available in Markets/Workspace.
  const keepLive = Boolean(slot);
  if (keepLive) {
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

function updateWatchlistFromRegistry() {
  const descriptor = providerDescriptor(currentParams().provider);
  if (!descriptor) return;
  const choices = Object.keys(descriptor.supported_symbols || {}).slice(0, 4);
  const buttons = [...document.querySelectorAll("[data-watch-symbol]")];
  buttons.forEach((button, index) => {
    const symbol = choices[index];
    if (!symbol) return;
    button.dataset.watchSymbol = symbol;
    const ticker = button.querySelector(".watch-ticker");
    const meta = button.querySelector(".watch-meta");
    if (ticker) ticker.textContent = symbol;
    if (meta) meta.textContent = descriptor.name;
  });
}

function setupWatchlist() {
  document.querySelectorAll("[data-watch-symbol]").forEach((button) => {
    button.addEventListener("click", () => {
      const symbol = button.dataset.watchSymbol;
      if (!symbol) return;
      setElementValue("symbol-input", symbol);
      setElementValue("trade-symbol", symbol);
      document.querySelectorAll("[data-watch-symbol]").forEach((item) => {
        item.classList.toggle("is-selected", item === button);
      });
      syncWorkspaceContext();
      showView("overview");
      applyMarketSelection();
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

function showSelectionError(reason, symbol, descriptor, alternatives = []) {
  loadSequence += 1;
  resetMarketDataState({ render: false });
  updateMarketLoadControls(descriptor);
  const label = descriptor ? descriptor.name : "selected provider";
  const message = `${reason}: ${symbol || "—"} is not a registered market for ${label}. No historical fallback or invented price is shown.`;
  renderLiveStatus("unavailable", { message });
  setBadge("data-status", reason, "error");
  setBadge("live-status-badge", reason, "error");
  setBadge("overview-chart-live-badge", reason, "error");
  setSourceBadge("data-source", `Chart: ${reason.toLowerCase()}`, "unavailable");
  setText("data-source-detail", message);
  setText("data-note", message);
  setText("chart-error", message);
  setText("workspace-chart-error", message);
  showAnalysisError(message);
  renderOverview();
  renderWorkspaceMarket();
  renderUnsupportedSymbol(reason, alternatives, descriptor);
}

function showNoAvailableSymbols(descriptor) {
  loadSequence += 1;
  resetMarketDataState({ render: false });
  updateMarketLoadControls(descriptor);
  const providerName = descriptor?.name || "Selected provider";
  const hasNoSymbols = Boolean(descriptor?.implemented);
  const message = hasNoSymbols
    ? `${providerName} currently has no registered or available symbols. Chart loading is disabled; no symbol, price, or historical data was substituted.`
    : `${providerName} is not an implemented market-data provider. Chart loading is disabled; no symbol, price, or historical data was substituted.`;
  const reason = hasNoSymbols ? "NO REGISTERED/AVAILABLE SYMBOLS" : "PROVIDER UNAVAILABLE";
  renderLiveStatus("unavailable", { message });
  setBadge("data-status", hasNoSymbols ? "No symbols available" : "Unavailable", "error");
  setBadge("live-status-badge", "Unavailable", "error");
  setBadge("overview-chart-live-badge", "Unavailable", "error");
  setSourceBadge("data-source", "Chart: unavailable", "unavailable");
  setText("data-source-detail", message);
  setText("data-note", message);
  setText("chart-error", message);
  setText("workspace-chart-error", message);
  showAnalysisError(message);
  renderUnsupportedSymbol(reason, [], descriptor);
  renderOverviewProviderStatus();
  renderOverview();
  renderWorkspaceMarket();
}

function writeSelection(providerId, symbol, interval) {
  PROVIDER_SELECT_IDS.forEach((id) => setElementValue(id, providerId));
  SYMBOL_INPUT_IDS.forEach((id) => setElementValue(id, symbol));
  INTERVAL_SELECT_IDS.forEach((id) => setElementValue(id, interval));
  setElementValue("trade-symbol", symbol);
  syncOverviewControls();
  syncWorkspaceContext();
  updateWatchlistFromRegistry();
  renderWorkspaceSelectedProvider();
}

function applyProviderChange(providerId) {
  const descriptor = providerDescriptor(providerId);
  if (!descriptor) {
    writeSelection(providerId, "", currentParams().interval);
    updateMarketLoadControls(null);
    showSelectionError("UNSUPPORTED PROVIDER", providerId, null, []);
    return;
  }
  const selection = providerSelectionFromRegistry(
    providerDescriptors(),
    descriptor.id,
    currentParams().symbol,
    currentParams().interval
  );
  writeSelection(selection.providerId, selection.symbol, selection.interval);
  updateMarketLoadControls(descriptor);
  if (!selection.available) {
    showNoAvailableSymbols(descriptor);
    requestProviderStatusRefresh();
    return;
  }
  clearUnsupportedSymbol();
  loadMarketAndAnalysis();
  requestProviderStatusRefresh();
}

function applyMarketSelection() {
  const params = currentParams();
  const descriptor = providerDescriptor(params.provider);
  if (!descriptor) {
    showSelectionError("UNSUPPORTED PROVIDER", params.provider, null, []);
    return;
  }
  if (!hasRegisteredSymbols(descriptor)) {
    writeSelection(descriptor.id, "", params.interval);
    showNoAvailableSymbols(descriptor);
    return;
  }
  updateMarketLoadControls(descriptor);
  const resolved = resolveProviderSymbol(params.provider, params.symbol);
  if (!resolved.ok) {
    showSelectionError(resolved.reason, params.symbol, descriptor, resolved.alternatives);
    return;
  }
  writeSelection(descriptor.id, resolved.symbol, params.interval);
  clearUnsupportedSymbol();
  loadMarketAndAnalysis();
  requestProviderStatusRefresh();
}

function applyWorkspaceSelection() {
  const provider = document.getElementById("workspace-provider-select");
  const symbol = document.getElementById("workspace-symbol-input");
  const interval = document.getElementById("workspace-interval-select");
  if (provider) setElementValue("provider-select", provider.value);
  if (symbol) setElementValue("symbol-input", symbol.value.trim());
  if (interval) setElementValue("interval-select", interval.value);
  applyMarketSelection();
}

function applyOverviewSelection() {
  const provider = document.getElementById("overview-provider-select");
  const symbol = document.getElementById("overview-symbol-input");
  const interval = document.getElementById("overview-interval-select");
  if (provider) setElementValue("provider-select", provider.value);
  if (symbol) setElementValue("symbol-input", symbol.value.trim());
  if (interval) setElementValue("interval-select", interval.value);
  applyMarketSelection();
}

function setupWorkspaceControls() {
  const workspaceProvider = document.getElementById("workspace-provider-select");
  if (workspaceProvider) {
    workspaceProvider.addEventListener("change", (event) => applyProviderChange(event.target.value));
  }
  ["workspace-symbol-input", "workspace-interval-select"].forEach((id) => {
    const element = document.getElementById(id);
    if (element) element.addEventListener("change", applyWorkspaceSelection);
  });
  const loadButton = document.getElementById("workspace-load-button");
  if (loadButton) loadButton.addEventListener("click", applyWorkspaceSelection);

  const fitButton = document.getElementById("workspace-fit-button");
  if (fitButton) {
    fitButton.addEventListener("click", () => {
      if (state.charts) fitCharts(state.charts, visibility());
    });
  }
  const chartFitButton = document.getElementById("chart-fit-button");
  if (chartFitButton) {
    chartFitButton.addEventListener("click", () => {
      if (state.charts) fitCharts(state.charts, visibility());
    });
  }

  const startButton = document.getElementById("workspace-start");
  if (startButton) {
    startButton.addEventListener("click", () => {
      setText(
        "workspace-feedback",
        "Paper ticket opened. Recording a simulated fill there never sends a broker order."
      );
      showView("paper", true);
    });
  }

  ["workspace-strategy", "workspace-risk"].forEach((id) => {
    const element = document.getElementById(id);
    if (element) {
      element.addEventListener("change", () => {
        setText("workspace-feedback", "Review only: this selection does not place a simulated or real order.");
      });
    }
  });
}

function setupOverviewControls() {
  const overviewProvider = document.getElementById("overview-provider-select");
  if (overviewProvider) {
    overviewProvider.addEventListener("change", (event) => applyProviderChange(event.target.value));
  }
  ["overview-symbol-input", "overview-interval-select"].forEach((id) => {
    const element = document.getElementById(id);
    if (element) element.addEventListener("change", applyOverviewSelection);
  });
  const loadButton = document.getElementById("overview-load-button");
  if (loadButton) loadButton.addEventListener("click", applyOverviewSelection);
}

function setupLiveLifecycle() {
  window.addEventListener("pagehide", () => {
    clearOverviewIntelligenceTimer();
    stopLiveStream({ render: false });
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      clearOverviewIntelligenceTimer();
      stopLiveStream({ render: false });
      return;
    }
    if (document.body?.dataset.activeView === "overview") {
      requestOverviewIntelligenceRefresh();
    }
    const visible = [...document.querySelectorAll("[data-view]")].find((section) => !section.hidden);
    if (visible && (CHART_SLOTS[visible.dataset.view] || visible.dataset.view === "overview")) {
      resumeLiveStream();
    }
  });
}

function setupEvents() {
  updateMarketLoadControls(null);
  document.getElementById("load-button").addEventListener("click", applyMarketSelection);
  const providerSelect = document.getElementById("provider-select");
  if (providerSelect) {
    providerSelect.addEventListener("change", (event) => applyProviderChange(event.target.value));
  }
  document.getElementById("trade-form").addEventListener("submit", handleTrade);
  document.getElementById("account-reset").addEventListener("click", handleReset);
  setupAccountRefresh();
  setupChat();
  setupBot();
  setupDemo();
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
  setupWorkspaceControls();
  setupOverviewControls();
  setupWatchlist();
  setupMarketIntelligence();
  setupNavigation();
  setupLiveLifecycle();
}

export async function initDashboard() {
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
      legendElement: document.getElementById("chart-legend"),
    });
    subscribeChartLegend(state.charts, document.getElementById("chart-legend"));
    redrawCharts();
  } catch (error) {
    setText("chart-error", error.message);
  }
  refreshHealth();
  const registryReady = await loadProviderDirectory();
  if (registryReady) {
    loadMarketAndAnalysis();
    // Overview snapshots use the existing registry catalogue and provider chain.
    loadMarketCatalog().then((ready) => {
      if (ready && document.body?.dataset.activeView === "overview") {
        requestOverviewIntelligenceRefresh({ force: true });
      }
    });
  }
  requestAccountRefresh();
  requestProviderStatusRefresh();
  refreshBotStatus();
  refreshDemoStatus();
}
