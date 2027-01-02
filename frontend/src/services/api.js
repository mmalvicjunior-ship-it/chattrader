// Backend API client. Override the base URL with window.CHART_APP_API_BASE_URL
// before the module scripts load (see README).
export const backendBaseUrl =
  (typeof window !== "undefined" && window.CHART_APP_API_BASE_URL) ||
  "http://127.0.0.1:8000";

// In cross-origin deployments (for example Vercel Preview -> Render), the
// CSRF cookie belongs to the API origin and is invisible to document.cookie.
// The authenticated session response carries the exact server-validated token
// so writes can keep sending the double-submit X-CSRF-Token header without
// weakening CSRF or cookie security.
let rememberedCsrfToken = "";

function rememberCsrfToken(payload) {
  const token = payload?.csrf_token;
  if (typeof token === "string" && token) {
    rememberedCsrfToken = token;
  }
}

function clearCsrfToken() {
  rememberedCsrfToken = "";
}

// Render's free-tier staging backend is a single worker that can sleep after
// inactivity (cold starts take tens of seconds) and serves a burst of parallel
// dashboard reads on sign-in. A short 8s budget aborted healthy responses
// before the backend could answer, so ordinary API calls get a realistic
// budget while still surfacing a genuine timeout instead of hiding it.
export const API_TIMEOUT_MS = 30000;
// Demo simulation status/lifecycle calls are the primary dashboard feedback
// path; allow a full Render cold-start wake-up before declaring them failed.
export const DEMO_SIMULATION_TIMEOUT_MS = 60000;
// Explorer and comparison requests can fetch several independent public
// snapshots. They need a longer budget than a single chart request.
export const MARKET_INTELLIGENCE_TIMEOUT_MS = 60000;
// Local MT5 agent requests wait for a signed broker observation from the
// operator's Windows terminal (up to 45s for inspect/reconnect, 90s for a cycle).
export const MT5_AGENT_TIMEOUT_MS = 60000;
export const MT5_CYCLE_TIMEOUT_MS = 100000;
// A preview dispatches one local-agent job (75s backend budget) and an explicit
// confirmation dispatches one execute_order job (60s backend budget) plus a
// possible read-only reconciliation fallback (25s).
export const MT5_PREVIEW_TIMEOUT_MS = 90000;
export const MT5_CONFIRM_TIMEOUT_MS = 115000;

function normalizeHeaders(headers) {
  if (!headers) return {};
  if (typeof headers.entries === "function") {
    return Object.fromEntries(headers.entries());
  }
  return headers;
}

function readCookie(name) {
  if (typeof document === "undefined" || !document.cookie) return "";
  const prefix = `${name}=`;
  for (const part of document.cookie.split(";")) {
    const value = part.trim();
    if (value.startsWith(prefix)) {
      return decodeURIComponent(value.slice(prefix.length));
    }
  }
  return "";
}

function readableDetail(value) {
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.map(readableDetail).filter(Boolean).join("; ");
  if (value && typeof value === "object") {
    return Object.entries(value)
      .map(([key, item]) => `${key}: ${readableDetail(item)}`)
      .filter(Boolean)
      .join("; ");
  }
  return value === null || value === undefined ? "" : String(value);
}

async function requestJson(path, options = {}) {
  const {
    body,
    timeoutMs = API_TIMEOUT_MS,
    signal,
    headers: callerHeaders,
    ...rest
  } = options;
  const controller = new AbortController();
  const limit = Math.max(1, Number(timeoutMs) || API_TIMEOUT_MS);
  let timedOut = false;
  let forwardAbort = null;
  const timeoutId = setTimeout(() => {
    timedOut = true;
    controller.abort(new Error("timeout"));
  }, limit);

  if (signal) {
    forwardAbort = () => controller.abort(signal.reason);
    if (signal.aborted) forwardAbort();
    else signal.addEventListener("abort", forwardAbort, { once: true });
  }

  let response;
  let text;
  try {
    const method = String(rest.method || "GET").toUpperCase();
    const csrfToken =
      method === "GET" || method === "HEAD" || method === "OPTIONS"
        ? ""
        : rememberedCsrfToken || readCookie("chattrader_csrf");
    response = await fetch(`${backendBaseUrl}${path}`, {
      ...rest,
      credentials: "include",
      signal: controller.signal,
      headers: {
        Accept: "application/json",
        ...(csrfToken ? { "X-CSRF-Token": csrfToken } : {}),
        ...normalizeHeaders(callerHeaders),
        ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
      },
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    text = await response.text();
  } catch (error) {
    if (timedOut) {
      throw new Error(
        `The backend did not respond within ${limit} ms. Check the connection and try again.`
      );
    }
    if (signal && signal.aborted) {
      throw new Error("The request was cancelled.");
    }
    throw new Error(`Cannot reach backend at ${backendBaseUrl}: ${error.message}`);
  } finally {
    clearTimeout(timeoutId);
    if (signal && forwardAbort) {
      signal.removeEventListener("abort", forwardAbort);
    }
  }

  let payload;
  try {
    payload = text ? JSON.parse(text) : {};
  } catch {
    payload = { detail: text };
  }
  if (!response.ok) {
    const error = new Error(
      readableDetail(payload.detail) || payload.message || `API error ${response.status}`
    );
    error.status = response.status;
    error.payload = payload;
    if (response.status === 401) {
      clearCsrfToken();
      if (
        typeof window !== "undefined" &&
        typeof window.dispatchEvent === "function" &&
        !path.startsWith("/api/auth/")
      ) {
        window.dispatchEvent(new CustomEvent("chattrader:unauthorized"));
      }
    }
    throw error;
  }
  rememberCsrfToken(payload);
  return payload;
}

function query(params) {
  return new URLSearchParams(params).toString();
}

function validateMarketDataResponse(market, params) {
  const providerLabels = {
    deriv: "Deriv",
    kraken: "Kraken",
    "yahoo-finance": "Yahoo Finance",
  };
  const provider = providerLabels[String(params?.provider || "deriv").toLowerCase()]
    || "Selected provider";
  const symbol = String(params?.symbol || "").trim().toUpperCase();
  const fail = (reason) => {
    throw new Error(
      `${provider} historical data${symbol ? ` for ${symbol}` : ""}: ${reason}`
    );
  };

  if (!market || typeof market !== "object" || Array.isArray(market)) {
    fail("the backend returned an invalid response.");
  }
  if (String(market.symbol || "").toUpperCase() !== symbol) {
    fail(`the backend returned an unexpected symbol (${market.symbol || "missing"}).`);
  }
  if (String(market.interval || "").toLowerCase() !== String(params?.interval || "").toLowerCase()) {
    fail(`the backend returned an unexpected timeframe (${market.interval || "missing"}).`);
  }
  if (!["live", "demo"].includes(market.source)) {
    fail("the response did not identify a valid historical-data source.");
  }
  if (!Array.isArray(market.candles) || market.candles.length === 0) {
    fail("the provider returned no historical candles.");
  }
  if (market.source === "demo" &&
      (market.provider !== "Demo data" || market.provider_status !== "fallback")) {
    fail("simulated data was not identified as a labelled fallback.");
  }
  if (market.source === "live" &&
      (!market.provider || market.provider === "Demo data" ||
        !["ok", "fallback"].includes(market.provider_status))) {
    fail("the live source could not be verified.");
  }
  if (String(params?.provider || "").toLowerCase() === "kraken" &&
      (market.source !== "live" || market.provider !== "Kraken public market data")) {
    fail("the response did not come from the selected Kraken market.");
  }

  let previousTime = -Infinity;
  for (const candle of market.candles) {
    const time = typeof candle?.time === "number"
      ? candle.time * 1000
      : Date.parse(String(candle?.time || ""));
    const open = Number(candle?.open);
    const high = Number(candle?.high);
    const low = Number(candle?.low);
    const close = Number(candle?.close);
    const volume = Number(candle?.volume);
    if (!Number.isFinite(time) || time <= previousTime ||
        ![open, high, low, close].every((price) => Number.isFinite(price) && price > 0) ||
        !Number.isFinite(volume) || volume < 0 ||
        high < Math.max(open, low, close) || low > Math.min(open, high, close)) {
      fail("the backend returned invalid or unordered OHLC candles.");
    }
    previousTime = time;
  }

  return market;
}

export function checkHealth(options = {}) {
  return requestJson("/api/health", options);
}

export function getMarketData(params, options = {}) {
  return requestJson(`/api/market/data?${query(params)}`, options)
    .then((market) => validateMarketDataResponse(market, params));
}

export function getAnalysis(params, options = {}) {
  return requestJson(`/api/analysis?${query(params)}`, options);
}

export function getDerivIntegrationStatus(options = {}) {
  return requestJson("/api/integrations/deriv", options);
}

export function testDerivIntegration(options = {}) {
  return requestJson("/api/integrations/deriv/test", {
    ...options,
    method: "POST",
  });
}

// Official Deriv API DEMO-only automated trading controls. The server stores
// the credential encrypted, never returns it, and refuses real-money accounts.
// Trading calls use a longer budget for Render cold starts and OTP round-trips.
export const DERIV_TRADING_TIMEOUT_MS = 60000;

function derivTradingOptions(options = {}) {
  return { timeoutMs: DERIV_TRADING_TIMEOUT_MS, ...options };
}

export function getDerivTradingStatus(options = {}) {
  return requestJson("/api/deriv-trading/status", derivTradingOptions(options));
}

export function getDerivTradingInstruments(limit = 100, options = {}) {
  return requestJson(`/api/deriv-trading/instruments?limit=${encodeURIComponent(limit)}`, derivTradingOptions(options));
}

export function getDerivTradingContracts(symbol = "R_50", options = {}) {
  return requestJson(`/api/deriv-trading/contracts?symbol=${encodeURIComponent(symbol)}`, derivTradingOptions(options));
}

export function getDerivTradingQuote(symbol = "R_50", options = {}) {
  return requestJson(`/api/deriv-trading/quote?symbol=${encodeURIComponent(symbol)}`, derivTradingOptions(options));
}

export function connectDerivDemoTrading(payload, options = {}) {
  return requestJson("/api/deriv-trading/connect", derivTradingOptions({ ...options, method: "POST", body: payload }));
}

export function disconnectDerivDemoTrading(options = {}) {
  return requestJson("/api/deriv-trading/disconnect", derivTradingOptions({ ...options, method: "POST" }));
}

export function updateDerivDemoSettings(payload, options = {}) {
  return requestJson("/api/deriv-trading/settings", derivTradingOptions({ ...options, method: "PUT", body: payload }));
}

export function startDerivDemoTrading(options = {}) {
  return requestJson("/api/deriv-trading/start", derivTradingOptions({ ...options, method: "POST" }));
}

export function stopDerivDemoTrading(options = {}) {
  return requestJson("/api/deriv-trading/stop", derivTradingOptions({ ...options, method: "POST" }));
}

export function emergencyStopDerivDemoTrading(payload = {}, options = {}) {
  return requestJson("/api/deriv-trading/emergency-stop", derivTradingOptions({ ...options, method: "POST", body: payload }));
}

export function clearDerivDemoEmergencyStop(options = {}) {
  return requestJson("/api/deriv-trading/clear-emergency-stop", derivTradingOptions({ ...options, method: "POST" }));
}

export function syncDerivDemoTrading(options = {}) {
  return requestJson("/api/deriv-trading/sync", derivTradingOptions({ ...options, method: "POST" }));
}

export function getDerivDemoPositions(options = {}) {
  return requestJson("/api/deriv-trading/positions", derivTradingOptions(options));
}

export function getDerivDemoHistory(limit = 50, options = {}) {
  return requestJson(`/api/deriv-trading/history?limit=${encodeURIComponent(limit)}`, derivTradingOptions(options));
}

export function getDerivDemoOrders(limit = 50, options = {}) {
  return requestJson(`/api/deriv-trading/orders?limit=${encodeURIComponent(limit)}`, derivTradingOptions(options));
}

export function getDerivDemoEvents(limit = 50, options = {}) {
  return requestJson(`/api/deriv-trading/events?limit=${encodeURIComponent(limit)}`, derivTradingOptions(options));
}

export function closeDerivDemoContract(contractId, options = {}) {
  return requestJson("/api/deriv-trading/close", derivTradingOptions({ ...options, method: "POST", body: { contract_id: contractId } }));
}

export function updateDerivDemoLimitOrders(payload, options = {}) {
  return requestJson("/api/deriv-trading/limit-orders", derivTradingOptions({ ...options, method: "POST", body: payload }));
}

export function runDerivDemoCycle(options = {}) {
  return requestJson("/api/deriv-trading/cycle", derivTradingOptions({ ...options, method: "POST" }));
}

export function getProviderDirectory(options = {}) {
  return requestJson("/api/providers", options);
}

// Market intelligence uses the registry-owned catalogue and the existing
// historical provider chain. These calls may load several markets, so they use
// the longer dedicated timeout instead of the single-chart budget.
export function getMarketCatalog(options = {}) {
  return requestJson("/api/market/catalog", {
    ...options,
    timeoutMs: options.timeoutMs ?? MARKET_INTELLIGENCE_TIMEOUT_MS,
  });
}

export function exploreMarkets(payload, options = {}) {
  return requestJson("/api/market/explorer", {
    ...options,
    method: "POST",
    body: payload,
    timeoutMs: options.timeoutMs ?? MARKET_INTELLIGENCE_TIMEOUT_MS,
  });
}

export function compareMarkets(payload, options = {}) {
  return requestJson("/api/market/compare", {
    ...options,
    method: "POST",
    body: payload,
    timeoutMs: options.timeoutMs ?? MARKET_INTELLIGENCE_TIMEOUT_MS,
  });
}

export function getProviderStatus(providerId, options = {}) {
  return requestJson(`/api/providers/${encodeURIComponent(providerId)}`, options);
}

export function testProvider(providerId, options = {}) {
  return requestJson(`/api/providers/${encodeURIComponent(providerId)}/test`, {
    ...options,
    method: "POST",
  });
}

// Existing-account recognition (read-only/paper only). Secrets are sent once
// over HTTPS to verify the account and are never stored by the backend; the
// responses contain only masked identities. Verification can involve an
// external provider or a local terminal, so it gets a longer budget.
export const ACCOUNT_CONNECTION_TIMEOUT_MS = 30000;

export function getAccountConnections(options = {}) {
  return requestJson("/api/account-connections", options);
}

export function connectProviderAccount(providerId, payload = {}, options = {}) {
  return requestJson(
    `/api/account-connections/${encodeURIComponent(providerId)}/connect`,
    {
      ...options,
      method: "POST",
      body: payload,
      timeoutMs: options.timeoutMs ?? ACCOUNT_CONNECTION_TIMEOUT_MS,
    }
  );
}

export function disconnectProviderAccount(connectionId, options = {}) {
  return requestJson(
    `/api/account-connections/${encodeURIComponent(connectionId)}/disconnect`,
    { ...options, method: "POST" }
  );
}

export function activateProviderAccount(connectionId, options = {}) {
  return requestJson(
    `/api/account-connections/${encodeURIComponent(connectionId)}/activate`,
    { ...options, method: "POST" }
  );
}

// Connect Your Market Platform onboarding. The backend persists only the
// signed-in user's platform choice (selected / connected / skipped); no
// broker credential is ever sent by onboarding. Connecting runs one real
// read-only provider check server-side, so it gets the longer budget.
export const ONBOARDING_TIMEOUT_MS = 30000;

export function getOnboardingStatus(options = {}) {
  return requestJson("/api/onboarding", options);
}

export function selectOnboardingPlatform(providerId, options = {}) {
  return requestJson("/api/onboarding/select", {
    ...options,
    method: "POST",
    body: { provider_id: providerId },
  });
}

export function connectOnboardingPlatform(providerId, options = {}) {
  return requestJson("/api/onboarding/connect", {
    ...options,
    method: "POST",
    body: { provider_id: providerId },
    timeoutMs: options.timeoutMs ?? ONBOARDING_TIMEOUT_MS,
  });
}

export function skipOnboarding(options = {}) {
  return requestJson("/api/onboarding/skip", { ...options, method: "POST" });
}

export function disconnectOnboarding(options = {}) {
  return requestJson("/api/onboarding/disconnect", { ...options, method: "POST" });
}

// Payment readiness for EcoCash and credit/debit card (gateway hosted
// checkout): live processing stays disabled and no credential is ever sent
// or collected by Chattrader — no card numbers, CVVs or EcoCash PINs. The
// transaction endpoints are owner-scoped; a created transaction is only a
// pending ledger entry until a verified provider callback confirms it.
export function getPaymentCapabilities(options = {}) {
  return requestJson("/api/payments/capabilities", options);
}

export function getPaymentTransactions(options = {}) {
  return requestJson("/api/payments/transactions", options);
}

export function createPaymentTransaction(payload, options = {}) {
  return requestJson("/api/payments/transactions", {
    ...options,
    method: "POST",
    body: payload,
  });
}

export function initiatePaymentTransaction(reference, options = {}) {
  return requestJson(
    `/api/payments/transactions/${encodeURIComponent(reference)}/initiate`,
    { ...options, method: "POST" }
  );
}

export function checkPaymentTransactionStatus(reference, options = {}) {
  return requestJson(
    `/api/payments/transactions/${encodeURIComponent(reference)}/check-status`,
    { ...options, method: "POST" }
  );
}

export function cancelPaymentTransaction(reference, options = {}) {
  return requestJson(
    `/api/payments/transactions/${encodeURIComponent(reference)}/cancel`,
    { ...options, method: "POST" }
  );
}

export function mockConfirmPaymentTransaction(reference, outcome, options = {}) {
  return requestJson(
    `/api/payments/transactions/${encodeURIComponent(reference)}/mock-confirm`,
    { ...options, method: "POST", body: { outcome } }
  );
}

export function requestPaymentRefund(reference, options = {}) {
  return requestJson(
    `/api/payments/transactions/${encodeURIComponent(reference)}/refund-request`,
    { ...options, method: "POST" }
  );
}

export function mockConfirmPaymentRefund(reference, outcome, options = {}) {
  return requestJson(
    `/api/payments/transactions/${encodeURIComponent(reference)}/mock-confirm-refund`,
    { ...options, method: "POST", body: { outcome } }
  );
}

// Owner payment/merchant profile and customer profile summary. The owner
// routes are server-authorised: non-owners receive 403 and the frontend never
// renders their fields. Only a masked phone suffix ever crosses the wire.
export function getCustomerPaymentProfile(options = {}) {
  return requestJson("/api/payment-profiles/me", options);
}

export function getOwnerPaymentProfile(options = {}) {
  return requestJson("/api/payment-profiles/owner", options);
}

export function saveOwnerPaymentProfile(payload, options = {}) {
  return requestJson("/api/payment-profiles/owner", {
    ...options,
    method: "POST",
    body: payload,
  });
}

// Owner-only settlement overview and verified settlement annotation. Provider
// verification is never inferred from a browser redirect.
export function getOwnerPaymentDashboard(options = {}) {
  return requestJson("/api/payments/owner-dashboard", options);
}

export function setOwnerPaymentSettlement(payload, options = {}) {
  return requestJson("/api/payments/owner-dashboard/settlement", {
    ...options,
    method: "POST",
    body: payload,
  });
}

// Withdrawal management: verified broker balance, operator-verified masked
// destinations, duplicate-protected requests, owner review and audit history.
export function getWithdrawalCapabilities(options = {}) {
  return requestJson("/api/withdrawals/capabilities", options);
}

export function getWithdrawableBalance(options = {}) {
  return requestJson("/api/withdrawals/balance", options);
}

export function getWithdrawalRequests(options = {}) {
  return requestJson("/api/withdrawals/requests", options);
}

export function createWithdrawalRequest(payload, options = {}) {
  return requestJson("/api/withdrawals/requests", {
    ...options,
    method: "POST",
    body: payload,
  });
}

export function getWithdrawalAudit(requestId, options = {}) {
  return requestJson(
    `/api/withdrawals/requests/${encodeURIComponent(requestId)}/audit`,
    options
  );
}

export function setOwnerWithdrawalStatus(requestId, payload, options = {}) {
  return requestJson(`/api/withdrawals/owner/${encodeURIComponent(requestId)}/status`, {
    ...options,
    method: "POST",
    body: payload,
  });
}

// Verified MetaTrader 5 automated trading controls. Local terminal execution
// only; hosted deployments honestly report unavailable.
export function getMt5TradingStatus(options = {}) {
  return requestJson("/api/mt5-trading/status", {
    timeoutMs: MT5_AGENT_TIMEOUT_MS,
    ...options,
  });
}

export function getMt5TradingHistory(limit = 50, options = {}) {
  return requestJson(`/api/mt5-trading/history?limit=${encodeURIComponent(limit)}`, {
    timeoutMs: MT5_AGENT_TIMEOUT_MS,
    ...options,
  });
}

export function updateMt5TradingSettings(payload, options = {}) {
  return requestJson("/api/mt5-trading/settings", {
    timeoutMs: MT5_AGENT_TIMEOUT_MS,
    ...options,
    method: "PUT",
    body: payload,
  });
}

export function runMt5TradingCycle(options = {}) {
  return requestJson("/api/mt5-trading/cycle", {
    timeoutMs: MT5_CYCLE_TIMEOUT_MS,
    ...options,
    method: "POST",
  });
}

export function authorizeMt5LiveTrading(payload, options = {}) {
  return requestJson("/api/mt5-trading/authorize-live", {
    timeoutMs: MT5_AGENT_TIMEOUT_MS,
    ...options,
    method: "POST",
    body: payload,
  });
}

export function emergencyStopMt5Trading(options = {}) {
  return requestJson("/api/mt5-trading/emergency-stop", {
    timeoutMs: MT5_AGENT_TIMEOUT_MS,
    ...options,
    method: "POST",
  });
}

export function reconnectMt5Trading(options = {}) {
  return requestJson("/api/mt5-trading/reconnect", {
    timeoutMs: MT5_AGENT_TIMEOUT_MS,
    ...options,
    method: "POST",
  });
}

// Explicit-confirmation DEMO order flow. Preparing a preview never sends an
// order; only confirmMt5DemoOrder with the exact phrase and binding token may
// submit one DEMO order to the verified local agent.
export function getMt5Previews(options = {}) {
  return requestJson("/api/mt5-trading/previews", {
    timeoutMs: MT5_AGENT_TIMEOUT_MS,
    ...options,
  });
}

export function prepareMt5DemoPreview(payload = {}, options = {}) {
  return requestJson("/api/mt5-trading/preview", {
    timeoutMs: MT5_PREVIEW_TIMEOUT_MS,
    ...options,
    method: "POST",
    body: payload,
  });
}

export function confirmMt5DemoOrder(payload, options = {}) {
  return requestJson("/api/mt5-trading/confirm", {
    timeoutMs: MT5_CONFIRM_TIMEOUT_MS,
    ...options,
    method: "POST",
    body: payload,
  });
}

export function reconcileMt5DemoOrder(payload, options = {}) {
  return requestJson("/api/mt5-trading/reconcile", {
    timeoutMs: MT5_AGENT_TIMEOUT_MS,
    ...options,
    method: "POST",
    body: payload,
  });
}

export function sendChatMessage(payload, options = {}) {
  return requestJson("/api/chat", {
    method: "POST",
    body: payload,
    // A question with selected markets fetches several independent snapshots.
    // It needs the market-intelligence budget, not the single-chart budget.
    timeoutMs:
      options.timeoutMs
      ?? (Array.isArray(payload?.markets) && payload.markets.length
        ? MARKET_INTELLIGENCE_TIMEOUT_MS
        : API_TIMEOUT_MS),
    ...options,
  });
}

export function getPaperAccount(options = {}) {
  return requestJson("/api/paper/account", options);
}

// Mark-to-market is an explicit read-only overlay. The backend never writes the
// current price to SQLite, so failed lookups can fall back to the last fill.
export function getMarkedPaperAccount(options = {}) {
  return requestJson(`/api/paper/account?${query({ mark_prices: "true" })}`, options);
}

export function placePaperTrade(trade, options = {}) {
  return requestJson("/api/paper/trade", { method: "POST", body: trade, ...options });
}

export function resetPaperAccount(options = {}) {
  return requestJson("/api/paper/reset", { method: "POST", ...options });
}

export function getBotStatus(options = {}) {
  return requestJson("/api/bot/status", options);
}

export function getBotSession(options = {}) {
  return requestJson("/api/bot/session", options);
}

export function getBotHistory(options = {}) {
  return requestJson("/api/bot/history", options);
}

export function startBot(payload, options = {}) {
  return requestJson("/api/bot/start", { method: "POST", body: payload, ...options });
}

export function pauseBot(options = {}) {
  return requestJson("/api/bot/pause", { method: "POST", ...options });
}

export function resumeBot(options = {}) {
  return requestJson("/api/bot/resume", { method: "POST", ...options });
}

export function stopBot(options = {}) {
  return requestJson("/api/bot/stop", { method: "POST", ...options });
}

export function updateBotSettings(settings, options = {}) {
  return requestJson("/api/bot/settings", { method: "POST", body: settings, ...options });
}

// Isolated Demo Simulation Mode. These endpoints use a separate demo-only
// account and deterministic offline prices; they never touch live paper trading.
export function getDemoStatus(options = {}) {
  return requestJson("/api/demo/status", {
    timeoutMs: options.timeoutMs ?? DEMO_SIMULATION_TIMEOUT_MS,
    ...options,
  });
}

export function startDemo(options = {}) {
  return requestJson("/api/demo/start", {
    method: "POST",
    timeoutMs: options.timeoutMs ?? DEMO_SIMULATION_TIMEOUT_MS,
    ...options,
  });
}

export function pauseDemo(options = {}) {
  return requestJson("/api/demo/pause", {
    method: "POST",
    timeoutMs: options.timeoutMs ?? DEMO_SIMULATION_TIMEOUT_MS,
    ...options,
  });
}

export function resumeDemo(options = {}) {
  return requestJson("/api/demo/resume", {
    method: "POST",
    timeoutMs: options.timeoutMs ?? DEMO_SIMULATION_TIMEOUT_MS,
    ...options,
  });
}

export function resetDemo(options = {}) {
  return requestJson("/api/demo/reset", {
    method: "POST",
    timeoutMs: options.timeoutMs ?? DEMO_SIMULATION_TIMEOUT_MS,
    ...options,
  });
}

// Authentication. The backend sets an HttpOnly session cookie and an API-scoped
// CSRF cookie; no session token is ever returned in JSON. Authenticated session
// responses include only the CSRF token for cross-origin browser writes.
export function getCurrentUser(options = {}) {
  return requestJson("/api/auth/me", options);
}

export function registerAccount(credentials, options = {}) {
  return requestJson("/api/auth/register", {
    ...options,
    method: "POST",
    body: credentials,
  });
}

export function loginAccount(credentials, options = {}) {
  return requestJson("/api/auth/login", {
    ...options,
    method: "POST",
    body: credentials,
  });
}

export function logoutAccount(options = {}) {
  return requestJson("/api/auth/logout", { ...options, method: "POST" }).then(
    (payload) => {
      clearCsrfToken();
      return payload;
    }
  );
}
