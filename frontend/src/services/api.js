// Backend API client. Override the base URL with window.CHART_APP_API_BASE_URL
// before the module scripts load (see README).
export const backendBaseUrl =
  (typeof window !== "undefined" && window.CHART_APP_API_BASE_URL) ||
  "http://127.0.0.1:8000";

export const API_TIMEOUT_MS = 8000;

function normalizeHeaders(headers) {
  if (!headers) return {};
  if (typeof headers.entries === "function") {
    return Object.fromEntries(headers.entries());
  }
  return headers;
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
    response = await fetch(`${backendBaseUrl}${path}`, {
      ...rest,
      signal: controller.signal,
      headers: {
        Accept: "application/json",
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
    throw new Error(
      readableDetail(payload.detail) || payload.message || `API error ${response.status}`
    );
  }
  return payload;
}

function query(params) {
  return new URLSearchParams(params).toString();
}

export function checkHealth(options = {}) {
  return requestJson("/api/health", options);
}

export function getMarketData(params, options = {}) {
  return requestJson(`/api/market/data?${query(params)}`, options);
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

export function getProviderDirectory(options = {}) {
  return requestJson("/api/providers", options);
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

export function sendChatMessage(payload, options = {}) {
  return requestJson("/api/chat", { method: "POST", body: payload, ...options });
}

export function getPaperAccount(options = {}) {
  return requestJson("/api/paper/account", options);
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

export function stopBot(options = {}) {
  return requestJson("/api/bot/stop", { method: "POST", ...options });
}

export function updateBotSettings(settings, options = {}) {
  return requestJson("/api/bot/settings", { method: "POST", body: settings, ...options });
}
