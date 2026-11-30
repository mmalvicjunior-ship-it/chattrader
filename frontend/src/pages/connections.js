// External trading platform discovery hub with two implemented read-only providers.
// This module never connects to a broker, stores credentials, places an order, or
// claims a provider is connected until a real public market-data request succeeds.

import {
  getDerivIntegrationStatus,
  getProviderDirectory,
  getProviderStatus,
  testDerivIntegration,
  testProvider,
} from "../services/api.js";

export const PLATFORMS = [
  {
    id: "metatrader-5",
    name: "MetaTrader 5",
    category: "Forex & CFD",
    logo: "./assets/platforms/metatrader5.ico",
    logoSource: "https://www.metatrader5.com/",
    description: "Multi-asset desktop, web and mobile terminal from MetaQuotes with an official Python bridge for terminal data.",
    markets: ["Forex", "Stocks", "Indices", "Commodities", "Crypto"],
    website: "https://www.metatrader5.com/en",
    docs: "https://www.metatrader5.com/en/metaeditor/help/development/python",
    demoUrl: "https://www.metatrader5.com/en/terminal/help/startworking/acc_open",
    demo: true,
    demoNote: "Demo accounts are opened through MetaQuotes brokers and are documented in the official terminal help.",
    api: "Official MetaTrader5 Python package for reading terminal data and calling terminal functions.",
    apiLabel: "Official Python integration",
    readOnly: "Technically possible through the official terminal API using read-only investor access supplied by a broker.",
    compatibility: "Medium — requires a locally installed terminal and broker-specific connection details.",
    status: "Demo available",
    readiness: 3,
    overview: "MetaTrader 5 is a widely used multi-asset trading terminal. MetaQuotes publishes an official Python integration that can request quote and historical data from a running terminal, which makes it a realistic future research target for read-only market analysis.",
    methods: ["Official Python terminal bridge", "MQL5 Expert Advisors / scripts", "Broker-provided demo accounts"],
    limitations: [
      "Requires a desktop terminal process and a broker server connection.",
      "Available instruments and history depth depend on the broker.",
      "Demo access is broker-specific, not a single global Chattrader demo.",
      "No credentials are requested or stored in this discovery build.",
    ],
    retrieve: ["Symbol metadata", "Historical OHLC candles", "Current quote snapshots", "Read-only account summaries if separately authorised"],
    development: ["Terminal lifecycle and local bridge design", "Broker/server configuration research", "Read-only data normalisation", "Consent and credential-handling review before any implementation"],
  },
  {
    id: "metatrader-4",
    name: "MetaTrader 4",
    category: "Forex & CFD",
    logo: "./assets/platforms/metatrader4.ico",
    logoSource: "https://www.metatrader4.com/",
    description: "Legacy MetaQuotes forex terminal with MQL4 automation, but no official public REST or WebSocket API for external applications.",
    markets: ["Forex", "Indices", "Commodities", "Crypto"],
    website: "https://www.metatrader4.com/en",
    docs: "https://docs.mql4.com/",
    demoUrl: "https://www.metatrader4.com/en/trading-platform/open-demo",
    demo: true,
    demoNote: "Official demo accounts are documented and available through participating brokers.",
    api: "MQL4 Expert Advisors and scripts are documented; there is no official general-purpose external web API.",
    apiLabel: "MQL4 automation only",
    readOnly: "Not established through an official external API. Any bridge would need independent verification.",
    compatibility: "Low — automation is terminal-bound and broker-dependent.",
    status: "Research required",
    readiness: 1,
    overview: "MetaTrader 4 remains common in forex, but its automation model is based on MQL4 programs inside the terminal. Unlike MetaTrader 5, it does not expose a documented official Python data bridge suitable for this application, so compatibility has not been established.",
    methods: ["MQL4 Expert Advisors / scripts", "Broker-provided demo accounts"],
    limitations: [
      "No official public REST or WebSocket data API.",
      "Any local bridge would be custom work tied to a terminal instance.",
      "Crypto availability is broker-specific and often CFD-based.",
      "No read-only integration path has been verified.",
    ],
    retrieve: ["Potential future symbol and OHLC access through a verified local adapter"],
    development: ["Confirm a supported read-only transport", "Define a safe local adapter boundary", "Broker compatibility testing", "Security review before any credential handling"],
  },
  {
    id: "ctrader",
    name: "cTrader",
    category: "Forex & CFD",
    logo: "./assets/platforms/ctrader.ico",
    logoSource: "https://ctrader.com/",
    description: "Modern forex and CFD platform with an official Open API, documented view-only scope and separated demo environments.",
    markets: ["Forex", "Indices", "Commodities", "Crypto"],
    website: "https://ctrader.com/",
    docs: "https://help.ctrader.com/open-api/",
    demoUrl: "https://ctrader.com/faq/open-api",
    demo: true,
    demoNote: "Official Open API documentation states demo and live environments are separated and recommends demo accounts for development.",
    api: "Official cTrader Open API using OAuth 2.0 and protobuf messages, with documented symbol, trendbar and account data requests.",
    apiLabel: "Official Open API",
    readOnly: "Yes — the documented NO_TRADING scope provides view-only access; broker permissions still apply.",
    compatibility: "High — the documented API can support future read-only market analysis.",
    status: "Planned",
    readiness: 4,
    overview: "cTrader has one of the clearest documented integration paths in this directory. Its Open API includes historical trendbars, symbol data and a view-only access mode. It is a strong candidate for a future demo-first, read-only connection, but Chattrader does not implement it today.",
    methods: ["Official Open API", "OAuth 2.0 application authorisation", "Separate demo and live endpoints", "View-only account scope"],
    limitations: [
      "App registration and broker permissions are required.",
      "Demo and live endpoints cannot be mixed in one connection.",
      "Instrument coverage and history depend on the connected broker.",
      "No connection is implemented or tested in this build.",
    ],
    retrieve: ["Symbol lists", "Historical OHLC trendbars", "Quote snapshots", "Read-only balance and equity if authorised"],
    development: ["Open API client and protobuf handling", "OAuth application registration flow", "Demo-only sandbox validation", "Read-only service boundary and state management"],
  },
  {
    id: "deriv",
    name: "Deriv",
    category: "Forex & CFD",
    logo: "./assets/platforms/deriv.ico",
    logoSource: "https://deriv.com/",
    description: "Online trading provider whose free public WebSocket market-data endpoint supplies read-only historical candles and public tick updates to Chattrader.",
    markets: ["Synthetic indices", "Forex", "Indices", "Commodities", "Crypto"],
    website: "https://deriv.com/",
    docs: "https://developers.deriv.com/docs/data/ticks-history/",
    demoUrl: "https://developers.deriv.com/docs/intro/api-overview",
    demo: true,
    demoNote: "Official documentation states users receive a default demo account and documents demo-balance reset workflows. Chattrader does not use any account.",
    api: "Official public WebSocket ticks_history and ticks calls return validated historical OHLC candles and live quotes with no authentication, token, app registration, or brokerage account.",
    apiLabel: "Implemented public WebSocket (read-only)",
    readOnly: "Yes — Chattrader uses only public market-data calls. No account, order, balance, deposit, withdrawal, or leverage endpoint is used.",
    compatibility: "High — implemented, rate-limit paced and verified against the free public market-data endpoint.",
    status: "Supported",
    readiness: 5,
    integration: "deriv",
    integrationNote: "Read-only market data implemented · no account or trading access",
    timeframes: ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1wk", "1mo"],
    overview: "Deriv publishes a free public WebSocket endpoint for market data. Chattrader uses it for a curated set of Deriv-facing symbols, with strict candle validation, source attribution, short-lived caching and Yahoo Finance or labelled demo fallback. Validated ticks update only the chart's current candle; indicators stay on completed historical candles. The connection badge reflects real requests only; no private credential is ever requested.",
    methods: ["Public WebSocket ticks_history", "Public WebSocket tick subscription", "Historical OHLC and live tick validation", "Cached and paced requests", "Yahoo Finance / labelled demo fallback"],
    limitations: [
      "Only approved Deriv-facing symbols are enabled; existing stocks and forex pairs keep their established behaviour.",
      "Deriv candles do not include volume, so volume indicators are unavailable for these feeds.",
      "Weekly and monthly candles are aggregated locally from complete daily Deriv candles and do not receive tick updates.",
      "Unauthenticated WebSocket calls are documented at 220 requests per minute; Chattrader caches, paces and reuses one stream per browser socket.",
      "No brokerage account, token, password, order, deposit or withdrawal is used.",
    ],
    retrieve: ["Validated historical OHLC candles", "Native 1m to 1d candles", "Validated public live ticks for the current candle", "Locally aggregated weekly/monthly candles", "Last verified request status for this server process"],
    development: ["Public endpoint request/response handling", "Strict OHLC and timestamp validation", "Rate-limit pacing and short-lived cache", "Provider attribution and honest fallback labelling", "Bounded live socket lifecycle and stale detection"],
  },
  {
    id: "kraken",
    name: "Kraken",
    category: "Crypto exchange",
    logo: "./assets/platforms/kraken.svg",
    logoSource: "https://kraken.com/",
    description: "Cryptocurrency exchange whose documented public REST OHLC and v2 trade endpoints supply read-only historical candles and live trade updates to Chattrader.",
    markets: ["Crypto"],
    website: "https://www.kraken.com/",
    docs: "https://docs.kraken.com/api/docs/rest-api/get-ohlc-data",
    demoUrl: "https://docs.kraken.com/",
    demo: false,
    demoNote: "Kraken does not offer a separate public demo API for this read-only integration; Chattrader requests no account and supplies no credentials.",
    api: "The unauthenticated Spot REST /public/OHLC endpoint returns validated candles, and the public v2 WebSocket trade channel streams matched trades. No API key, account, order, deposit or withdrawal endpoint is used.",
    apiLabel: "Implemented public REST + WebSocket (read-only)",
    readOnly: "Yes — Chattrader uses only public market-data endpoints. No account, order, balance, deposit, withdrawal or leverage endpoint is used.",
    compatibility: "High — implemented for curated USD crypto pairs with native 1m to 1d candles, bounded history, provider attribution and live current-candle updates.",
    status: "Supported",
    readiness: 5,
    integration: "kraken",
    integrationNote: "Read-only market data implemented · no account or trading access",
    timeframes: ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1wk"],
    overview: "Kraken publishes a free public OHLC endpoint and a public v2 trade stream. Chattrader uses them for a curated set of USD crypto symbols with strict candle validation, short-lived caching and explicit provider attribution. Public trades update only the chart's current candle; indicators stay on completed historical candles. Kraken does not expose a calendar-month candle through this endpoint, so 1mo is rejected instead of being mislabelled. The status badge reflects real requests only; no private credential is ever requested.",
    methods: ["Public REST OHLC candles", "Public v2 trade subscription", "OHLC and trade validation", "Short-lived cache and explicit provider routing", "Honest unavailable state instead of silent substitution"],
    limitations: [
      "Only curated USD crypto symbols are enabled for Kraken; the default Deriv path and existing stock/forex behaviour are unchanged.",
      "REST returns at most 720 recent candles, so long ranges contain less history than requested.",
      "Kraken's 1wk candle is a rolling 10080-minute interval, not a calendar-aligned week; 1mo is not supported.",
      "The newest REST candle is the current, not-yet-committed interval and is never used for bot decisions.",
      "Live trades update the current chart candle only; indicators keep using completed historical candles.",
      "No Kraken account, token, password, order, deposit or withdrawal is used.",
    ],
    retrieve: ["Validated historical OHLCV candles", "Up to 720 recent candles per supported interval", "Validated public trades for the current candle", "Last verified historical request status for this server process", "Bounded live-stream status with stale detection"],
    development: ["Public REST and WebSocket request handling", "Strict OHLC, trade timestamp and duplicate validation", "Native interval and symbol mapping", "Provider-aware cache and honest status labelling", "Bounded live socket lifecycle and cleanup"],
  },
  {
    id: "oanda",
    name: "OANDA",
    category: "Forex & CFD",
    logo: "./assets/platforms/oanda.ico",
    logoSource: "https://www.oanda.com/",
    description: "Forex and CFD broker with a mature official v20 REST API and a practice environment for testing.",
    markets: ["Forex", "Indices", "Commodities", "Crypto"],
    website: "https://www.oanda.com/",
    docs: "https://developer.oanda.com/rest-live-v20/introduction/",
    demoUrl: "https://www.oanda.com/us-en/skills-and-insights/education/platforms-and-tools/oanda-platforms/how-to-create-oanda-demo-account/",
    demo: true,
    demoNote: "Official developer guidance recommends testing with an fxTrade Practice account and a personal access token.",
    api: "Official v20 REST API with real-time prices, deep historical data and account endpoints.",
    apiLabel: "Official v20 REST API",
    readOnly: "Technically possible for pricing and account reads with a scoped practice token; no order access would be used.",
    compatibility: "High — documented practice endpoints make a demo-first adapter practical.",
    status: "Planned",
    readiness: 4,
    overview: "OANDA's v20 REST API is well documented and includes a practice tier that mirrors production endpoints. That makes it a realistic candidate for a future read-only market-data integration focused on forex, indices, commodities and CFD crypto coverage.",
    methods: ["Official v20 REST API", "Personal access tokens", "fxTrade Practice sandbox", "Instrument and candle endpoints"],
    limitations: [
      "Available instruments depend on account region and entity.",
      "Crypto exposure is typically CFD-based rather than spot exchange access.",
      "Tokens must never be requested or stored by this discovery page.",
      "No connection is implemented or tested in this build.",
    ],
    retrieve: ["Instrument lists", "Historical candles", "Current prices", "Practice account summaries if separately authorised"],
    development: ["REST client with practice/live separation", "Instrument normalisation", "Rate-limit handling", "Credential consent review before any implementation"],
  },
  {
    id: "interactive-brokers",
    name: "Interactive Brokers",
    category: "Stocks & Multi-asset",
    logo: "./assets/platforms/interactive-brokers.ico",
    logoSource: "https://www.interactivebrokers.com/",
    description: "Global multi-asset broker with official TWS and Web APIs plus a paper trading account for development.",
    markets: ["Stocks", "Forex", "Indices", "Commodities", "Crypto"],
    website: "https://www.interactivebrokers.com/",
    docs: "https://www.interactivebrokers.com/docs/tws-api/doc/introduction",
    demoUrl: "https://interactivebrokers.com/docs/web-api/authentication/paper.md",
    demo: true,
    demoNote: "Official Web API documentation includes a paper trading authentication path and paper account setup.",
    api: "Official TWS API and Web API with Python, Java, C++, C# and REST/WebSocket options.",
    apiLabel: "Official TWS & Web APIs",
    readOnly: "Technically possible, but market-data entitlements and local gateway setup require further review.",
    compatibility: "Medium — powerful APIs, but a heavier security and entitlement scope than market-data-only providers.",
    status: "Research required",
    readiness: 2,
    overview: "Interactive Brokers offers broad multi-asset coverage and official APIs with paper accounts. However, its API surface includes account, order and market-data entitlements, so any future Chattrader work should be limited to a tightly scoped, read-only research path after a formal security review.",
    methods: ["Official TWS API", "Official Web API", "Paper trading account", "Market-data subscriptions"],
    limitations: [
      "Market data may require entitlements or subscriptions, including on paper accounts.",
      "Regulatory snapshot requests can incur fees; those endpoints would be excluded.",
      "Local gateway or authenticated session handling is required.",
      "No credentials are requested or stored in this discovery build.",
    ],
    retrieve: ["Contract metadata", "Historical and streaming market data where entitled", "Paper account summaries if separately authorised"],
    development: ["Entitlement-safe endpoint selection", "Read-only permission model", "Paper-only validation", "Security and compliance review before any credential flow"],
  },
  {
    id: "tradingview",
    name: "TradingView",
    category: "Stocks & Multi-asset",
    logo: "./assets/platforms/tradingview.ico",
    logoSource: "https://www.tradingview.com/",
    description: "Charting and social market-analysis platform. Free chart widgets exist, but there is no public general data API.",
    markets: ["Stocks", "Forex", "Indices", "Commodities", "Crypto"],
    website: "https://www.tradingview.com/",
    docs: "https://www.tradingview.com/support/solutions/43000474413-i-need-access-to-your-api-in-order-to-get-data-or-indicator-values/",
    demoUrl: "",
    demo: false,
    demoNote: "Public charts exist, but TradingView does not offer a broker-style demo account API for external applications.",
    api: "No public general data or indicator API. The documented REST API is for broker integrations, and charting libraries are separate products.",
    apiLabel: "No general public data API",
    readOnly: "Not available for general programmatic market-data retrieval under a free public integration.",
    compatibility: "Low — useful as a visual reference, not as a supported data source for Chattrader.",
    status: "Not supported",
    readiness: 0,
    overview: "TradingView's official support documentation states that it does not provide an API for retrieving data or indicator values; its REST API is intended for brokers. Chart embeds and charting libraries are visual tools, not a verified programmatic market-data feed for this application.",
    methods: ["Public chart embeds", "Charting library documentation", "Broker-facing REST API — not applicable to Chattrader"],
    limitations: [
      "No official public OHLC or indicator data API is available for general use.",
      "Broker-facing APIs require a broker relationship and approval.",
      "Chart embeds do not expose structured data to this application.",
      "No demo or connection workflow applies here.",
    ],
    retrieve: ["Nothing programmatically under a currently available free public data API"],
    development: ["Re-evaluate only if TradingView publishes a general data API", "Separate visual charting from data acquisition", "No connection work planned"],
  },
];

export const STATUS_OPTIONS = [
  "All statuses",
  "Supported",
  "Demo available",
  "Planned",
  "Research required",
  "Not supported",
];

const STATUS_CLASSES = {
  Supported: "platform-badge-supported",
  "Demo available": "platform-badge-demo",
  Planned: "platform-badge-planned",
  "Research required": "platform-badge-research",
  "Not supported": "platform-badge-unsupported",
};

const READINESS_LABELS = {
  0: "Not supported",
  1: "Early research",
  2: "Research",
  3: "Feasible",
  4: "Strong candidate",
  5: "Implemented",
};

function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function addList(parent, items, className = "plain-list") {
  const list = make("ul", className);
  (items || []).forEach((item) => list.append(make("li", "", item)));
  parent.append(list);
  return list;
}

function addLink(parent, label, url, className = "text-link") {
  if (!url) return null;
  const link = make("a", className, label);
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  parent.append(link);
  return link;
}

function stopLinkClick(event) {
  event.stopPropagation();
}

function statusBadge(status) {
  return make("span", `platform-badge ${STATUS_CLASSES[status] || "platform-badge-research"}`, status);
}

function marketTags(markets, parent) {
  const wrap = make("div", "market-tags");
  markets.forEach((market) => wrap.append(make("span", "market-tag", market)));
  parent.append(wrap);
  return wrap;
}

function supportedPlatforms() {
  return PLATFORMS.filter((platform) => platform.status === "Supported");
}

const CONNECTION_LABELS = {
  connected: "Connected (verified)",
  not_tested: "Not tested",
  requires_credentials: "Requires credentials",
  planned: "Planned",
  unavailable: "Unavailable",
};

const CONNECTION_CLASSES = {
  connected: "connection-status-connected",
  not_tested: "connection-status-not-tested",
  requires_credentials: "connection-status-requires-credentials",
  planned: "connection-status-planned",
  unavailable: "connection-status-unavailable",
};

function connectionLabel(status) {
  return CONNECTION_LABELS[status] || "Not tested";
}

function connectionClass(status) {
  return CONNECTION_CLASSES[status] || "connection-status-not-tested";
}

function formatConnectionTime(value) {
  if (!value) return "Not yet verified";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "Not yet verified";
  return `${date.toISOString().slice(0, 19).replace("T", " ")} UTC`;
}

function addConnectionFact(parent, label, value, id) {
  const row = make("div", "connection-fact");
  row.append(make("dt", "", label));
  const detail = make("dd", "", value);
  if (id) detail.id = id;
  row.append(detail);
  parent.append(row);
}

function setText(id, value) {
  const node = document.getElementById(id);
  if (node) node.textContent = value === null || value === undefined ? "" : String(value);
  return node;
}

function formatFreshness(seconds) {
  if (seconds === null || seconds === undefined) return "Not available";
  const value = Number(seconds);
  if (!Number.isFinite(value) || value < 0) return "Not available";
  if (value < 60) return `${Math.round(value)}s ago`;
  if (value < 3600) return `${Math.floor(value / 60)}m ${Math.round(value % 60)}s ago`;
  return `${Math.floor(value / 3600)}h ${Math.floor((value % 3600) / 60)}m ago`;
}

function freshnessFor(status) {
  if (status?.data_freshness_seconds !== null && status?.data_freshness_seconds !== undefined) {
    return status.data_freshness_seconds;
  }
  if (!status?.last_success_at) return null;
  const timestamp = new Date(status.last_success_at).getTime();
  if (Number.isNaN(timestamp)) return null;
  return Math.max(0, (Date.now() - timestamp) / 1000);
}

function liveStreamLabel(stream) {
  if (stream?.active) return `Active · ${stream.last_symbol || "symbol unavailable"}`;
  const state = stream?.status;
  if (state === "connecting") return "Inactive (connecting)";
  if (state === "reconnecting") return "Inactive (reconnecting)";
  if (state === "stale") return "Inactive (stale)";
  if (state === "error") return "Inactive (last attempt failed)";
  return "Inactive";
}

function capabilityText(status) {
  const capabilities = status?.capabilities || {};
  const labels = [];
  if (capabilities.historical_candles) labels.push("Historical candles");
  if (capabilities.live_ticks) {
    labels.push(
      status?.streaming?.enabled_in_charts === false
        ? "Live ticks documented (not enabled in charts)"
        : "Live ticks enabled in charts"
    );
  }
  if (capabilities.account_info) labels.push("Read-only account info documented");
  if (capabilities.demo_account_documented) labels.push("Demo environment documented");
  labels.push("Order placement disabled");
  return labels.join(" · ");
}

function fallbackConnectionStatus(platform) {
  if (platform.status === "Not supported") return "unavailable";
  if (platform.status === "Supported") return "not_tested";
  if (platform.status === "Planned") return "requires_credentials";
  return "requires_credentials";
}

const CONNECTION_TYPES = {
  kraken: "public_https",
  "metatrader-5": "local_terminal_bridge",
  "metatrader-4": "local_terminal_bridge",
  ctrader: "authenticated_websocket",
  oanda: "authenticated_rest",
  "interactive-brokers": "authenticated_gateway",
  tradingview: "no_public_data_api",
};

function derivProviderStatus() {
  return {
    provider_id: "deriv",
    provider: "Deriv public market data",
    status: derivStatus.status,
    detail: derivStatus.detail,
    implemented: true,
    capabilities: {
      historical_candles: true,
      live_ticks: true,
      account_info: false,
      demo_account_documented: true,
      order_placement: false,
    },
    last_success_at: derivStatus.last_success_at,
    last_error: derivStatus.last_error,
    last_symbol: derivStatus.last_symbol,
    last_candle_count: derivStatus.last_candle_count,
    success_count: derivStatus.success_count,
    data_freshness_seconds: freshnessFor(derivStatus),
    markets: derivStatus.markets || [],
    timeframes: derivStatus.timeframes || [],
    connection_type: "public_websocket",
    rate_limit_note: derivStatus.rate_limit_note || "",
    streaming: {
      ...(derivStatus.live_stream || derivStatus.streaming || {}),
      supported: true,
      enabled_in_charts:
        (derivStatus.live_stream?.enabled_in_charts
          ?? derivStatus.streaming?.enabled_in_charts) !== false,
    },
    documentation: "https://developers.deriv.com/docs/intro/api-overview/",
    credentials: "None. Public market data only; no token or account is used.",
    cost: "Free public endpoint today; limits can change without notice.",
  };
}

function statusForPlatform(platform) {
  if (platform.id === "deriv") return derivProviderStatus();
  const descriptor = providerDirectory.get(platform.id);
  const fallback = {
    provider_id: platform.id,
    provider: platform.name,
    status: fallbackConnectionStatus(platform),
    detail: platform.integration
      ? "Status has not been checked in this browser session."
      : platform.status,
    implemented: Boolean(platform.integration),
    capabilities: descriptor?.capabilities || {},
    last_success_at: null,
    last_error: null,
    markets: platform.markets,
    timeframes: platform.timeframes || [],
    connection_type: descriptor?.connection_type || CONNECTION_TYPES[platform.id] || "not_available",
    documentation: platform.docs,
    credentials: descriptor?.credentials || "None are requested or stored by Chattrader.",
    cost: descriptor?.cost || "No paid plan is used by Chattrader.",
  };
  return providerStatuses.get(platform.id) || fallback;
}

function statusPrefix(platform) {
  return platform.id === "deriv" ? "deriv" : `provider-${platform.id}`;
}

// Stable Deriv IDs are retained for the existing browser QA checks and links.
const DERIV_STATUS_IDS = {
  "connection-badge": "deriv-connection-badge",
  "connection-detail": "deriv-connection-detail",
  provider: "deriv-provider",
  readiness: "deriv-readiness",
  capabilities: "deriv-capabilities",
  credentials: "deriv-credentials",
  cost: "deriv-cost",
  markets: "deriv-markets",
  timeframes: "deriv-timeframes",
  "connection-type": "deriv-connection-type",
  "data-mode": "deriv-data-mode",
  freshness: "deriv-freshness",
  "last-success": "deriv-last-success",
  "last-error": "deriv-last-error",
  "test-feedback": "deriv-test-feedback",
  "test-button": "deriv-test-button",
  "last-data": "deriv-last-data",
  "success-count": "deriv-success-count",
  "live-stream": "deriv-live-stream",
  "live-last-tick": "deriv-live-last-tick",
  "live-last-error": "deriv-live-last-error",
};

function statusId(prefix, suffix) {
  if (prefix === "deriv") return DERIV_STATUS_IDS[suffix] || `deriv-${suffix}`;
  return `${prefix}-${suffix}`;
}

function renderConnectionStatus(platform) {
  const status = statusForPlatform(platform);
  const prefix = statusPrefix(platform);
  const isDeriv = platform.id === "deriv";
  const wrap = make("section", "detail-section connection-status-section");
  wrap.append(make("h3", "", isDeriv ? "Live integration status" : "Integration status"));

  const badge = make(
    "span",
    `connection-status-badge ${connectionClass(status.status)}`,
    connectionLabel(status.status)
  );
  badge.id = statusId(prefix, "connection-badge");
  wrap.append(badge);

  const detail = make("p", "connection-detail", status.detail || "Status is unavailable.");
  detail.id = statusId(prefix, "connection-detail");
  wrap.append(detail);

  const facts = make("dl", "connection-facts");
  addConnectionFact(facts, "Provider", status.provider || platform.name, statusId(prefix, "provider"));
  addConnectionFact(facts, "Readiness", platform.status, statusId(prefix, "readiness"));
  addConnectionFact(facts, "Capabilities", capabilityText(status), statusId(prefix, "capabilities"));
  addConnectionFact(
    facts,
    "Credentials",
    status.credentials || "None are requested or stored by Chattrader.",
    statusId(prefix, "credentials")
  );
  addConnectionFact(
    facts,
    "Cost / limits",
    status.cost || "No paid plan is used by Chattrader.",
    statusId(prefix, "cost")
  );
  addConnectionFact(
    facts,
    "Supported markets",
    (status.markets || []).join(", ") || "Not available",
    statusId(prefix, "markets")
  );
  addConnectionFact(
    facts,
    "Supported timeframes",
    (status.timeframes || []).join(", ") || "Not available",
    statusId(prefix, "timeframes")
  );
  addConnectionFact(
    facts,
    "Connection type",
    status.connection_type || "Not available",
    statusId(prefix, "connection-type")
  );
  addConnectionFact(
    facts,
    "Data mode",
    status.streaming?.enabled_in_charts === false
      ? "Historical snapshots"
      : "Historical snapshots + live tick updates",
    statusId(prefix, "data-mode")
  );
  addConnectionFact(
    facts,
    "Data freshness",
    formatFreshness(freshnessFor(status)),
    statusId(prefix, "freshness")
  );
  addConnectionFact(
    facts,
    "Latest successful update",
    formatConnectionTime(status.last_success_at),
    statusId(prefix, "last-success")
  );
  if (isDeriv || status.implemented) {
    addConnectionFact(
      facts,
      "Last verified data",
      status.last_symbol
        ? `${status.last_symbol} · ${status.last_candle_count || 0} candles`
        : "No verified request yet",
      statusId(prefix, "last-data")
    );
    addConnectionFact(
      facts,
      "Verified requests",
      String(status.success_count || 0),
      statusId(prefix, "success-count")
    );
    addConnectionFact(
      facts,
      "Live tick stream",
      liveStreamLabel(status.streaming),
      statusId(prefix, "live-stream")
    );
    addConnectionFact(
      facts,
      "Last live tick",
      status.streaming?.last_success_at
        ? `${formatConnectionTime(status.streaming.last_success_at)} · ${status.streaming.last_symbol || ""} · ${status.streaming.last_quote ?? ""}`
        : "No validated live tick yet",
      statusId(prefix, "live-last-tick")
    );
    addConnectionFact(
      facts,
      "Last live error",
      status.streaming?.last_error || "None",
      statusId(prefix, "live-last-error")
    );
  }
  addConnectionFact(facts, "Last error", status.last_error || "None", statusId(prefix, "last-error"));
  wrap.append(facts);

  const feedback = make("p", "connection-feedback", "");
  feedback.id = statusId(prefix, "test-feedback");
  wrap.append(feedback);

  const busy = isDeriv ? derivTestBusy : providerBusy.has(platform.id);
  const button = make(
    "button",
    "button button-primary connection-test-button",
    status.implemented ? "Test connection" : "Test unavailable"
  );
  button.type = "button";
  button.id = statusId(prefix, "test-button");
  button.disabled = !status.implemented || busy;
  button.addEventListener("click", () => runProviderTest(platform));
  wrap.append(button);

  wrap.append(
    make(
      "p",
      "fine-print",
      status.implemented
        ? "Test connection makes one real, read-only public historical-candle request. Live ticks start from the chart and stay read-only. It never logs in, requests a token or password, or places an order."
        : "No credential-free connection is implemented for this provider. The test action stays disabled; no password, token or order request is made."
    )
  );
  return wrap;
}

function updateStatusDom(platform, status) {
  const prefix = statusPrefix(platform);
  const badge = document.getElementById(statusId(prefix, "connection-badge"));
  if (!badge) return;
  badge.className = `connection-status-badge ${connectionClass(status.status)}`;
  badge.textContent = connectionLabel(status.status);
  setText(statusId(prefix, "connection-detail"), status.detail || "Status is unavailable.");
  setText(statusId(prefix, "provider"), status.provider || platform.name);
  setText(statusId(prefix, "readiness"), platform.status);
  setText(statusId(prefix, "capabilities"), capabilityText(status));
  setText(statusId(prefix, "credentials"), status.credentials || "None are requested or stored by Chattrader.");
  setText(statusId(prefix, "cost"), status.cost || "No paid plan is used by Chattrader.");
  setText(statusId(prefix, "markets"), (status.markets || []).join(", ") || "Not available");
  setText(statusId(prefix, "timeframes"), (status.timeframes || []).join(", ") || "Not available");
  setText(statusId(prefix, "connection-type"), status.connection_type || "Not available");
  setText(statusId(prefix, "freshness"), formatFreshness(freshnessFor(status)));
  setText(statusId(prefix, "last-success"), formatConnectionTime(status.last_success_at));
  setText(statusId(prefix, "last-error"), status.last_error || "None");
  if (platform.id === "deriv" || status.implemented) {
    setText(
      statusId(prefix, "last-data"),
      status.last_symbol
        ? `${status.last_symbol} · ${status.last_candle_count || 0} candles`
        : "No verified request yet"
    );
    setText(statusId(prefix, "success-count"), String(status.success_count || 0));
    setText(statusId(prefix, "live-stream"), liveStreamLabel(status.streaming));
    setText(
      statusId(prefix, "live-last-tick"),
      status.streaming?.last_success_at
        ? `${formatConnectionTime(status.streaming.last_success_at)} · ${status.streaming.last_symbol || ""} · ${status.streaming.last_quote ?? ""}`
        : "No validated live tick yet"
    );
    setText(statusId(prefix, "live-last-error"), status.streaming?.last_error || "None");
  }
}

function applyDerivStatus(status) {
  derivStatus = { ...derivStatus, ...status };
  const platform = PLATFORMS.find((item) => item.id === "deriv");
  if (platform) updateStatusDom(platform, derivProviderStatus());
}

async function refreshDerivStatus() {
  try {
    applyDerivStatus(await getDerivIntegrationStatus({ timeoutMs: 5000 }));
  } catch (error) {
    applyDerivStatus({
      status: "unavailable",
      detail: `Status could not be verified: ${error.message}`,
      last_error: error.message,
    });
  }
}

async function runDerivTest() {
  if (derivTestBusy) return;
  derivTestBusy = true;
  const button = document.getElementById("deriv-test-button");
  const feedback = document.getElementById("deriv-test-feedback");
  if (button) {
    button.disabled = true;
    button.textContent = "Testing…";
  }
  if (feedback) feedback.textContent = "Making one read-only public market-data request…";
  try {
    const status = await testDerivIntegration({ timeoutMs: 15000 });
    applyDerivStatus(status);
    if (feedback) {
      feedback.textContent = status.status === "connected"
        ? "Verified with a real public market-data request. No account or token is used."
        : `Verification failed: ${status.last_error || status.detail}`;
    }
  } catch (error) {
    applyDerivStatus({
      status: "unavailable",
      detail: `Test failed: ${error.message}`,
      last_error: error.message,
    });
    if (feedback) feedback.textContent = `Test failed: ${error.message}`;
  } finally {
    derivTestBusy = false;
    if (button) {
      button.disabled = false;
      button.textContent = "Test connection";
    }
  }
}

async function refreshProviderDirectory() {
  try {
    const directory = await getProviderDirectory({ timeoutMs: 5000 });
    (directory.providers || []).forEach((descriptor) => {
      providerDirectory.set(descriptor.id, descriptor);
    });
    (directory.statuses || []).forEach((status) => {
      if (status.provider_id !== "deriv") providerStatuses.set(status.provider_id, status);
    });
  } catch {
    // The reviewed static directory remains available if the backend is offline.
  }
}

async function refreshProviderStatus(platform) {
  if (platform.id === "deriv") {
    await refreshDerivStatus();
    return;
  }
  try {
    const status = await getProviderStatus(platform.id, { timeoutMs: 5000 });
    providerStatuses.set(platform.id, status);
    updateStatusDom(platform, status);
  } catch (error) {
    const status = {
      ...statusForPlatform(platform),
      status: "unavailable",
      detail: `Status could not be verified: ${error.message}`,
      last_error: error.message,
    };
    providerStatuses.set(platform.id, status);
    updateStatusDom(platform, status);
  }
}

async function runProviderTest(platform) {
  if (platform.id === "deriv") {
    await runDerivTest();
    return;
  }
  if (providerBusy.has(platform.id)) return;
  if (!statusForPlatform(platform).implemented) return;
  providerBusy.add(platform.id);

  const prefix = statusPrefix(platform);
  const button = document.getElementById(statusId(prefix, "test-button"));
  const feedback = document.getElementById(statusId(prefix, "test-feedback"));
  if (button) {
    button.disabled = true;
    button.textContent = "Testing…";
  }
  if (feedback) feedback.textContent = "Making one read-only provider check…";
  try {
    const status = await testProvider(platform.id, { timeoutMs: 15000 });
    providerStatuses.set(platform.id, status);
    updateStatusDom(platform, status);
    if (feedback) {
      feedback.textContent = status.status === "connected"
        ? "Verified with a real read-only provider request."
        : `Verification failed: ${status.last_error || status.detail}`;
    }
  } catch (error) {
    const status = {
      ...statusForPlatform(platform),
      status: "unavailable",
      detail: `Test failed: ${error.message}`,
      last_error: error.message,
    };
    providerStatuses.set(platform.id, status);
    updateStatusDom(platform, status);
    if (feedback) feedback.textContent = `Test failed: ${error.message}`;
  } finally {
    providerBusy.delete(platform.id);
    if (button) {
      button.disabled = false;
      button.textContent = "Test connection";
    }
  }
}

function renderCard(platform) {
  const card = make("article", "platform-card");
  card.tabIndex = 0;
  card.setAttribute("role", "button");
  card.setAttribute("aria-label", `View details for ${platform.name}`);
  card.dataset.platformId = platform.id;

  const top = make("div", "platform-card-top");
  const identity = make("div", "platform-identity");
  const logo = make("img", "platform-logo");
  logo.src = platform.logo;
  logo.alt = "";
  logo.loading = "lazy";
  logo.width = 40;
  logo.height = 40;
  identity.append(logo);
  const heading = make("div", "platform-heading");
  heading.append(make("h3", "", platform.name), make("p", "platform-category", platform.category));
  identity.append(heading);
  top.append(identity, statusBadge(platform.status));
  card.append(top);

  card.append(make("p", "platform-description", platform.description));
  marketTags(platform.markets, card);

  const facts = make("dl", "platform-facts");
  [
    ["Demo", platform.demo ? "Available" : "Not applicable"],
    ["Read-only", platform.readOnly.startsWith("Yes") ? "Documented" : platform.readOnly.startsWith("Technically") ? "Possible" : "Not verified"],
    ["Compatibility", READINESS_LABELS[platform.readiness]],
  ].forEach(([label, value]) => {
    const row = make("div", "platform-fact");
    row.append(make("dt", "", label), make("dd", "", value));
    facts.append(row);
  });
  card.append(facts);

  const links = make("div", "platform-card-links");
  addLink(links, "Website ↗", platform.website, "text-link");
  if (platform.docs) addLink(links, "API docs ↗", platform.docs, "text-link");
  links.querySelectorAll("a").forEach((link) => link.addEventListener("click", stopLinkClick));
  card.append(
    links,
    make(
      "p",
      "platform-integration-note",
      platform.integration ? platform.integrationNote : "Integration not yet available."
    ),
    make("span", "platform-card-cta", platform.integration ? "View details & status →" : "View details →")
  );

  card.addEventListener("click", () => openDetails(platform.id));
  card.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      openDetails(platform.id);
    }
  });
  return card;
}

function section(title, className = "detail-section") {
  const node = make("section", className);
  node.append(make("h3", "", title));
  return node;
}

function renderDetails(platform, container) {
  container.replaceChildren();

  const header = make("div", "detail-header");
  const identity = make("div", "detail-identity");
  const logo = make("img", "platform-logo platform-logo-large");
  logo.src = platform.logo;
  logo.alt = "";
  logo.width = 56;
  logo.height = 56;
  identity.append(logo);
  const titleWrap = make("div");
  const title = make("h2", "", platform.name);
  title.id = "platform-dialog-title";
  titleWrap.append(title, make("p", "platform-category", platform.category));
  identity.append(titleWrap);
  header.append(identity, statusBadge(platform.status));
  container.append(header);

  const banner = make("div", "detail-note");
  if (platform.integration) {
    banner.append(make("strong", "", "Read-only market data is implemented; trading is not."));
    banner.append(make("p", "", "Connection status is shown only after a real public market-data request succeeds. No account, token, password or order endpoint is used."));
  } else {
    banner.append(make("strong", "", "API availability does not mean Chattrader support."));
    banner.append(make("p", "", "A provider may publish an API or demo environment. That does not mean Chattrader can use it today. No connection is implemented for this platform."));
  }
  container.append(banner);

  const overview = section("Platform overview");
  overview.append(make("p", "", platform.overview));
  container.append(overview);

  const markets = section("Markets supported");
  marketTags(platform.markets, markets);
  container.append(markets);

  container.append(renderConnectionStatus(platform));

  const grid = make("div", "detail-grid");
  const methods = section("Integration methods");
  addList(methods, platform.methods);
  const api = section("Official API availability");
  api.append(make("p", "", platform.api));
  api.append(make("p", "fine-print", `Documentation label: ${platform.apiLabel}`));
  const demo = section("Demo capabilities");
  demo.append(make("p", "", platform.demoNote));
  const limits = section("Compatibility limitations");
  addList(limits, platform.limitations);
  const retrieve = section("What Chattrader could potentially retrieve");
  addList(retrieve, platform.retrieve);
  const development = section("What development would be required");
  addList(development, platform.development);
  grid.append(methods, api, demo, limits, retrieve, development);
  container.append(grid);

  const readOnly = section("Read-only access");
  readOnly.append(make("p", "", platform.readOnly));
  container.append(readOnly);

  const workflow = section("Connection workflow", "detail-workflow");
  if (platform.integration) {
    workflow.append(make("strong", "", "Implemented public market-data workflow."));
    workflow.append(make("p", "muted", "Charts and analysis request validated historical candles through the backend read-only provider chain. A selected provider with a supported chart can open one public tick stream that updates only the current candle. The default Deriv path keeps its Yahoo Finance or labelled demo fallback; an explicit Kraken selection never substitutes a different provider."));
    addList(workflow, [
      "Public read-only request for historical OHLC candles and optional public ticks only.",
      "No brokerage password, API secret, private key or account number is requested.",
      "Live ticks are validated, deduplicated, bounded per browser socket and closed when the chart view exits.",
      "Indicators and reports stay on completed historical candles; live ticks never silently replace them.",
      "Test connection verifies a real public request; no live trading or orders are possible.",
      "Paper trading stays virtual and its database is untouched by this integration.",
    ]);
  } else {
    workflow.append(make("strong", "", "Integration not yet available."));
    workflow.append(make("p", "muted", "This page is for discovery and educational compatibility research. It does not request brokerage passwords, API secrets, private keys or financial account credentials, and no connection endpoint is active."));
  }
  container.append(workflow);

  const footer = make("div", "detail-links");
  addLink(footer, "Official website ↗", platform.website, "button button-ghost");
  if (platform.docs) addLink(footer, "Official API documentation ↗", platform.docs, "button button-ghost");
  if (platform.demoUrl) addLink(footer, "Official demo guidance ↗", platform.demoUrl, "button button-ghost");
  container.append(footer);

  const source = make("p", "fine-print detail-source");
  source.append(document.createTextNode("Official platform mark from "));
  addLink(source, platform.logoSource, platform.logoSource, "text-link");
  source.append(document.createTextNode(". Brand assets remain the property of their owners."));
  container.append(source);
}

let dialog = null;
let detailsContainer = null;
let providerDirectory = new Map();
let providerStatuses = new Map();
let providerBusy = new Set();
let derivStatus = {
  status: "not_tested",
  detail: "Status has not been checked in this browser session.",
  last_success_at: null,
  last_error: null,
  last_symbol: null,
  last_candle_count: 0,
  success_count: 0,
  markets: [],
  timeframes: [],
};
let derivTestBusy = false;

function openDetails(id) {
  const platform = PLATFORMS.find((item) => item.id === id);
  if (!platform || !dialog || !detailsContainer) return;
  renderDetails(platform, detailsContainer);
  refreshProviderStatus(platform);
  if (typeof dialog.showModal === "function") dialog.showModal();
  else dialog.setAttribute("open", "");
}

function closeDetails() {
  if (!dialog) return;
  if (typeof dialog.close === "function") dialog.close();
  else dialog.removeAttribute("open");
}

function currentFilters() {
  const search = document.getElementById("platform-search").value.trim().toLowerCase();
  const market = document.querySelector(".filter-chip.is-active")?.dataset.marketFilter || "all";
  const status = document.getElementById("platform-status-filter").value;
  const demo = document.getElementById("platform-demo-filter").value;
  const sort = document.getElementById("platform-sort").value;
  return { search, market, status, demo, sort };
}

function filteredPlatforms(filters) {
  const matches = PLATFORMS.filter((platform) => {
    const haystack = [platform.name, platform.category, platform.description, platform.status, ...platform.markets]
      .join(" ")
      .toLowerCase();
    if (filters.search && !haystack.includes(filters.search)) return false;
    if (filters.market !== "all" && !platform.markets.includes(filters.market)) return false;
    if (filters.status !== "All statuses" && platform.status !== filters.status) return false;
    if (filters.demo === "yes" && !platform.demo) return false;
    if (filters.demo === "no" && platform.demo) return false;
    return true;
  });

  if (filters.sort === "readiness") {
    matches.sort((a, b) => b.readiness - a.readiness || a.name.localeCompare(b.name));
  } else {
    matches.sort((a, b) => a.name.localeCompare(b.name));
  }
  return matches;
}

function renderDirectory() {
  const grid = document.getElementById("platform-grid");
  const empty = document.getElementById("platform-empty");
  const count = document.getElementById("platform-result-count");
  if (!grid || !empty || !count) return;

  const matches = filteredPlatforms(currentFilters());
  grid.replaceChildren(...matches.map(renderCard));
  empty.hidden = matches.length > 0;
  count.textContent = `${matches.length} of ${PLATFORMS.length} platforms`;
}

function resetFilters() {
  document.getElementById("platform-search").value = "";
  document.getElementById("platform-status-filter").value = "All statuses";
  document.getElementById("platform-demo-filter").value = "all";
  document.getElementById("platform-sort").value = "name";
  document.querySelectorAll(".filter-chip").forEach((chip) => {
    chip.classList.toggle("is-active", chip.dataset.marketFilter === "all");
  });
  renderDirectory();
}

function setupControls() {
  document.getElementById("platform-search").addEventListener("input", renderDirectory);
  ["platform-status-filter", "platform-demo-filter", "platform-sort"].forEach((id) => {
    document.getElementById(id).addEventListener("change", renderDirectory);
  });
  document.querySelectorAll(".filter-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      document.querySelectorAll(".filter-chip").forEach((item) => item.classList.remove("is-active"));
      chip.classList.add("is-active");
      renderDirectory();
    });
  });
  document.getElementById("platform-empty-reset").addEventListener("click", resetFilters);
  document.getElementById("platform-dialog-close").addEventListener("click", closeDetails);
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) closeDetails();
  });
}

export function initConnections() {
  dialog = document.getElementById("platform-dialog");
  detailsContainer = document.getElementById("platform-details");
  if (!dialog || !detailsContainer) return;
  setupControls();

  const supportNote = document.getElementById("platform-supported-count");
  if (supportNote) {
    supportNote.textContent = supportedPlatforms().length === 0
      ? "No live Chattrader integrations are implemented in this build."
      : `${supportedPlatforms().length} live Chattrader integrations implemented: Deriv public market data and Kraken public market data (read-only).`;
  }
  renderDirectory();
  refreshProviderDirectory();
}
