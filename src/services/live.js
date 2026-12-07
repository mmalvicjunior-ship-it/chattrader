// Browser-side live tick client. It owns at most one WebSocket, normalises
// backend status frames, detects stale data, and always closes on stop().

import { backendBaseUrl } from "./api.js";

export const LIVE_STALE_AFTER_MS = 30000;
const CONNECT_TIMEOUT_MS = 8000;
const STALE_CHECK_MS = 5000;
const RECONNECT_DELAYS = [1000, 2000, 4000, 8000, 8000];
const MAX_SEEN_TICK_KEYS = 2000;

export function liveSocketUrl(base = backendBaseUrl, target = {}) {
  const parsed = new URL(String(base || "http://127.0.0.1:8000"));
  parsed.protocol = parsed.protocol === "https:" ? "wss:" : "ws:";
  parsed.pathname = `${parsed.pathname.replace(/\/$/, "")}/api/live/ticks`;
  parsed.search = "";
  parsed.hash = "";
  if (target.symbol) parsed.searchParams.set("symbol", target.symbol);
  if (target.interval) parsed.searchParams.set("interval", target.interval);
  // Deriv remains the backend default. Kraken is explicit so a stale Deriv
  // stream can never be reused when the user switches providers.
  if (target.providerId && target.providerId !== "deriv") {
    parsed.searchParams.set("provider", target.providerId);
  }
  return parsed.toString();
}

export function createLiveTickClient({
  onTick = () => {},
  onStatus = () => {},
  webSocketFactory = null,
  staleAfterMs = LIVE_STALE_AFTER_MS,
  now = () => Date.now(),
} = {}) {
  const makeSocket = webSocketFactory || ((url) => new WebSocket(url));
  let socket = null;
  let desired = null;
  let generation = 0;
  let intentionalStop = false;
  let connectTimer = null;
  let reconnectTimer = null;
  let staleTimer = null;
  let reconnectAttempts = 0;
  let seenTickKeys = new Set();
  let seenTickKeyOrder = [];
  let newestTickEpoch = null;
  let lastTickAt = null;
  let status = "disconnected";

  function clearTimers() {
    if (connectTimer) window.clearTimeout(connectTimer);
    if (reconnectTimer) window.clearTimeout(reconnectTimer);
    if (staleTimer) window.clearInterval(staleTimer);
    connectTimer = null;
    reconnectTimer = null;
    staleTimer = null;
  }

  function emitStatus(nextStatus, extra = {}) {
    status = nextStatus;
    onStatus({
      status: nextStatus,
      provider: desired?.provider || "Deriv public market data",
      symbol: desired?.symbol || null,
      provider_symbol: desired?.providerSymbol || null,
      interval: desired?.interval || null,
      lastTickAt,
      ...extra,
    });
  }

  function closeSocket() {
    if (!socket) return;
    const closing = socket;
    socket = null;
    try {
      closing.close();
    } catch {
      // A socket that is already closed needs no further cleanup.
    }
  }

  function scheduleReconnect() {
    if (intentionalStop || !desired || reconnectTimer) return;
    const delay = RECONNECT_DELAYS[
      Math.min(reconnectAttempts, RECONNECT_DELAYS.length - 1)
    ];
    reconnectAttempts += 1;
    emitStatus("reconnecting", { message: `Retrying live ticks in ${delay / 1000}s…` });
    reconnectTimer = window.setTimeout(() => {
      reconnectTimer = null;
      open();
    }, delay);
  }

  function checkStale() {
    if (status !== "live" || lastTickAt === null) return;
    if (now() - lastTickAt <= staleAfterMs) return;
    emitStatus("stale", {
      message: "No validated live tick has arrived recently. Chart shows the last received price.",
    });
  }

  function open() {
    if (intentionalStop || !desired) return;
    const activeGeneration = generation;
    emitStatus("connecting", { message: "Connecting to public live ticks…" });

    try {
      socket = makeSocket(liveSocketUrl(desired.baseUrl || backendBaseUrl, desired));
    } catch (error) {
      scheduleReconnect();
      return;
    }
    const current = socket;
    connectTimer = window.setTimeout(() => {
      if (activeGeneration !== generation || socket !== current) return;
      if (current.readyState !== 1) current.close();
    }, CONNECT_TIMEOUT_MS);

    current.onopen = () => {
      if (activeGeneration !== generation) return;
      if (connectTimer) window.clearTimeout(connectTimer);
      connectTimer = null;
    };

    current.onmessage = (event) => {
      if (activeGeneration !== generation || socket !== current) return;
      let frame;
      try {
        frame = JSON.parse(String(event.data));
      } catch {
        return;
      }
      if (!frame || typeof frame !== "object") return;

      if (frame.type === "status") {
        if (frame.status === "live" || frame.status === "connecting") {
          reconnectAttempts = 0;
        }
        emitStatus(frame.status, {
          provider: frame.provider || desired.provider,
          symbol: frame.symbol || desired.symbol,
          provider_symbol: frame.provider_symbol || desired.providerSymbol,
          interval: frame.interval || desired.interval,
          message: frame.message || "",
          last_error: frame.last_error || null,
        });
        return;
      }
      if (frame.type !== "tick") return;

      const epoch = Number(frame.epoch);
      const quote = Number(frame.quote);
      if (!Number.isFinite(epoch) || epoch <= 0 || !Number.isFinite(quote) || quote <= 0) {
        return;
      }
      if (newestTickEpoch !== null && epoch < newestTickEpoch) return;
      const tradeId = frame.trade_id;
      const key = tradeId !== null && tradeId !== undefined
        ? `trade:${String(tradeId)}`
        : `${epoch}:${quote}`;
      if (seenTickKeys.has(key)) return;
      if (seenTickKeyOrder.length >= MAX_SEEN_TICK_KEYS) {
        const oldest = seenTickKeyOrder.shift();
        if (oldest !== undefined) seenTickKeys.delete(oldest);
      }
      seenTickKeys.add(key);
      seenTickKeyOrder.push(key);
      newestTickEpoch = epoch;
      lastTickAt = now();
      if (status !== "live") emitStatus("live", { message: "Live ticks arriving." });
      onTick(frame);
    };

    current.onerror = () => {
      if (activeGeneration !== generation || socket !== current) return;
      // Browsers intentionally hide WebSocket error details; onclose drives retry.
    };

    current.onclose = () => {
      if (activeGeneration !== generation) return;
      if (socket === current) socket = null;
      if (connectTimer) window.clearTimeout(connectTimer);
      connectTimer = null;
      if (!intentionalStop) scheduleReconnect();
    };

    if (!staleTimer) staleTimer = window.setInterval(checkStale, STALE_CHECK_MS);
  }

  function start(config = {}) {
    const next = {
      symbol: String(config.symbol || "").trim().toUpperCase(),
      providerSymbol: String(config.providerSymbol || "").trim(),
      interval: String(config.interval || "").trim().toLowerCase(),
      provider: config.provider || "Deriv public market data",
      providerId: config.providerId || "deriv",
      baseUrl: config.baseUrl || backendBaseUrl,
    };
    if (!next.symbol || !next.interval) return;
    const sameTarget = desired
      && desired.symbol === next.symbol
      && desired.providerSymbol === next.providerSymbol
      && desired.interval === next.interval
      && desired.providerId === next.providerId;
    if (sameTarget && !intentionalStop && (socket || reconnectTimer)) return;

    generation += 1;
    intentionalStop = false;
    clearTimers();
    closeSocket();
    desired = next;
    reconnectAttempts = 0;
    seenTickKeys = new Set();
    seenTickKeyOrder = [];
    newestTickEpoch = null;
    lastTickAt = null;
    status = "disconnected";
    open();
  }

  function stop() {
    generation += 1;
    intentionalStop = true;
    clearTimers();
    closeSocket();
    desired = null;
    seenTickKeys = new Set();
    seenTickKeyOrder = [];
    newestTickEpoch = null;
    reconnectAttempts = 0;
    emitStatus("disconnected", { message: "Live ticks stopped." });
  }

  return {
    start,
    stop,
    get status() {
      return status;
    },
    get connected() {
      return Boolean(socket && socket.readyState === 1 && status === "live");
    },
  };
}
