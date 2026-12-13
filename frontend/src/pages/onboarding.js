// Connect Your Market Platform onboarding.
//
// Shown after registration / sign-in (and again on demand from Manage
// Connections) until the user either verifies one read-only market-data
// platform or chooses "Skip for now". The choice is stored per user on the
// backend, so it survives normal sign-outs and sign-ins. Onboarding never
// asks for a broker password or any other credential: public providers are
// verified with one real read-only request, MetaTrader can only verify
// market data from a genuinely running local terminal/bridge, and Yahoo
// Finance is historical data only. Optional masked account recognition
// (MT5 terminal, Deriv token, Kraken key) stays on the Connections page.

import {
  connectOnboardingPlatform,
  disconnectOnboarding,
  getOnboardingStatus,
  selectOnboardingPlatform,
  skipOnboarding,
} from "../services/api.js";
import { PLATFORMS } from "./connections.js";

export const ONBOARDING_PROVIDER_IDS = [
  "deriv",
  "kraken",
  "metatrader-4",
  "metatrader-5",
  "yahoo-finance",
];

export const ONBOARDING_STATE_LABELS = {
  connected: "Connected",
  not_connected: "Not connected",
  requires_configuration: "Requires configuration",
  not_supported_yet: "Not supported yet",
};

export const MARKET_DATA_STATE_LABELS = {
  available: "Market data available",
  unavailable: "Market data unavailable",
};

const STATE_BADGE_CLASSES = {
  connected: "connection-status-connected",
  not_connected: "connection-status-not-tested",
  requires_configuration: "connection-status-requires-credentials",
  not_supported_yet: "connection-status-planned",
};

const PROCESS_STEPS = {
  deriv: [
    "No Deriv login, token or password is needed for public market data.",
    "Connect & verify makes one real, read-only public request and reports Connected only when it succeeds.",
    "Optional read-only account recognition with a read-only-scope token stays in Connections — it is never part of onboarding.",
  ],
  kraken: [
    "No Kraken login, API key or password is needed for public market data.",
    "Connect & verify makes one real, read-only public request and reports Connected only when it succeeds.",
    "Optional read/query-only key verification stays in Connections — it is never part of onboarding.",
  ],
  "metatrader-5": [
    "Run Chattrader on the same machine as MetaTrader 5: install and start the terminal there, then log in to your broker account inside the terminal itself. The hosted website runs on a server and cannot reach a terminal on your computer — on the hosted site, choose Deriv, Kraken or Yahoo Finance instead, or run Chattrader locally to use MetaTrader 5.",
    "Never enter your MetaTrader 5 password into Chattrader — it is not requested here or anywhere in the app.",
    "Verify makes one real, read-only request to the local terminal. Until the terminal genuinely answers, MetaTrader 5 stays Requires configuration and is never shown as connected.",
  ],
  "metatrader-4": [
    "Run Chattrader on the same machine as MetaTrader 4: install and start MT4 there, compile the bundled Chattrader_ReadOnly_Bridge.mq4 expert advisor, and attach it to a chart. The hosted website runs on a server and cannot read a bridge on your computer — on the hosted site, choose Deriv, Kraken or Yahoo Finance instead, or run Chattrader locally to use MetaTrader 4.",
    "The bridge publishes market data only — it deliberately exposes no account identity, so Chattrader cannot recognize an MT4 account and never pretends to.",
    "Verify makes one real, read-only bridge request. Until the bridge heartbeat answers, MetaTrader 4 stays Requires configuration.",
  ],
  "yahoo-finance": [
    "No Yahoo account, login or credentials are used — there is nothing to sign in to.",
    "Connect & verify makes one real, read-only historical-chart request.",
    "Yahoo Finance is historical market data only: delayed snapshots, no live ticks, and no account is ever connected.",
  ],
};

let onboardingStatus = null;
let selectedProviderId = null;
let successPlatform = null;
let busyProviderId = null;
let disconnectBusy = false;
let reopenMode = false;
let initialized = false;
let finishedHandler = null;

function element(id) {
  return typeof document === "undefined" ? null : document.getElementById(id);
}

function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function platformMeta(providerId) {
  return PLATFORMS.find((platform) => platform.id === providerId) || null;
}

function displayName(platform) {
  return platformMeta(platform?.provider_id)?.name || platform?.name || "Market platform";
}

export function onboardingStateLabel(value) {
  const state = typeof value === "string" ? value : value?.onboarding_state;
  return ONBOARDING_STATE_LABELS[state] || "Not connected";
}

export function marketDataStateLabel(value) {
  const state = typeof value === "string" ? value : value?.market_data_state;
  return MARKET_DATA_STATE_LABELS[state] || "Market data unavailable";
}

function statusProviderName(status, providerId) {
  const fromStatus = (status?.platforms || []).find((item) => item.provider_id === providerId);
  return platformMeta(providerId)?.name || fromStatus?.name || providerId || "Market platform";
}

// One plain-language line describing where setup stands, shown near every
// Manage Connections entry point so completion status is never a mystery.
export function onboardingCompletionSummaryText(status) {
  if (!status) {
    return "Market-platform setup: not checked yet. Use Manage Connections to choose a read-only market-data platform.";
  }
  const connectedId = status.connected_provider_id;
  const selectedId = status.selected_provider_id;
  if (status.status === "completed" && connectedId) {
    return `Market-platform setup complete: ${statusProviderName(status, connectedId)} connected and verified (read-only market data). Trading stays simulated (paper).`;
  }
  if (status.status === "skipped") {
    return selectedId
      ? `Market-platform setup skipped for now. Your saved choice is ${statusProviderName(status, selectedId)} — connect & verify it anytime from Manage Connections.`
      : "Market-platform setup skipped for now. Connect a read-only market-data platform anytime from Manage Connections.";
  }
  if (selectedId) {
    return `Market-platform setup in progress: ${statusProviderName(status, selectedId)} selected but not yet verified. Use Manage Connections to connect & verify.`;
  }
  return "Market-platform setup not finished yet: no platform verified. Use Manage Connections to choose a read-only market-data platform.";
}

export function updateOnboardingCompletionSummaries(status) {
  if (typeof document === "undefined") return;
  const text = onboardingCompletionSummaryText(status === undefined ? onboardingStatus : status);
  document.querySelectorAll(".onboarding-completion-summary").forEach((node) => {
    node.textContent = text;
  });
}

export function verifiedCapabilityLabels(platform) {
  const capabilities = platform?.capabilities || {};
  const labels = [];
  if (platform?.historical_only) {
    labels.push("Historical market data only (delayed snapshots)");
  } else if (capabilities.historical_candles) {
    labels.push("Historical candles (OHLC)");
  }
  if (capabilities.live_ticks) {
    labels.push("Live ticks for supported symbols");
  } else {
    labels.push("No live ticks");
  }
  if (platform?.account_connection_supported) {
    labels.push("Existing account recognition available in Connections (read-only, masked only)");
  }
  if (capabilities.demo_account_documented) {
    labels.push("Demo environment documented");
  }
  labels.push("Order placement disabled — paper trading only, no real-money orders");
  return labels;
}

function stateBadge(platform) {
  return make(
    "span",
    `connection-status-badge ${STATE_BADGE_CLASSES[platform.onboarding_state] || "connection-status-not-tested"}`,
    onboardingStateLabel(platform)
  );
}

function marketDataBadge(platform) {
  return make(
    "span",
    `connection-status-badge ${platform.market_data_state === "available" ? "connection-status-connected" : "connection-status-unavailable"}`,
    marketDataStateLabel(platform)
  );
}

function setFeedback(text) {
  const node = element("onboarding-feedback");
  if (node) node.textContent = text || "";
}

function gateElement() {
  return element("onboarding-gate");
}

export function hideOnboarding() {
  const gate = gateElement();
  if (gate) gate.hidden = true;
}

export function resetOnboarding() {
  hideOnboarding();
  onboardingStatus = null;
  selectedProviderId = null;
  successPlatform = null;
  busyProviderId = null;
  disconnectBusy = false;
  reopenMode = false;
  setFeedback("");
  updateOnboardingCompletionSummaries();
}

function showGate() {
  const gate = gateElement();
  if (!gate) return;
  gate.hidden = false;
  element("onboarding-title")?.focus?.();
}

function platformsFromStatus() {
  return Array.isArray(onboardingStatus?.platforms) ? onboardingStatus.platforms : [];
}

function selectedPlatform() {
  return platformsFromStatus().find((item) => item.provider_id === selectedProviderId) || null;
}

function renderPlatforms() {
  const container = element("onboarding-platforms");
  if (!container) return;
  container.replaceChildren();

  const platforms = platformsFromStatus();
  if (platforms.length === 0) {
    container.append(
      make(
        "p",
        "muted onboarding-platforms-empty",
        "Platform choices could not be loaded right now. Close this setup and connect later from Manage Connections."
      )
    );
    return;
  }

  for (const platform of platforms) {
    const meta = platformMeta(platform.provider_id);
    const card = make("button", "onboarding-platform-card");
    card.type = "button";
    card.dataset.providerId = platform.provider_id;
    card.setAttribute("aria-pressed", String(platform.provider_id === selectedProviderId));
    if (platform.provider_id === selectedProviderId) card.classList.add("is-selected");
    card.addEventListener("click", () => { void choosePlatform(platform.provider_id); });

    const head = make("div", "onboarding-platform-head");
    if (meta?.logo) {
      const logo = make("img", "platform-logo");
      logo.src = meta.logo;
      logo.alt = "";
      logo.loading = "lazy";
      logo.width = 40;
      logo.height = 40;
      head.append(logo);
    }
    head.append(make("strong", "", displayName(platform)));
    card.append(head);

    const badges = make("div", "onboarding-badges");
    badges.append(stateBadge(platform), marketDataBadge(platform));
    card.append(badges);

    if (meta?.integrationSummary) {
      card.append(make("p", "onboarding-platform-summary", meta.integrationSummary));
    }
    if (platform.historical_only) {
      card.append(make("p", "fine-print", "Historical data only — no account, no live ticks."));
    } else if (platform.provider_id === "metatrader-4" || platform.provider_id === "metatrader-5") {
      card.append(make("p", "fine-print", "Requires a running local terminal or bridge on this machine."));
    }
    container.append(card);
  }
}

function renderDetail() {
  const container = element("onboarding-detail");
  if (!container) return;
  container.replaceChildren();

  const platform = selectedPlatform();
  if (!platform) {
    container.append(
      make("p", "muted", "Select a platform above to see how its read-only connection works.")
    );
    return;
  }

  container.append(make("h2", "", displayName(platform)));
  const badges = make("div", "onboarding-badges");
  badges.append(stateBadge(platform), marketDataBadge(platform));
  container.append(badges);

  if (platform.detail) {
    container.append(make("p", "muted", platform.detail));
  }

  const steps = make("ol", "plain-list onboarding-steps");
  (PROCESS_STEPS[platform.provider_id] || []).forEach((step) => {
    steps.append(make("li", "", step));
  });
  container.append(steps);

  if (platform.account_connection_supported) {
    container.append(
      make(
        "p",
        "fine-print",
        "After market data is verified, you can optionally recognize an existing account read-only in Connections (masked identity only). No MT5 password is ever collected."
      )
    );
  }

  const busy = busyProviderId === platform.provider_id;
  const connectButton = make(
    "button",
    "button button-primary onboarding-connect-button",
    busy
      ? "Verifying…"
      : platform.onboarding_state === "connected"
        ? "Reconnect / re-test connection"
        : platform.provider_id.startsWith("metatrader")
          ? "Verify local terminal"
          : "Connect & verify"
  );
  connectButton.type = "button";
  connectButton.id = "onboarding-connect-button";
  connectButton.disabled = Boolean(busyProviderId) || platform.onboarding_state === "not_supported_yet";
  connectButton.addEventListener("click", () => { void connectSelectedPlatform(); });
  container.append(connectButton);
}

function formatVerifiedAt(value) {
  if (!value) return "just now";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "just now";
  return `${date.toISOString().slice(0, 19).replace("T", " ")} UTC`;
}

function renderSuccess() {
  const container = element("onboarding-success");
  if (!container) return;

  if (!successPlatform) {
    container.hidden = true;
    container.replaceChildren();
    return;
  }

  container.hidden = false;
  container.replaceChildren();
  container.append(make("h3", "", `Connected to ${displayName(successPlatform)}`));
  container.append(
    make(
      "p",
      "muted",
      `Verified with a real read-only request at ${formatVerifiedAt(successPlatform.last_success_at)}. Verified capabilities:`
    )
  );
  const list = make("ul", "plain-list onboarding-capabilities");
  verifiedCapabilityLabels(successPlatform).forEach((label) => {
    list.append(make("li", "", label));
  });
  container.append(list);
  container.append(
    make(
      "p",
      "fine-print",
      "You can disconnect right here, or switch platform or disconnect recognition anytime from Manage Connections. Your platform choice stays saved so you can reconnect anytime. Trading stays paper-only."
    )
  );
  const disconnectButton = make(
    "button",
    "button button-ghost onboarding-disconnect-button",
    disconnectBusy ? "Disconnecting…" : "Disconnect"
  );
  disconnectButton.type = "button";
  disconnectButton.id = "onboarding-disconnect-button";
  disconnectButton.disabled = disconnectBusy || Boolean(busyProviderId);
  disconnectButton.addEventListener("click", () => { void disconnectOnboardingNow(); });
  container.append(disconnectButton);
}

function renderActions() {
  const container = element("onboarding-actions");
  if (!container) return;
  container.replaceChildren();

  if (successPlatform) {
    const continueButton = make("button", "button button-primary", "Continue to Trading Workspace");
    continueButton.type = "button";
    continueButton.id = "onboarding-continue";
    continueButton.addEventListener("click", () => {
      hideOnboarding();
      finishedHandler?.("connected");
    });
    container.append(continueButton);
    return;
  }

  const status = onboardingStatus?.status || "pending";
  if (status === "pending" || status === "skipped") {
    const skipButton = make("button", "button button-ghost", "Skip for now");
    skipButton.type = "button";
    skipButton.id = "onboarding-skip";
    skipButton.disabled = Boolean(busyProviderId);
    skipButton.addEventListener("click", () => { void skipNow(); });
    container.append(skipButton);
  }

  if (reopenMode) {
    const closeButton = make("button", "button button-ghost", "Done");
    closeButton.type = "button";
    closeButton.id = "onboarding-close";
    closeButton.addEventListener("click", () => {
      hideOnboarding();
      finishedHandler?.("closed");
    });
    container.append(closeButton);
  } else if (status === "completed") {
    const continueButton = make("button", "button button-primary", "Continue to Trading Workspace");
    continueButton.type = "button";
    continueButton.id = "onboarding-continue";
    continueButton.addEventListener("click", () => {
      hideOnboarding();
      finishedHandler?.("completed");
    });
    container.append(continueButton);
  }
}

function renderAll() {
  renderPlatforms();
  renderDetail();
  renderSuccess();
  renderActions();
  updateOnboardingCompletionSummaries();
}

export async function choosePlatform(providerId) {
  selectedProviderId = providerId;
  successPlatform = null;
  setFeedback("");
  renderAll();
  if (busyProviderId) return;
  try {
    // Best-effort persistence of the selection; connecting re-persists it,
    // and a 401 is handled by the global sign-in gate.
    const payload = await selectOnboardingPlatform(providerId);
    if (!busyProviderId && selectedProviderId === providerId) {
      onboardingStatus = payload;
      renderAll();
    }
  } catch {
    // Keep the in-browser selection; the backend choice is saved on connect.
  }
}

export async function connectSelectedPlatform() {
  const providerId = selectedProviderId;
  if (!providerId || busyProviderId) return;
  busyProviderId = providerId;
  successPlatform = null;
  const platform = selectedPlatform();
  setFeedback(`Verifying ${displayName(platform || { provider_id: providerId })} with one real read-only request…`);
  renderAll();

  try {
    const result = await connectOnboardingPlatform(providerId);
    onboardingStatus = result?.onboarding || onboardingStatus;
    selectedProviderId = result?.platform?.provider_id || providerId;
    if (result?.connected) {
      successPlatform = result.platform;
      setFeedback("");
    } else {
      // Re-verifying a different platform must not hide an earlier verified
      // connection: if setup is still complete via another platform, show
      // its success panel again so the user can simply continue.
      const stillConnectedId = onboardingStatus?.connected_provider_id;
      if (
        onboardingStatus?.status === "completed" &&
        stillConnectedId &&
        stillConnectedId !== providerId
      ) {
        successPlatform =
          (result?.onboarding?.platforms || []).find(
            (item) => item.provider_id === stillConnectedId
          ) || null;
      }
      setFeedback(result?.detail || "That platform could not be verified yet. Check it is ready, then try again — or skip for now.");
    }
  } catch (error) {
    if (error?.status !== 401) {
      setFeedback(
        error?.message
          ? `Could not verify that platform: ${error.message}`
          : "That platform could not be verified yet. Try again, or skip for now."
      );
    }
  } finally {
    busyProviderId = null;
    renderAll();
  }
}

export async function skipNow() {
  if (busyProviderId || disconnectBusy) return;
  setFeedback("Saving your choice…");
  try {
    onboardingStatus = await skipOnboarding();
    updateOnboardingCompletionSummaries();
    hideOnboarding();
    finishedHandler?.("skipped");
  } catch (error) {
    if (error?.status !== 401) {
      setFeedback(error?.message || "Could not save the skip choice. Please try again.");
    }
  }
}

export async function disconnectOnboardingNow() {
  if (busyProviderId || disconnectBusy) return;
  disconnectBusy = true;
  setFeedback("Disconnecting your verified platform…");
  renderAll();
  try {
    const payload = await disconnectOnboarding();
    onboardingStatus = payload;
    successPlatform = null;
    selectedProviderId =
      payload.selected_provider_id || payload.connected_provider_id || selectedProviderId || "deriv";
    updateOnboardingCompletionSummaries();
    setFeedback(
      "Disconnected. Your platform choice is saved as not connected — reconnect & verify anytime, or pick a different platform."
    );
  } catch (error) {
    if (error?.status !== 401) {
      setFeedback(error?.message || "Could not disconnect right now. Please try again.");
    }
  } finally {
    disconnectBusy = false;
    renderAll();
  }
}

export async function showOnboarding({ reopen = false } = {}) {
  reopenMode = Boolean(reopen);
  successPlatform = null;
  showGate();
  setFeedback("Loading your platform choices…");
  renderAll();

  try {
    const status = await getOnboardingStatus();
    onboardingStatus = status;
    selectedProviderId =
      status.selected_provider_id || status.connected_provider_id || selectedProviderId || "deriv";
    if (status.status === "completed" && status.connected_provider_id) {
      successPlatform =
        platformsFromStatus().find((item) => item.provider_id === status.connected_provider_id) || null;
    }
    setFeedback("");
  } catch (error) {
    if (error?.status !== 401) {
      setFeedback(error?.message || "Platform choices could not be loaded right now.");
    }
  }
  renderAll();
  return onboardingStatus;
}

// Called after registration, sign-in and session restore. Fails open: if
// onboarding cannot load (older backend, offline), the signed-in workspace
// still opens instead of trapping the user behind an empty gate.
export async function maybeShowOnboardingAfterSignIn() {
  if (typeof window !== "undefined" && window.CHATTRADER_PREVIEW) return null;
  if (!gateElement()) return null;
  reopenMode = false;
  try {
    const status = await getOnboardingStatus();
    onboardingStatus = status;
    updateOnboardingCompletionSummaries(status);
    selectedProviderId = status.selected_provider_id || selectedProviderId || "deriv";
    if (status.status === "pending") {
      successPlatform = null;
      showGate();
      renderAll();
    }
    return status;
  } catch {
    return null;
  }
}

export function initOnboarding(options = {}) {
  if (initialized) return;
  initialized = true;
  finishedHandler = typeof options.onFinished === "function" ? options.onFinished : null;
  element("onboarding-reopen-button")?.addEventListener("click", () => {
    void showOnboarding({ reopen: true });
  });
}
