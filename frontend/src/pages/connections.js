// External trading platform discovery hub with five implemented read-only market-data
// adapters. Market-data status is claimed only after a real request succeeds; local
// MetaTrader adapters stay "unavailable" until a running terminal or bridge answers.
// Existing-account recognition (MetaTrader 5 local terminal, Deriv read-only token,
// Kraken read/query-only key) is verified once by the backend and stored only as a
// masked identity — secrets are never kept, and no provider can trade from here.

import {
  API_TIMEOUT_MS,
  activateProviderAccount,
  connectProviderAccount,
  disconnectProviderAccount,
  getAccountConnections,
  getDerivIntegrationStatus,
  getDerivTradingStatus,
  getDerivTradingInstruments,
  getDerivTradingQuote,
  connectDerivDemoTrading,
  disconnectDerivDemoTrading,
  updateDerivDemoSettings,
  startDerivDemoTrading,
  stopDerivDemoTrading,
  emergencyStopDerivDemoTrading,
  clearDerivDemoEmergencyStop,
  syncDerivDemoTrading,
  closeDerivDemoContract,
  updateDerivDemoLimitOrders,
  runDerivDemoCycle,
  cancelPaymentTransaction,
  checkPaymentTransactionStatus,
  createPaymentTransaction,
  getPaymentCapabilities,
  getCustomerPaymentProfile,
  initiatePaymentTransaction,
  getPaymentTransactions,
  mockConfirmPaymentRefund,
  mockConfirmPaymentTransaction,
  requestPaymentRefund,
  getWithdrawalCapabilities,
  getWithdrawableBalance,
  getWithdrawalRequests,
  createWithdrawalRequest,
  getWithdrawalAudit,
  setOwnerWithdrawalStatus,
  getMt5TradingStatus,
  getMt5TradingHistory,
  getMt5Previews,
  prepareMt5DemoPreview,
  confirmMt5DemoOrder,
  reconcileMt5DemoOrder,
  updateMt5TradingSettings,
  runMt5TradingCycle,
  authorizeMt5LiveTrading,
  emergencyStopMt5Trading,
  reconnectMt5Trading,
  getProviderDirectory,
  getProviderStatus,
  testDerivIntegration,
  testProvider,
} from "../services/api.js";
import {
  canConfirmMt5Preview,
  canReconcileMt5Intent,
  previewSecondsRemaining,
} from "./mt5Preview.js";

export const PLATFORMS = [
  {
    id: "metatrader-5",
    name: "MetaTrader 5",
    category: "Forex & CFD",
    logo: "./assets/platforms/metatrader5.ico",
    logoSource: "https://www.metatrader5.com/",
    description: "Multi-asset desktop terminal from MetaQuotes whose official Python bridge supplies Chattrader with read-only symbol discovery, quote snapshots and historical candles from a locally running terminal.",
    markets: ["Forex", "Stocks", "Indices", "Commodities", "Crypto"],
    website: "https://www.metatrader5.com/en",
    docs: "https://www.mql5.com/en/docs/python_metatrader5",
    demoUrl: "https://www.metatrader5.com/en/terminal/help/startworking/acc_open",
    demo: true,
    demoNote: "Demo accounts are opened through MetaQuotes brokers. Chattrader never collects your MT5 password; it recognizes only the account already logged in inside your local terminal.",
    api: "The official MetaTrader5 Python package reads discovered symbols, quote snapshots and historical OHLC from a running local terminal, and can recognize the logged-in account's login/server/company. No order or trade endpoint is called.",
    apiLabel: "Implemented official Python bridge (read-only)",
    readOnly: "Yes — symbol discovery, quotes, historical candles and masked account recognition (login suffix, server, company, currency) only. No balance, order, deposit or withdrawal data is read.",
    compatibility: "Implemented — requires the official package and a locally running MetaTrader 5 terminal logged in to a broker; availability depends on that terminal.",
    status: "Supported",
    readiness: 5,
    integration: "metatrader-5",
    integrationNote: "Local MetaTrader 5 terminal data implemented · read-only snapshots · masked account recognition · no trading access",
    integrationSummary: "MetaTrader 5 local terminal market data",
    timeframes: ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1wk", "1mo"],
    capabilities: {
      historical_candles: true,
      live_ticks: false,
      account_info: true,
      demo_account_documented: true,
      order_placement: false,
    },
    overview: "Chattrader reads MetaTrader 5 through MetaQuotes' official Python package and only from a terminal running on this machine. It discovers the symbols that terminal exposes, requests on-demand quote snapshots and validated historical OHLC candles, and labels every snapshot with its provider and timestamp. Connection status becomes connected only after a real terminal request succeeds; with no package, terminal or broker session it stays unavailable and no different provider is substituted. Account recognition reads only the login/server/company the terminal is already logged in with (masked in Chattrader); there is no persistent tick stream, credential collection or order access.",
    methods: ["Official MetaTrader5 Python package", "Local terminal symbol discovery", "On-demand quote and historical OHLC snapshots", "Provider-aware cache and stale detection", "Explicit unavailable state without substitution"],
    limitations: [
      "Requires a locally installed, running MetaTrader 5 terminal and the official Python package in a supported Python environment.",
      "Symbols, history depth and quote freshness depend on the broker and terminal session; nothing is invented when they are unavailable.",
      "Snapshots only: Chattrader does not open a persistent live tick stream for MetaTrader 5.",
      "Your MT5 password is never requested; recognition stores only a masked login suffix, and no balance, order, deposit or withdrawal data is read or stored.",
      "If the terminal or package is unavailable, explicit errors are shown instead of substituting Deriv, Kraken or Yahoo data.",
    ],
    retrieve: ["Discovered terminal symbols and native codes", "Validated historical OHLC candles", "Current quote snapshots on demand", "Provider attribution, timestamps, status and last error"],
    development: ["Official package and terminal detection", "Read-only symbol discovery and native code resolution", "Strict candle and quote validation", "Snapshot cache, stale detection and honest unavailable states", "Separate MT4 and MT5 registry adapters"],
  },
  {
    id: "metatrader-4",
    name: "MetaTrader 4",
    category: "Forex & CFD",
    logo: "./assets/platforms/metatrader4.ico",
    logoSource: "https://www.metatrader4.com/",
    description: "Legacy MetaQuotes forex terminal whose bundled read-only MQL4 file-bridge expert advisor supplies Chattrader with local symbol discovery, quote snapshots and historical candles.",
    markets: ["Forex", "Stocks", "Indices", "Commodities", "Crypto"],
    website: "https://www.metatrader4.com/en",
    docs: "https://docs.mql4.com/",
    demoUrl: "https://www.metatrader4.com/en/trading-platform/open-demo",
    demo: true,
    demoNote: "Demo accounts are opened through participating brokers. Chattrader collects no login and reads only the files the bundled read-only bridge writes.",
    api: "A bundled MQL4 expert advisor writes read-only status, symbol, quote-response and candle files inside the terminal's MQL4/Files folder. Chattrader validates every file and never sends orders or credentials through the bridge.",
    apiLabel: "Implemented read-only MQL4 file bridge",
    readOnly: "Yes — the included expert advisor only writes market-data files and cannot trade. Chattrader never reads account, order, deposit or withdrawal data.",
    compatibility: "Implemented — requires a locally running MetaTrader 4 terminal with the bundled bridge EA attached to a chart; coverage depends on that terminal.",
    status: "Supported",
    readiness: 5,
    integration: "metatrader-4",
    integrationNote: "Local MetaTrader 4 bridge implemented · read-only snapshots · no account or trading access",
    integrationSummary: "MetaTrader 4 local terminal bridge market data",
    timeframes: ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1wk", "1mo"],
    capabilities: {
      historical_candles: true,
      live_ticks: false,
      account_info: false,
      demo_account_documented: true,
      order_placement: false,
    },
    overview: "MetaTrader 4 has no official external data API, so Chattrader uses the bundled read-only MQL4 bridge expert advisor. Once the EA is compiled and attached in a locally running terminal, it publishes a heartbeat, discovered symbols and requested quote/candle files under MQL4/Files. Chattrader validates the files, labels snapshots with their provider and timestamps, and reports connected only after a real bridge request succeeds. The EA contains no trading functions; no credentials, account details, balances, deposits, withdrawals or orders are exchanged. Snapshot-only: no persistent tick stream is opened.",
    methods: ["Bundled read-only MQL4 expert advisor", "Local heartbeat and symbol discovery files", "Validated quote and historical OHLC file requests", "Provider-aware cache and stale detection", "Explicit unavailable state without substitution"],
    limitations: [
      "Requires a locally installed, running MetaTrader 4 terminal with Chattrader_ReadOnly_Bridge.mq4 compiled and attached to a chart.",
      "Symbols, history depth and heartbeat freshness depend on the broker, terminal and EA; nothing is fabricated when the bridge is absent or stale.",
      "Snapshots only: Chattrader does not open a persistent live tick stream through the bridge.",
      "The bundled EA has no order functions; Chattrader requests no MetaTrader login, password, account, deposit or withdrawal data.",
      "If the bridge is missing or stale, explicit errors are shown instead of substituting Deriv, Kraken or Yahoo data.",
    ],
    retrieve: ["Discovered bridge symbols and native codes", "Validated historical OHLC candles", "Current quote snapshots on demand", "Provider attribution, heartbeat age, timestamps, status and last error"],
    development: ["Read-only MQL4 bridge protocol and schema validation", "Heartbeat, staleness and reconnection detection", "Strict candle and quote validation", "Provider-aware cache and honest unavailable states", "Separate MT4 and MT5 registry adapters"],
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
    description: "Online trading provider whose free public WebSocket market-data endpoint supplies read-only historical candles and public tick updates to Chattrader, with an optional DEMO-only automated trading engine.",
    markets: ["Synthetic indices", "Forex", "Indices", "Commodities", "Crypto"],
    website: "https://deriv.com/",
    docs: "https://developers.deriv.com/docs/data/ticks-history/",
    demoUrl: "https://developers.deriv.com/docs/intro/api-overview",
    demo: true,
    demoNote: "Official documentation states users receive a default demo account and documents demo-balance reset workflows. Public market data uses no account; optional DEMO-only automated trading uses an encrypted trade-scoped token and refuses real accounts.",
    api: "Official public WebSocket ticks_history and ticks calls return validated historical OHLC candles and live quotes with no authentication, token, app registration, or brokerage account. Separately, documented REST accounts/OTP calls and the demo WebSocket support DEMO-only proposal, buy, sell, balance, portfolio and history operations; optional account recognition uses a read-only-scope token.",
    apiLabel: "Implemented public WebSocket + DEMO-only trading API",
    readOnly: "Yes — public market data uses only public calls, and optional account recognition uses only the documented authorize call. Public market data path: No brokerage account, token, password, order, deposit or withdrawal is used. DEMO automated trading is separate, encrypted server-side and capped at $10 stake; paid-account execution is disabled.",
    compatibility: "High — implemented, rate-limit paced and verified against the free public market-data endpoint; DEMO-only automated trading is isolated from Demo Simulation and Paper Trading.",
    status: "Supported",
    readiness: 5,
    integration: "deriv",
    integrationNote: "Read-only market data implemented · optional read-only account recognition · DEMO-only automated trading (paid execution disabled)",
    integrationSummary: "Deriv public market data + DEMO execution",
    timeframes: ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1wk", "1mo"],
    overview: "Deriv publishes a free public WebSocket endpoint for market data. Chattrader uses it for a curated set of Deriv-facing symbols, with strict candle validation, source attribution, short-lived caching and Yahoo Finance or labelled demo fallback. Validated ticks update only the chart's current candle; indicators stay on completed historical candles. The connection badge reflects real requests only. No credential is needed for market data; optional account recognition below uses a read-only-scope token once to authorize and then discards it. A separate Deriv DEMO automated trading panel connects to an official demo account using REST/OTP and the demo WebSocket, with encrypted server-side credentials, duplicate-order protection, emergency stop and broker-confirmed balances.",
    methods: ["Public WebSocket ticks_history", "Public WebSocket tick subscription", "Historical OHLC and live tick validation", "Cached and paced requests", "Yahoo Finance / labelled demo fallback", "Official REST accounts/OTP DEMO session", "DEMO-only proposal/buy/sell, sync and emergency stop"],
    limitations: [
      "Only approved Deriv-facing symbols are enabled; existing stocks and forex pairs keep their established behaviour.",
      "Deriv candles do not include volume, so volume indicators are unavailable for these feeds.",
      "Weekly and monthly candles are aggregated locally from complete daily Deriv candles and do not receive tick updates.",
      "Unauthenticated WebSocket calls are documented at 220 requests per minute; Chattrader caches, paces and reuses one stream per browser socket.",
      "Optional existing-account recognition below uses a read-only token once to authorize, then discards it. The separate DEMO trading panel stores an encrypted trade-scoped token server-side, refuses real accounts and never exposes the credential; paid-account execution is disabled.",
    ],
    retrieve: ["Validated historical OHLC candles", "Native 1m to 1d candles", "Validated public live ticks for the current candle", "Locally aggregated weekly/monthly candles", "Last verified request status for this server process", "Broker-confirmed DEMO balance, positions and history when connected"],
    development: ["Public endpoint request/response handling", "Strict OHLC and timestamp validation", "Rate-limit pacing and short-lived cache", "Provider attribution and honest fallback labelling", "Bounded live socket lifecycle and stale detection", "Encrypted credentials, OTP demo sessions, deduplication, reconciliation and emergency stop"],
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
    demoNote: "Kraken does not offer a separate public demo API for this read-only integration. Public data supplies no credentials; optional recognition below verifies a read/query-only key once and discards it.",
    api: "The unauthenticated Spot REST /public/OHLC endpoint returns validated candles, and the public v2 WebSocket trade channel streams matched trades. Separately, Kraken's signed private authentication can verify a read/query-only API key; no order, deposit or withdrawal endpoint is used.",
    apiLabel: "Implemented public REST + WebSocket (read-only)",
    readOnly: "Yes — public market data uses only public endpoints, and optional key verification uses only a signed Balance read whose values are discarded. No order, deposit, withdrawal or leverage endpoint is used, and balances are never returned to the browser.",
    compatibility: "High — implemented for curated USD crypto pairs with native 1m to 1d candles, bounded history, provider attribution and live current-candle updates.",
    status: "Supported",
    readiness: 5,
    integration: "kraken",
    integrationNote: "Read-only market data implemented · optional read-only account recognition · no trading access",
    integrationSummary: "Kraken public market data",
    timeframes: ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1wk"],
    capabilities: {
      historical_candles: true,
      live_ticks: true,
      account_info: true,
      demo_account_documented: false,
      order_placement: false,
    },
    overview: "Kraken publishes a free public OHLC endpoint and a public v2 trade stream. Chattrader uses them for a curated set of USD crypto symbols with strict candle validation, short-lived caching and explicit provider attribution. Public trades update only the chart's current candle; indicators stay on completed historical candles. Kraken does not expose a calendar-month candle through this endpoint, so 1mo is rejected instead of being mislabelled. The status badge reflects real requests only. No credential is needed for market data; optional account recognition below verifies a read/query-only key once and discards it.",
    methods: ["Public REST OHLC candles", "Public v2 trade subscription", "OHLC and trade validation", "Short-lived cache and explicit provider routing", "Honest unavailable state instead of silent substitution"],
    limitations: [
      "Only curated USD crypto symbols are enabled for Kraken; the default Deriv path and existing stock/forex behaviour are unchanged.",
      "REST returns at most 720 recent candles, so long ranges contain less history than requested.",
      "Kraken's 1wk candle is a rolling 10080-minute interval, not a calendar-aligned week; 1mo is not supported.",
      "The newest REST candle is the current, not-yet-committed interval and is never used for bot decisions.",
      "Live trades update the current chart candle only; indicators keep using completed historical candles.",
      "No Kraken account, token, password, order, deposit or withdrawal is used for market data. Optional recognition below uses a read/query-only key once, then discards it; balances are never returned.",
    ],
    retrieve: ["Validated historical OHLCV candles", "Up to 720 recent candles per supported interval", "Validated public trades for the current candle", "Last verified historical request status for this server process", "Bounded live-stream status with stale detection"],
    development: ["Public REST and WebSocket request handling", "Strict OHLC, trade timestamp and duplicate validation", "Native interval and symbol mapping", "Provider-aware cache and honest status labelling", "Bounded live socket lifecycle and cleanup"],
  },
  {
    id: "yahoo-finance",
    name: "Yahoo Finance",
    category: "Historical data",
    logo: "./assets/platforms/yahoo.svg",
    logoSource: "https://finance.yahoo.com/",
    description: "Public finance charts whose unauthenticated chart endpoint supplies Chattrader with delayed historical OHLC candles for curated stocks, indices, crypto, commodities and forex symbols only.",
    markets: ["Stocks", "Indices", "Crypto", "Commodities", "Forex"],
    website: "https://finance.yahoo.com/",
    docs: "https://finance.yahoo.com/",
    demoUrl: "",
    demo: false,
    demoNote: "Yahoo Finance charts are public, but Chattrader has no demo environment, account or token for this endpoint; all delayed historical requests are read-only.",
    api: "An unauthenticated public chart endpoint returns delayed historical OHLC snapshots. Chattrader uses it only as a read-only source with validation, source labels and short-lived caching; there is no live tick subscription, account, order or authenticated endpoint.",
    apiLabel: "Unofficial public chart endpoint (delayed, read-only)",
    readOnly: "Yes — delayed historical chart data only. No live ticks, account, token, password, order, deposit or withdrawal endpoint is used.",
    compatibility: "High — implemented for curated symbols as delayed historical snapshots with provider attribution, validation and explicit no-live-ticks labelling.",
    status: "Supported",
    readiness: 5,
    integration: "yahoo-finance",
    integrationNote: "Delayed historical charts implemented · read-only · no live ticks, credentials or orders",
    integrationSummary: "delayed Yahoo Finance historical charts",
    timeframes: ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1wk", "1mo"],
    capabilities: {
      historical_candles: true,
      live_ticks: false,
      account_info: false,
      demo_account_documented: false,
      order_placement: false,
    },
    overview: "Yahoo Finance publishes public chart pages, but Chattrader deliberately uses only a narrow, unofficial read-only endpoint. It fetches delayed historical OHLC candles for a curated set of stocks, indices, crypto, commodities and forex symbols. Every snapshot is labelled and cached briefly; there is no live tick stream, no account or token, and no order, balance or deposit access. Delays and availability are outside Chattrader's control, so delayed values are never presented as live prices.",
    methods: ["Unofficial public chart request for delayed historical OHLC", "Strict candle and timestamp validation", "Short-lived cache with request timeouts", "Provider attribution and delayed-data labelling", "No tick subscription or authenticated endpoint"],
    limitations: [
      "Values may be delayed and are labelled as historical snapshots; they are never presented as live ticks or live prices.",
      "No live ticks: no WebSocket, tick subscription or current-candle update is implemented for Yahoo Finance.",
      "No credentials: no Yahoo account, token, password, API key or broker login is requested or stored.",
      "No orders: no account, balance, deposit, withdrawal or order endpoint is used.",
      "The chart endpoint is unofficial; there is no documented no-auth quota and availability can change without notice.",
      "No separate demo environment is used; public historical charts are read only.",
    ],
    retrieve: ["Validated but potentially delayed historical OHLC candles", "Curated stocks, indices, crypto, commodities and forex symbols", "Source label and timestamp for each snapshot", "Last verified historical request status for this server process"],
    development: ["Curated symbol and native code mapping", "Late and partial candle validation", "Delayed-data labelling and cache policy", "Registry-backed status and capability reporting"],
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

function joinSummaries(items) {
  const values = (items || []).filter(Boolean);
  if (values.length <= 1) return values[0] || "";
  if (values.length === 2) return `${values[0]} and ${values[1]}`;
  return `${values.slice(0, -1).join(", ")} and ${values[values.length - 1]}`;
}

const CONNECTION_LABELS = {
  connected: "Connected (verified)",
  // This badge reports live-feed verification only. Historical data can be
  // loaded without a Test connection request having succeeded here.
  not_tested: "Not tested (live feed)",
  stale: "Stale",
  checking: "Checking",
  requires_credentials: "Requires credentials",
  planned: "Planned",
  unavailable: "Unavailable",
};

const CONNECTION_CLASSES = {
  connected: "connection-status-connected",
  not_tested: "connection-status-not-tested",
  stale: "connection-status-stale",
  checking: "connection-status-not-tested",
  requires_credentials: "connection-status-requires-credentials",
  planned: "connection-status-planned",
  unavailable: "connection-status-unavailable",
};

function statusAfterTransportFailure(previous, error, action = "Status could not be verified yet") {
  const base = previous && typeof previous === "object" ? { ...previous } : {};
  const hadSuccess = Boolean(base.last_success_at);
  return {
    ...base,
    status: hadSuccess ? "stale" : base.status === "unavailable" ? "unavailable" : "checking",
    detail: hadSuccess
      ? `${action}: ${error.message}. Last successful update is shown below.`
      : `${action}: ${error.message}`,
    last_error: error.message,
  };
}

function connectionLabel(status) {
  if (status && typeof status === "object") {
    if (status.implemented === false || status.status === "not_implemented") return "NOT IMPLEMENTED";
    return CONNECTION_LABELS[status.status] || "Not tested";
  }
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

function liveStreamLabel(stream, status) {
  if (status?.capabilities?.live_ticks === false || stream?.supported === false) {
    return "Not implemented (historical-only)";
  }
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
  } else if (capabilities.live_ticks === false) {
    labels.push("No live ticks");
  }
  if (capabilities.account_info) labels.push("Existing account recognition (read-only)");
  else if (capabilities.account_info === false) labels.push("No account access");
  if (capabilities.demo_account_documented) labels.push("Demo environment documented");
  labels.push("Order placement disabled");
  return labels.join(" · ");
}

function dataModeText(status) {
  if (status?.implemented === false) return "No data connection implemented";
  if (String(status?.connection_type || "").startsWith("local_terminal")) {
    return "Local terminal snapshots only (no live tick stream)";
  }
  if (status?.capabilities?.live_ticks === false || status?.streaming?.supported === false) {
    return "Historical snapshots only (delayed; no live ticks)";
  }
  if (status?.streaming?.enabled_in_charts === false) {
    return "Historical snapshots (live ticks documented, not enabled in charts)";
  }
  return "Historical snapshots + live tick updates";
}

function fallbackConnectionStatus(platform) {
  if (platform.status === "Not supported") return "unavailable";
  if (platform.status === "Supported") return "not_tested";
  if (platform.status === "Planned") return "requires_credentials";
  return "requires_credentials";
}

const CONNECTION_TYPES = {
  kraken: "public_https",
  "yahoo-finance": "public_https",
  "metatrader-5": "local_terminal_api",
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
      account_info: true,
      demo_account_documented: true,
      order_placement: false,
    },
    last_success_at: derivStatus.last_success_at,
    last_error: derivStatus.last_error,
    last_error_at: derivStatus.last_error_at || null,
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
    credentials: "None for public market data. Optional account recognition uses a read-only-scope token once; it is never stored.",
    cost: "Free public endpoint today; limits can change without notice.",
  };
}

function statusForPlatform(platform) {
  if (platform.id === "deriv") return derivProviderStatus();
  const descriptor = providerDirectory.get(platform.id);
  const capabilities = descriptor?.capabilities || platform.capabilities || {};
  const streaming = capabilities.live_ticks
    ? descriptor?.streaming || {}
    : { supported: false, enabled: false, note: "No live tick stream is implemented for this provider." };
  const implemented = Boolean(platform.integration);
  const fallback = {
    provider_id: platform.id,
    provider: platform.name,
    status: fallbackConnectionStatus(platform),
    detail: implemented
      ? "Status has not been checked in this browser session."
      : `NOT IMPLEMENTED — Chattrader has no read-only adapter for ${platform.name} (${platform.status}).`,
    implemented,
    capabilities,
    last_success_at: null,
    last_error: null,
    markets: descriptor?.markets || platform.markets,
    timeframes: descriptor?.timeframes || platform.timeframes || [],
    connection_type: descriptor?.connection_type || CONNECTION_TYPES[platform.id] || "not_available",
    streaming,
    documentation: descriptor?.documentation || platform.docs,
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
    connectionLabel(status)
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
    dataModeText(status),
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
      liveStreamLabel(status.streaming, status),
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
        ? String(status.connection_type || "").startsWith("local_terminal")
          ? "Test connection makes one real, read-only request to the local terminal or bridge and only reports connected when it succeeds. No login, token, password, account or order is used; snapshots only, no live tick stream."
          : status.capabilities?.live_ticks === false
            ? "Test connection makes one real, read-only public historical-candle request. This provider is delayed historical-only: no live ticks start from the chart. It never logs in, requests a token or password, or places an order."
            : "Test connection makes one real, read-only public historical-candle request. Live ticks start from the chart and stay read-only. It never logs in, requests a token or password, or places an order."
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
  badge.textContent = connectionLabel(status);
  setText(statusId(prefix, "connection-detail"), status.detail || "Status is unavailable.");
  setText(statusId(prefix, "provider"), status.provider || platform.name);
  setText(statusId(prefix, "readiness"), platform.status);
  setText(statusId(prefix, "capabilities"), capabilityText(status));
  setText(statusId(prefix, "credentials"), status.credentials || "None are requested or stored by Chattrader.");
  setText(statusId(prefix, "cost"), status.cost || "No paid plan is used by Chattrader.");
  setText(statusId(prefix, "markets"), (status.markets || []).join(", ") || "Not available");
  setText(statusId(prefix, "timeframes"), (status.timeframes || []).join(", ") || "Not available");
  setText(statusId(prefix, "connection-type"), status.connection_type || "Not available");
  setText(statusId(prefix, "data-mode"), dataModeText(status));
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
    setText(statusId(prefix, "live-stream"), liveStreamLabel(status.streaming, status));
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
    applyDerivStatus(await getDerivIntegrationStatus({ timeoutMs: 15000 }));
  } catch (error) {
    applyDerivStatus(statusAfterTransportFailure(derivProviderStatus(), error));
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
    applyDerivStatus(statusAfterTransportFailure(derivProviderStatus(), error, "Test failed"));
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
    const directory = await getProviderDirectory({ timeoutMs: 15000 });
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
    const status = await getProviderStatus(platform.id, { timeoutMs: 15000 });
    providerStatuses.set(platform.id, status);
    updateStatusDom(platform, status);
  } catch (error) {
    const status = statusAfterTransportFailure(statusForPlatform(platform), error);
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
    const status = statusAfterTransportFailure(statusForPlatform(platform), error, "Test failed");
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

// ─────────────────────────────────────────────────────────────────────────────
// Existing-account connection (read-only/paper only)
//
// The backend verifies an account the user already owns and stores only a
// masked identity per signed-in user. This UI never receives a balance, never
// stores a secret in the browser, offers no connect action for providers that
// cannot genuinely recognize an account (MT4 bridge, Yahoo historical feed,
// planned providers), and clears every secret field immediately after submit.
// ─────────────────────────────────────────────────────────────────────────────

const ACCOUNT_PROVIDER_IDS = new Set(["metatrader-5", "deriv", "kraken"]);

const ACCOUNT_FALLBACK_DETAIL = {
  "metatrader-5":
    "Uses the account already logged in inside your locally running MetaTrader 5 terminal. Chattrader never asks for your MT5 password and stores only a masked recognition (login suffix, server and company).",
  deriv:
    "Paste a Deriv API token created with the read-only scope only (no trading, payments or admin scopes). It is used once to authorize and recognize your account, then discarded — never stored or shown again.",
  kraken:
    "Paste a Kraken API key/secret pair created with read/query permissions only (no trading, funding or withdrawal permissions). The pair is used once to verify the key, then discarded — never stored, and your balances are never returned to the browser.",
  "metatrader-4":
    "The MetaTrader 4 read-only bridge EA publishes market data only; it deliberately does not publish account identity, so Chattrader cannot genuinely recognize an MT4 account yet. MT4 market data still works when the bridge EA is running in your terminal.",
  "yahoo-finance":
    "Yahoo Finance is a historical market-data source only. It has no Chattrader trading account to connect, and no account connection is offered for it.",
};

let accountConnections = [];
let accountCapabilities = new Map();
let accountConnectionsLoaded = false;
let accountConnectionsError = null;
let accountBusyProviders = new Set();
let accountBusyConnections = new Set();
let currentAccountPlatformId = null;

function accountTypeLabel(accountType, providerId) {
  if (accountType === "demo") return "Demo account";
  if (accountType === "real") return "Real account recognized (trading stays simulated)";
  if (providerId === "kraken") return "Read/query API key";
  return "Account type not reported";
}

function accountCapabilityFor(platform) {
  const loaded = accountCapabilities.get(platform.id);
  if (loaded) return loaded;
  const supported = ACCOUNT_PROVIDER_IDS.has(platform.id);
  return {
    provider_id: platform.id,
    name: platform.name,
    account_connection_supported: supported,
    auth_method:
      platform.id === "metatrader-5"
        ? "local_terminal"
        : platform.id === "deriv"
          ? "api_token_readonly"
          : platform.id === "kraken"
            ? "api_key_readonly"
            : "none",
    detail:
      ACCOUNT_FALLBACK_DETAIL[platform.id] ||
      "No account connection is implemented for this provider in this build. Chattrader will not pretend to connect an account it cannot verify.",
    secret_fields:
      platform.id === "deriv"
        ? ["api_token"]
        : platform.id === "kraken"
          ? ["api_key", "api_secret"]
          : [],
    capabilities: platform.capabilities || {},
  };
}

function accountSectionId(platform) {
  return `${statusPrefix(platform)}-account-section`;
}

function accountFeedbackId(platform) {
  return `${statusPrefix(platform)}-account-feedback`;
}

function accountErrorMessage(error) {
  const detail = error?.payload?.detail;
  if (detail && typeof detail === "object" && detail.message) return String(detail.message);
  return error?.message || "Account connection failed. Please try again.";
}

function setAccountFeedback(platform, text) {
  const node = document.getElementById(accountFeedbackId(platform));
  if (node) node.textContent = text || "";
  return node;
}

function setAccountSummaryFeedback(text) {
  const node = document.getElementById("account-connections-feedback");
  if (node) node.textContent = text || "";
  return node;
}

function applyAccountPayload(payload) {
  if (!payload || typeof payload !== "object") return;
  if (Array.isArray(payload.connections)) {
    accountConnections = payload.connections.filter((item) => item && item.provider_id);
  }
  if (Array.isArray(payload.capabilities)) {
    accountCapabilities = new Map(
      payload.capabilities.filter((item) => item?.provider_id).map((item) => [item.provider_id, item])
    );
  }
  accountConnectionsLoaded = true;
  accountConnectionsError = null;
}

async function refreshAccountConnections(feedbackText = "") {
  try {
    const payload = await getAccountConnections({ timeoutMs: API_TIMEOUT_MS });
    applyAccountPayload(payload);
  } catch (error) {
    accountConnectionsError = error;
    accountConnectionsLoaded = false;
  }
  paintAccountSummary();
  refreshProviderAccountHint();
  repaintAccountSection(feedbackText);
}

// Payments readiness (EcoCash + Visa/Mastercard): reflect the backend
// capability registry when it answers (coming soon / unavailable / not
// configured / sandbox-mock), but the static panel is already honest if it
// cannot (signed out, offline, or an older backend). Checkout collects only a
// method, amount and currency — card details belong to the gateway's hosted
// checkout and EcoCash approval to EcoCash's own flow, never to this page.
// A transaction counts as successful only after a verified provider callback
// or an authenticated status check, never from a browser message. Sandbox
// buttons below exist only when the backend itself reports sandbox mode, and
// they move ledger test entries — never balances.
const PAYMENT_STATUS_LABELS = {
  pending: "Pending",
  successful: "Successful",
  failed: "Failed",
  cancelled: "Cancelled",
};

const PAYMENT_METHOD_LABELS = {
  ecocash: "EcoCash",
  visa: "Visa",
  mastercard: "Mastercard",
  onemoney: "OneMoney",
  telecash: "Telecash",
  paynow: "Paynow hosted checkout",
  card: "Visa / Mastercard",
};

const PAYMENT_METHOD_PROVIDERS = {
  ecocash: "ecocash",
  onemoney: "ecocash",
  telecash: "ecocash",
  paynow: "ecocash",
  visa: "card_gateway",
  mastercard: "card_gateway",
  card: "card_gateway",
};

const PAYMENT_INITIATION_LABELS = {
  not_initiated: "Not started",
  initiated: "Checkout started",
  checked: "Status checked",
  failed: "Provider unavailable",
};

const paymentProviderByMethod = {};
const paymentOptionByMethod = {};
let paymentTransactionsCache = [];

function paymentMethodOfProvider(provider) {
  if (provider?.payment_method === "card" || provider?.id === "card_gateway") return "card";
  if (provider?.id === "paynow") return "paynow";
  return "ecocash";
}

function legacyMethodOfSelected(method) {
  if (method === "visa" || method === "mastercard" || method === "card") return "card";
  return "ecocash";
}

function formatPaymentAmount(transaction) {
  const cents = Number(transaction?.amount_cents);
  const amount = Number.isFinite(cents) ? (cents / 100).toFixed(2) : "—";
  const currency = String(transaction?.currency || "").trim().toUpperCase();
  return currency ? `${currency} ${amount}` : amount;
}

function setPaymentCheckoutFeedback(text) {
  const feedback = document.getElementById("payment-checkout-feedback");
  if (feedback) feedback.textContent = text;
}

function selectedPaymentMethod() {
  const checked = document.querySelector('input[name="payment-method"]:checked');
  return PAYMENT_METHOD_LABELS[checked?.value] ? checked.value : "ecocash";
}

function updatePaymentCheckoutAvailability() {
  const button = document.getElementById("payment-checkout-start");
  if (!button) return;
  const method = selectedPaymentMethod();
  const option = paymentOptionByMethod[method] || paymentProviderByMethod[legacyMethodOfSelected(method)];
  const label = PAYMENT_METHOD_LABELS[method];
  if (option?.sandbox_enabled === true) {
    button.disabled = false;
    button.textContent = "Start sandbox test payment";
    setPaymentCheckoutFeedback(
      `${label} sandbox checkout is available for testing only: it creates a pending test transaction. No real payment is taken and no card details or EcoCash credentials are entered here.`
    );
  } else {
    button.disabled = true;
    button.textContent = "Continue to secure checkout";
    setPaymentCheckoutFeedback(
      option?.configuration_status === "configured"
        ? `${label} live processing is not activated yet, so no payment can start. Paper-trading balances are simulated and are never funded by payments.`
        : `Payments are unavailable until an authorised ${label} provider is configured. No payment can start here today.`
    );
  }
}

async function runPaymentAction(action, successText) {
  setPaymentCheckoutFeedback("Working…");
  try {
    await action();
    setPaymentCheckoutFeedback(successText);
    await refreshPaymentHistory();
  } catch (error) {
    setPaymentCheckoutFeedback(
      `${error?.message || "The payment action failed."} No payment state changed. Please check the message and try again.`
    );
    await refreshPaymentHistory();
  }
}

async function startPaymentCheckout() {
  const method = selectedPaymentMethod();
  const option = paymentOptionByMethod[method] || paymentProviderByMethod[legacyMethodOfSelected(method)];
  const label = PAYMENT_METHOD_LABELS[method];
  if (option?.sandbox_enabled !== true) {
    updatePaymentCheckoutAvailability();
    return;
  }
  const amountInput = document.getElementById("payment-amount");
  const currencyInput = document.getElementById("payment-currency");
  const amount = Number(amountInput?.value);
  if (!Number.isFinite(amount) || amount <= 0) {
    setPaymentCheckoutFeedback("Enter an amount greater than zero. No payment was started.");
    return;
  }
  const amountCents = Math.round(amount * 100);
  if (amountCents <= 0) {
    setPaymentCheckoutFeedback("Enter an amount greater than zero. No payment was started.");
    return;
  }
  const currency = String(currencyInput?.value || "").trim().toUpperCase();
  if (!/^[A-Z]{3}$/.test(currency)) {
    setPaymentCheckoutFeedback(
      "Enter a three-letter currency code (for example USD). No payment was started."
    );
    return;
  }
  const button = document.getElementById("payment-checkout-start");
  if (button) button.disabled = true;
  setPaymentCheckoutFeedback(`Creating your pending ${label} test transaction…`);
  try {
    const transaction = await createPaymentTransaction(
      {
        provider_id: PAYMENT_METHOD_PROVIDERS[method],
        selected_method: method,
        kind: "deposit",
        amount_cents: amountCents,
        currency,
      },
      { timeoutMs: API_TIMEOUT_MS }
    );
    const initiated = await initiatePaymentTransaction(transaction.reference, { timeoutMs: API_TIMEOUT_MS });
    const hostedUrl =
      typeof initiated?.checkout_url === "string" && /^https:\/\//i.test(initiated.checkout_url)
        ? initiated.checkout_url
        : "";
    const initiationLabel =
      PAYMENT_INITIATION_LABELS[initiated?.initiation_status] || "Provider not contacted";
    setPaymentCheckoutFeedback(
      hostedUrl
        ? `${label} sandbox checkout started (${transaction.reference}) — pending. Continue only in the provider's hosted page; Chattrader never collects card details or EcoCash credentials. No real payment has been taken.`
        : `${label} sandbox checkout started (${transaction.reference}) — pending. ${initiationLabel}: no provider was contacted and no real payment was taken. Use the status controls in your history to change this test entry.`
    );
    if (hostedUrl) {
      addLink(
        document.getElementById("payment-checkout-feedback"),
        "Open sandbox hosted checkout",
        hostedUrl,
        "text-link payment-checkout-link"
      );
    }
    await refreshPaymentHistory();
  } catch (error) {
    setPaymentCheckoutFeedback(
      `Could not start the ${label} payment: ${error?.message || "request failed."} No payment was taken. Check the amount and try again.`
    );
  } finally {
    updatePaymentCheckoutAvailability();
  }
}

function bindPaymentCheckout() {
  const section = document.getElementById("payment-checkout");
  if (!section || section.dataset.bound === "true") return;
  section.dataset.bound = "true";
  section.querySelectorAll('input[name="payment-method"]').forEach((input) => {
    input.addEventListener("change", updatePaymentCheckoutAvailability);
  });
  document
    .getElementById("payment-checkout-start")
    ?.addEventListener("click", () => void startPaymentCheckout());
}

function paymentActionButton(label, onClick) {
  const button = make("button", "button button-ghost payment-action", label);
  button.type = "button";
  button.addEventListener("click", () => void onClick());
  return button;
}

function renderPaymentTransactions(transactions) {
  const container = document.getElementById("payment-transactions");
  if (!container) return;
  const items = Array.isArray(transactions) ? transactions : [];
  paymentTransactionsCache = items;
  container.replaceChildren();
  if (!items.length) {
    container.append(
      make(
        "p",
        "muted fine-print",
        "No payment transactions yet. Deposits and withdrawals are unavailable, and nothing here moves real money or your simulated paper-trading balance."
      )
    );
    return;
  }
  items.forEach((transaction) => {
    const status = PAYMENT_STATUS_LABELS[transaction?.status] ? transaction.status : "pending";
    const rawMethod = transaction?.selected_method || transaction?.payment_method;
    const method = PAYMENT_METHOD_LABELS[rawMethod]
      ? rawMethod
      : transaction?.provider === "card_gateway"
        ? "card"
        : "ecocash";
    const option = paymentOptionByMethod[method] || paymentProviderByMethod[legacyMethodOfSelected(method)];
    const sandboxAvailable = option?.sandbox_enabled === true && transaction?.mode === "sandbox";
    const cardMethod = method === "card" || method === "visa" || method === "mastercard";
    const declined = status === "failed" && transaction?.failure_code === "card_declined";
    const row = make("div", "ecocash-transaction-row payment-transaction-row");
    const detailParts = [
      PAYMENT_METHOD_LABELS[method],
      transaction?.kind === "withdrawal" ? "Withdrawal" : "Deposit",
      formatPaymentAmount(transaction),
    ];
    if (transaction?.mode === "sandbox") detailParts.push("Sandbox mock");
    if (PAYMENT_INITIATION_LABELS[transaction?.initiation_status]) {
      detailParts.push(PAYMENT_INITIATION_LABELS[transaction.initiation_status]);
    }
    const providerStatus = String(transaction?.last_provider_status || "");
    if (providerStatus) detailParts.push(`Provider: ${providerStatus}`);
    if (transaction?.refund_status && transaction.refund_status !== "none") {
      detailParts.push(`Refund: ${transaction.refund_status}`);
    }
    const created = String(transaction?.created_at || "");
    if (created.slice(4, 5) === "-" && created.slice(7, 8) === "-") {
      detailParts.push(created.slice(0, 10));
    }
    row.append(
      make("span", "ecocash-transaction-reference", String(transaction?.reference || "—")),
      make("span", "", detailParts.join(" · ")),
      make(
        "span",
        `payment-status payment-status-${status}`,
        declined ? "Failed / declined" : PAYMENT_STATUS_LABELS[status]
      )
    );

    const actions = make("div", "payment-transaction-actions");
    const reference = String(transaction?.reference || "");
    if (reference && status === "pending") {
      actions.append(
        paymentActionButton("Cancel", () =>
          runPaymentAction(
            () => cancelPaymentTransaction(reference, { timeoutMs: API_TIMEOUT_MS }),
            `${reference} cancelled. No money moved.`
          )
        )
      );
      if (sandboxAvailable) {
        const initiated =
          transaction?.initiation_status === "initiated" ||
          transaction?.initiation_status === "checked";
        if (initiated) {
          actions.append(
            paymentActionButton("Check status", () =>
              runPaymentAction(
                () => checkPaymentTransactionStatus(reference, { timeoutMs: API_TIMEOUT_MS }),
                `${reference} status refreshed from the sandbox provider. This check moved no money.`
              )
            )
          );
        }
        actions.append(
          paymentActionButton("Sandbox: succeed", () =>
            runPaymentAction(
              () => mockConfirmPaymentTransaction(reference, "successful", { timeoutMs: API_TIMEOUT_MS }),
              `${reference} marked successful (sandbox mock only).`
            )
          ),
          paymentActionButton(cardMethod ? "Sandbox: decline" : "Sandbox: fail", () =>
            runPaymentAction(
              () =>
                mockConfirmPaymentTransaction(
                  reference,
                  cardMethod ? "declined" : "failed",
                  { timeoutMs: API_TIMEOUT_MS }
                ),
              `${reference} marked failed (sandbox mock only).`
            )
          )
        );
      }
    }
    if (reference && (status === "failed" || status === "cancelled")) {
      actions.append(
        paymentActionButton("Retry payment", () =>
          runPaymentAction(
            () =>
              createPaymentTransaction(
                {
                  payment_method: method,
                  kind: transaction?.kind === "withdrawal" ? "withdrawal" : "deposit",
                  amount_cents: Number(transaction?.amount_cents),
                  currency: String(transaction?.currency || ""),
                },
                { timeoutMs: API_TIMEOUT_MS }
              ),
            `A new pending ${PAYMENT_METHOD_LABELS[method]} attempt was created.`
          )
        )
      );
    }
    if (
      reference &&
      method === "card" &&
      status === "successful" &&
      (transaction?.refund_status === "none" || transaction?.refund_status === "failed" || !transaction?.refund_status)
    ) {
      actions.append(
        paymentActionButton("Request refund", () =>
          runPaymentAction(
            () => requestPaymentRefund(reference, { timeoutMs: API_TIMEOUT_MS }),
            `Refund requested for ${reference} — its status is tracked separately.`
          )
        )
      );
    }
    if (reference && method === "card" && transaction?.refund_status === "pending" && sandboxAvailable) {
      actions.append(
        paymentActionButton("Sandbox: refund succeeds", () =>
          runPaymentAction(
            () => mockConfirmPaymentRefund(reference, "successful", { timeoutMs: API_TIMEOUT_MS }),
            `Refund for ${reference} marked successful (sandbox mock only).`
          )
        ),
        paymentActionButton("Sandbox: refund fails", () =>
          runPaymentAction(
            () => mockConfirmPaymentRefund(reference, "failed", { timeoutMs: API_TIMEOUT_MS }),
            `Refund for ${reference} marked failed (sandbox mock only).`
          )
        )
      );
    }
    if (actions.childNodes.length) row.append(actions);
    container.append(row);
  });
}

async function refreshPaymentHistory() {
  try {
    const history = await getPaymentTransactions({ timeoutMs: API_TIMEOUT_MS });
    renderPaymentTransactions(history?.transactions);
  } catch {
    // Keep the static history copy; signed-out or offline panels stay honest.
  }
}

function applyPaymentProviderState(provider) {
  const method = paymentMethodOfProvider(provider);
  paymentProviderByMethod[method] = provider;
  const prefix = method;
  const badge = document.getElementById(`${prefix}-status-badge`);
  const deposits = document.getElementById(`${prefix}-deposits-state`);
  const withdrawals = document.getElementById(`${prefix}-withdrawals-state`);
  const connection = document.getElementById(`${prefix}-connection-state`);
  const methodState = document.getElementById(`${prefix}-method-state`);
  const disabled = provider.deposits_enabled === false && provider.withdrawals_enabled === false;
  const configured = provider.configured === true;
  const sandbox = provider.sandbox_enabled === true || provider.status === "sandbox";
  const mode = provider.mode || "unavailable";
  if (badge) {
    badge.textContent = sandbox
      ? "Sandbox"
      : provider.status === "coming_soon"
        ? "Coming soon"
        : configured
          ? "Unavailable"
          : "Not configured";
  }
  if (deposits) deposits.textContent = sandbox ? "Sandbox only" : "Unavailable";
  if (withdrawals) withdrawals.textContent = sandbox ? "Sandbox only" : "Unavailable";
  if (methodState) {
    methodState.textContent = sandbox
      ? "Sandbox test"
      : provider.status === "coming_soon"
        ? "Coming soon"
        : configured
          ? "Not activated"
          : "Unavailable";
  }
  if (connection) {
    connection.textContent = sandbox
      ? "Sandbox (mock) — no real payments"
      : mode === "live"
        ? configured
          ? "Configured — live processing not activated"
          : "Not configured"
        : provider.status === "coming_soon"
          ? "Not connected"
          : configured
            ? "Configured — live processing not activated"
            : "Not configured";
  }
  return disabled;
}

function describePaymentProvider(provider) {
  const method = paymentMethodOfProvider(provider);
  const label = PAYMENT_METHOD_LABELS[method];
  if (provider.sandbox_enabled === true || provider.status === "sandbox") {
    return `${label} is in sandbox (mock) mode for development and testing — transactions are test ledger entries only and no real money moves.`;
  }
  if (provider.status === "coming_soon") {
    return method === "card"
      ? "Visa/Mastercard via an authorised gateway's hosted checkout is coming soon — payments are disabled, and Chattrader never collects card numbers or CVVs."
      : "EcoCash is coming soon — deposits and withdrawals are disabled, and Chattrader never asks for an EcoCash PIN, password or one-time code.";
  }
  return provider.configured === true
    ? `${label} settings exist, but live processing is not activated — deposits and withdrawals are unavailable.`
    : `${label} is not configured by the operator — deposits and withdrawals are unavailable.`;
}

async function refreshPaymentCapabilities() {
  const status =
    document.getElementById("payments-capability-status") ||
    document.getElementById("ecocash-capability-status");
  if (!status) return;
  try {
    const payload = await getPaymentCapabilities({ timeoutMs: API_TIMEOUT_MS });
    const providers = Array.isArray(payload?.providers) ? payload.providers : [];
    const known = providers.filter(
      (item) => item?.id === "ecocash" || item?.id === "card_gateway"
    );
    if (!known.length) return;
    known.forEach((provider) => applyPaymentProviderState(provider));
    const descriptions = known.map((provider) => describePaymentProvider(provider));
    status.textContent = `Server-verified: ${descriptions.join(" ")} Paper-trading profits are virtual and cannot be withdrawn.`;
    updatePaymentCheckoutAvailability();
    await refreshPaymentHistory();
  } catch {
    // Keep the static coming-soon copy; a signed-out or offline panel must
    // look exactly as unavailable as a signed-in one.
  }
}

function setStatusNode(id, text) {
  const node = document.getElementById(id);
  if (node) node.textContent = text;
}

// ---------------------------------------------------------------------------
// Withdrawal management: verified broker balance, operator-verified masked
// destinations, duplicate-protected requests, owner review and audit.
// No credential-shaped field is ever collected or sent.
// ---------------------------------------------------------------------------

const WITHDRAWAL_STATUS_LABELS = {
  requested: "Requested",
  pending: "Pending",
  approved: "Approved",
  processing: "Processing",
  completed: "Completed",
  rejected: "Rejected",
  failed: "Failed",
};

const WITHDRAWAL_METHOD_LABELS = {
  ecocash: "EcoCash",
  bank: "Bank transfer",
  visa: "Visa",
  mastercard: "Mastercard",
};

let withdrawalState = { capabilities: null, balance: null, requests: [] };

async function refreshWithdrawals() {
  try {
    const caps = await getWithdrawalCapabilities({ timeoutMs: API_TIMEOUT_MS });
    const balance = await getWithdrawableBalance({ timeoutMs: API_TIMEOUT_MS });
    const list = await getWithdrawalRequests({ timeoutMs: API_TIMEOUT_MS });
    withdrawalState = {
      capabilities: caps,
      balance: balance,
      requests: Array.isArray(list?.requests) ? list.requests : [],
    };
    applyWithdrawalCapabilityState(caps);
    applyWithdrawalBalance(balance);
    renderWithdrawalRequests(withdrawalState.requests);
  } catch {
    // Signed out or offline: keep the static honest "coming soon" copy.
  }
}

function applyWithdrawalCapabilityState(caps) {
  const methods = caps?.methods || {};
  for (const [method, info] of Object.entries(methods)) {
    const label = WITHDRAWAL_METHOD_LABELS[method] || method;
    const state = document.getElementById(`withdrawal-${method}-capability-state`) ||
      document.getElementById(`${method}-method-state`);
    if (state) state.textContent = info?.enabled ? "Available" : "Coming soon";
  }
}

function applyWithdrawalBalance(balance) {
  if (!balance) return;
  setStatusNode("withdrawal-broker-balance", formatCents(balance.balance_cents, balance.currency));
  setStatusNode("withdrawal-equity", formatCents(balance.equity_cents, balance.currency));
  setStatusNode("withdrawal-reserved", formatCents(balance.reserved_cents, balance.currency));
  setStatusNode("withdrawal-available", formatCents(balance.withdrawable_cents, balance.currency));
  const note = document.getElementById("withdrawal-balance-note");
  if (note) {
    note.textContent = balance.verified
      ? "Withdrawable funds derive only from the verified broker settled balance minus reserved requests."
      : "No verified real broker account is connected. Withdrawable balance is 0.";
  }
  const methodSelect = document.getElementById("withdrawal-method");
  if (methodSelect && (balance.destinations || []).length) {
    for (const destination of balance.destinations) {
      if (!Array.from(methodSelect.options).some((option) => option.value === destination.method)) {
        const option = document.createElement("option");
        option.value = destination.method;
        option.textContent = WITHDRAWAL_METHOD_LABELS[destination.method] || destination.method;
        methodSelect.append(option);
      }
    }
  }
  const destinationSelect = document.getElementById("withdrawal-destination");
  if (destinationSelect) {
    destinationSelect.replaceChildren();
    for (const destination of balance.destinations || []) {
      const option = document.createElement("option");
      option.value = destination.method;
      option.textContent = destination.destination_masked;
      destinationSelect.append(option);
    }
  }
}

function formatCents(cents, currency) {
  const value = Number(cents || 0);
  const amount = Number.isFinite(value) ? (value / 100).toFixed(2) : "0.00";
  return currency ? `${currency} ${amount}` : amount;
}

async function submitWithdrawalRequest() {
  const form = document.getElementById("withdrawal-request-form");
  if (!form || form.dataset.bound === "true") return;
  form.dataset.bound = "true";
  const payload = {
    method: document.getElementById("withdrawal-method")?.value,
    amount_cents: Number(document.getElementById("withdrawal-amount")?.value || 0),
    client_request_id: `wd-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`,
  };
  setStatusNode("withdrawal-feedback", "Working…");
  try {
    await createWithdrawalRequest(payload, { timeoutMs: API_TIMEOUT_MS });
    setStatusNode("withdrawal-feedback", `${payload.method} withdrawal requested. It is pending provider approval and no payout was sent.`);
    await refreshWithdrawals();
  } catch (error) {
    setStatusNode("withdrawal-feedback", `${error?.message || "The withdrawal request failed."} No payout was sent.`);
  }
}

function renderWithdrawalRequests(requests) {
  const container = document.getElementById("withdrawal-requests");
  if (!container) return;
  container.replaceChildren();
  if (!requests || !requests.length) {
    const note = document.createElement("p");
    note.className = "muted fine-print";
    note.textContent = "No withdrawal requests yet. Withdrawals are available only against a verified broker balance and a verified destination.";
    container.append(note);
    return;
  }
  for (const request of requests) {
    const row = document.createElement("div");
    row.className = "ecocash-transaction-row";
    const reference = document.createElement("span");
    reference.className = "ecochattrader-placeholder";
    reference.className = "ecocash-transaction-reference";
    reference.textContent = String(request.request_id || "—");
    const label = WITHDRAWAL_STATUS_LABELS[request.status] || request.status;
    const detail = document.createElement("span");
    detail.textContent = [
      WITHDRAWAL_METHOD_LABELS[request.method] || request.method,
      request.amount_cents != null ? formatCents(request.amount_cents, request.currency || "") : "—",
      label,
      request.destination_masked || "—",
    ].join(" · ");
    const status = document.createElement("span");
    status.className = `payment-status payment-status-${String(request.status || "pending")}`;
    status.textContent = label;
    row.append(reference, detail, status);
    if (request.status === "completed" || request.status === "rejected" || request.status === "failed") {
      const auditButton = document.createElement("button");
      auditButton.type = "button";
      auditButton.className = "button button-ghost payment-action";
      auditButton.textContent = "Audit";
      auditButton.addEventListener("click", () => {
        void loadWithdrawalAudit(request.request_id);
      });
      row.append(auditButton);
    }
    container.append(row);
  }
}

async function loadWithdrawalAudit(requestId) {
  try {
    const audit = await getWithdrawalAudit(requestId, { timeoutMs: API_TIMEOUT_MS });
    const container = document.getElementById("withdrawal-requests");
    if (!container) return;
    const note = document.createElement("p");
    note.className = "muted fine-print";
    note.textContent = `Audit for ${requestId}: ` + audit.events.map((event) => `${event.from_status || "created"} → ${event.to_status} (${event.actor})`).join(", ");
    container.append(note);
  } catch (error) {
    // Audit failures stay silent; the request list remains honest.
  }
}

function bindWithdrawals() {
  const form = document.getElementById("withdrawal-request-form");
  if (form && form.dataset.bound !== "true") {
    form.dataset.bound = "true";
    document.getElementById("withdrawal-submit")?.addEventListener("click", () => void submitWithdrawalRequest());
  }
}

// ---------------------------------------------------------------------------
// Automated MetaTrader 5 trading panel. Hosted deployments honestly report
// unavailable; only a locally running terminal via the official Python
// package can verify account, quotes, symbols, settings, cycles and history.
// ---------------------------------------------------------------------------

let mt5ActivePreview = null;
let mt5Intents = [];
let mt5EmergencyStop = false;
let mt5PreviewBusy = false;
let mt5PreviewTimer = null;

const MT5_SETTING_DEFAULTS = {
  mode: "demo",
  symbol: "EURUSD",
  timeframe: "15m",
  risk_percent: 1,
  max_daily_loss_percent: 3,
  max_open_positions: 3,
  max_drawdown_percent: 10,
  min_rr: 1.2,
  sl_atr_multiplier: 1.5,
  tp_atr_multiplier: 1.5,
  max_lot: 0.1,
  magic: "mt5-automation",
  expected_login: "",
  expected_server: "",
  emergency_stop: false,
  auto_enabled: false,
};

function formatBrokerValue(value, currency = "") {
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  const text = number.toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  return currency ? `${text} ${currency}` : text;
}

function formatBrokerPrice(value, digits = null) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  const hasDigits = Number.isInteger(digits) && digits >= 0 && digits <= 8;
  return number.toLocaleString(undefined, {
    minimumFractionDigits: hasDigits ? digits : 2,
    maximumFractionDigits: hasDigits ? digits : 5,
  });
}

function applyMt5Status(status) {
  if (!status) return;
  const connected = status.connection === "connected";
  const account = connected && status.account ? status.account : null;
  const agent = status.agent || null;
  const performance = connected && status.performance ? status.performance : null;
  const positions = connected && Array.isArray(status.open_positions) ? status.open_positions : [];
  const currency = account?.currency || "";

  setStatusNode("mt5-mode-state", String(status.settings?.mode || "DEMO").toUpperCase());
  setStatusNode("mt5-account-state", account ? "Verified" : "Not verified");
  setStatusNode("mt5-live-state", status.settings?.live_authorized ? "Authorized" : "Not authorized");
  setStatusNode("mt5-executions-count", String(status.execution_count ?? 0));
  setStatusNode("mt5-agent-state", agent
    ? (agent.connected ? "Connected" : (agent.configured ? "Awaiting agent" : "Not configured"))
    : (connected ? "Local terminal" : "Not connected"));
  setStatusNode(
    "mt5-identity-state",
    account ? `${account.login} · ${account.server}` : "—"
  );
  setStatusNode(
    "mt5-type-state",
    account ? String(account.trade_mode || "").toUpperCase() : "Not verified"
  );
  setStatusNode("mt5-balance-state", account ? formatBrokerValue(account.balance, currency) : "—");
  setStatusNode("mt5-equity-state", account ? formatBrokerValue(account.equity, currency) : "—");
  setStatusNode("mt5-margin-state", account ? formatBrokerValue(account.free_margin, currency) : "—");
  setStatusNode("mt5-positions-state", String(positions.length));
  setStatusNode("mt5-signals-count", "0");
  setStatusNode(
    "mt5-realized-pnl",
    performance ? formatBrokerValue(performance.net_realized_profit, performance.currency || currency) : "—"
  );
  const unrealized = positions.reduce(
    (total, position) => total + Number(position.profit || 0) + Number(position.swap || 0),
    0
  );
  setStatusNode("mt5-unrealized-pnl", positions.length ? formatBrokerValue(unrealized, currency) : "—");
  mt5EmergencyStop = Boolean(status.settings?.emergency_stop);
  setStatusNode("mt5-stop-state", mt5EmergencyStop ? "ACTIVE" : "Off");

  const badge = document.getElementById("mt5-connection-badge");
  if (badge) {
    badge.textContent = connected ? "Connected" : "Unavailable";
    badge.classList.toggle("payments-coming-soon-badge", !connected);
  }
  const detail = document.getElementById("mt5-status-detail");
  if (detail) {
    const agentLine = agent
      ? `Local agent: ${agent.connected ? "connected" : "not connected"}${agent.last_seen_at ? ` (last heartbeat ${agent.last_seen_at})` : ""}`
      : "";
    const identityLine = account
      ? `Broker ${account.login} · ${account.server} · ${String(account.trade_mode).toUpperCase()}`
      : "";
    detail.textContent = [
      status.detail ||
        (connected
          ? "Verified against the locally running MetaTrader 5 terminal."
          : "No verified local MetaTrader 5 terminal."),
      agentLine,
      identityLine,
      performance?.note || "",
    ].filter(Boolean).join(" ");
  }
  renderMt5OpenPositions(positions, currency);

  const symbol = document.getElementById("mt5-symbol");
  if (symbol && status.settings?.symbol && document.activeElement !== symbol) {
    symbol.value = status.settings.symbol;
  }
  const timeframe = document.getElementById("mt5-timeframe");
  if (timeframe && status.settings?.timeframe && document.activeElement !== timeframe) {
    timeframe.value = status.settings.timeframe;
  }
  const risks = [
    ["mt5-risk-percent", status.settings?.risk_percent],
    ["mt5-max-daily-loss", status.settings?.max_daily_loss_percent],
    ["mt5-max-positions", status.settings?.max_open_positions],
    ["mt5-max-drawdown", status.settings?.max_drawdown_percent],
  ];
  for (const [id, value] of risks) {
    const input = document.getElementById(id);
    if (input && value !== undefined && value !== null && document.activeElement !== input) {
      input.value = String(value);
    }
  }
  if (Array.isArray(status.order_intents)) {
    applyMt5Previews(status.active_preview || null, status.order_intents);
  }
}

function setMt5PreviewFeedback(text) {
  setStatusNode("mt5-preview-feedback", text || "");
}

function applyMt5Previews(activePreview, intents) {
  mt5Intents = Array.isArray(intents) ? intents : [];
  mt5ActivePreview = activePreview && activePreview.status === "previewed" ? activePreview : null;
  renderMt5Preview(mt5ActivePreview);
  renderMt5Intents(mt5Intents);
  syncMt5PreviewControls();
}

function mt5PreviewFactRows(preview) {
  const account = preview.account || {};
  const check = preview.order_check || {};
  const currency = preview.risk_currency || account.currency || "";
  return [
    ["Intent / client order ID", `${preview.intent_id || "—"} · ${preview.client_order_id || "—"}`],
    ["Instrument / timeframe", `${preview.symbol || "—"} · ${preview.timeframe || "—"}`],
    ["Direction / entry type", `${String(preview.side || preview.direction || "—").toUpperCase()} · ${preview.entry_type || "market"}`],
    ["Broker bid / ask", `${formatBrokerPrice(preview.bid)} / ${formatBrokerPrice(preview.ask)}`],
    ["Volume / entry price", `${preview.volume ?? "—"} lots · ${formatBrokerPrice(preview.entry_price)}`],
    ["Stop loss / take profit", `${formatBrokerPrice(preview.stop_loss)} / ${formatBrokerPrice(preview.take_profit)}`],
    ["DEMO maximum risk cap", `${formatBrokerValue(preview.risk_cap_usd ?? 10, "USD")} per order (server-enforced)`],
    ["Estimated risk / capped budget", `${formatBrokerValue(preview.risk_amount, currency)} / ${formatBrokerValue(preview.target_risk_budget, currency)}`],
    ["Strategy reason", preview.reason || "—"],
    ["Verified broker account", `${account.login ?? preview.broker_login ?? "—"} · ${account.server ?? preview.broker_server ?? "—"} · ${preview.mode_label || String(account.trade_mode || "").toUpperCase()} (code ${preview.account_trade_mode_code ?? "—"})`],
    ["Margin / broker check", `${formatBrokerValue(preview.margin_estimate, currency)} · order_check ${check.available === true ? "passed" : "unavailable"}`],
    ["Completed candle (UTC)", preview.candle_close_time_utc || "—"],
  ];
}

function renderMt5Preview(preview) {
  const panel = document.getElementById("mt5-preview-panel");
  const facts = document.getElementById("mt5-preview-facts");
  const warning = document.getElementById("mt5-preview-algo-warning");
  const phrase = document.getElementById("mt5-confirm-phrase");
  if (!panel || !facts) return;
  facts.replaceChildren();
  if (!preview || preview.status !== "previewed") {
    panel.hidden = true;
    if (warning) warning.hidden = true;
    if (phrase) phrase.value = "";
    return;
  }
  panel.hidden = false;
  for (const [label, value] of mt5PreviewFactRows(preview)) {
    addConnectionFact(facts, label, value);
  }
  const algoOff = preview.algo_trading_enabled === false;
  if (warning) {
    warning.hidden = !algoOff && !preview.algo_trading_warning;
    warning.textContent = algoOff
      ? `WARNING: Algo Trading is OFF in the MT5 terminal. ${preview.algo_trading_warning || "Enable Algo Trading in the terminal toolbar before confirming; the broker will reject order_send otherwise. No order has been sent."}`
      : String(preview.algo_trading_warning || "");
  }
}

function renderMt5Intents(intents) {
  const container = document.getElementById("mt5-order-intents");
  if (!container) return;
  container.replaceChildren();
  const items = Array.isArray(intents) ? intents : [];
  if (!items.length) {
    container.append(make("p", "muted fine-print", "No prepared DEMO order intents yet."));
    return;
  }
  for (const intent of items) {
    const row = make("div", "ecocash-transaction-row");
    const reference = make(
      "span",
      "ecocash-transaction-reference",
      `${String(intent.status || "—").toUpperCase()} ${intent.intent_id || "—"}`
    );
    const detail = make(
      "span",
      "",
      [
        `${intent.symbol || "—"} ${String(intent.side || "").toUpperCase()} ${intent.volume ?? "—"}`,
        `SL ${formatBrokerPrice(intent.stop_loss)}`,
        `TP ${formatBrokerPrice(intent.take_profit)}`,
        `Deal #${intent.deal_ticket || "—"}`,
        `Order #${intent.order_ticket || "—"}`,
        `Position #${intent.position_ticket || "—"}`,
        intent.broker_confirmed ? "broker-confirmed" : "not broker-confirmed",
        intent.sl_tp_verified === true ? "SL/TP verified" : intent.sl_tp_verified === false ? "SL/TP mismatch" : "",
        intent.error_code ? `${intent.error_code}: ${intent.error_message || ""}` : "",
      ].filter(Boolean).join(" · ")
    );
    row.append(reference, detail);
    container.append(row);
  }
  const uncertain = items.find((item) => canReconcileMt5Intent(item));
  const reconcile = document.getElementById("mt5-reconcile-order");
  if (reconcile) reconcile.hidden = !uncertain;
}

function syncMt5PreviewControls() {
  const button = document.getElementById("mt5-confirm-order");
  const expiry = document.getElementById("mt5-preview-expiry");
  const phrase = document.getElementById("mt5-confirm-phrase");
  const seconds = mt5ActivePreview ? previewSecondsRemaining(mt5ActivePreview) : 0;
  const phraseText = phrase ? phrase.value : "";
  const eligible = canConfirmMt5Preview(
    mt5ActivePreview, phraseText, mt5EmergencyStop
  ) && !mt5PreviewBusy;
  if (button) button.disabled = !eligible;
  if (expiry) {
    if (!mt5ActivePreview) {
      expiry.textContent = "";
    } else if (seconds <= 0) {
      expiry.textContent = "This preview has expired. Prepare a new preview to continue.";
    } else {
      expiry.textContent = `Preview valid for ${seconds}s. Type CONFIRM DEMO ORDER to submit one DEMO order.`;
    }
  }
  if (mt5ActivePreview && seconds > 0 && !mt5PreviewTimer) {
    mt5PreviewTimer = setInterval(syncMt5PreviewControls, 1000);
  } else if ((!mt5ActivePreview || seconds <= 0) && mt5PreviewTimer) {
    clearInterval(mt5PreviewTimer);
    mt5PreviewTimer = null;
  }
}

async function refreshMt5Previews() {
  try {
    const payload = await getMt5Previews();
    applyMt5Previews(payload?.active_preview || null, payload?.intents || []);
  } catch {
    // Signed-out or offline panels leave the last verified preview untouched.
  }
}

async function prepareMt5PreviewAction() {
  if (mt5PreviewBusy) return;
  mt5PreviewBusy = true;
  syncMt5PreviewControls();
  setMt5PreviewFeedback("Reading verified broker quote and preparing a read-only DEMO preview…");
  try {
    const payload = await prepareMt5DemoPreview({
      symbol: document.getElementById("mt5-symbol")?.value || undefined,
      timeframe: document.getElementById("mt5-timeframe")?.value || undefined,
    });
    if (payload?.status === "blocked") {
      mt5ActivePreview = null;
      renderMt5Preview(null);
      setMt5PreviewFeedback(
        `No order preview prepared (${payload.code || payload.reason || "blocked"}): ${payload.detail || "No eligible strategy signal or risk gate failed."}`
      );
      await refreshMt5Previews();
      return;
    }
    if (payload?.status !== "previewed") {
      setMt5PreviewFeedback("The terminal did not return a confirmable DEMO preview. No order was sent.");
      return;
    }
    mt5ActivePreview = payload;
    renderMt5Preview(payload);
    const phrase = document.getElementById("mt5-confirm-phrase");
    if (phrase) phrase.value = "";
    setMt5PreviewFeedback(
      "Preview ready. No order has been sent. Review the exact terms and type CONFIRM DEMO ORDER to authorize one DEMO order."
    );
    await refreshMt5Previews();
    phrase?.focus();
  } catch (error) {
    setMt5PreviewFeedback(
      `${error?.payload?.detail?.message || error?.message || "Preview preparation failed."} No order was sent.`
    );
    await refreshMt5Previews();
  } finally {
    mt5PreviewBusy = false;
    syncMt5PreviewControls();
  }
}

async function confirmMt5PreviewAction() {
  if (mt5PreviewBusy || !mt5ActivePreview) return;
  const phrase = String(document.getElementById("mt5-confirm-phrase")?.value || "");
  if (!canConfirmMt5Preview(mt5ActivePreview, phrase, mt5EmergencyStop)) {
    setMt5PreviewFeedback("Type the exact phrase CONFIRM DEMO ORDER to authorize this DEMO preview.");
    syncMt5PreviewControls();
    return;
  }
  mt5PreviewBusy = true;
  syncMt5PreviewControls();
  setMt5PreviewFeedback("Submitting one confirmed DEMO order to the verified local terminal…");
  try {
    const result = await confirmMt5DemoOrder({
      intent_id: mt5ActivePreview.intent_id,
      confirmation_phrase: phrase.trim(),
      confirmation_token: mt5ActivePreview.confirmation_token,
      preview_hash: mt5ActivePreview.preview_hash,
    });
    await refreshMt5Previews();
    await refreshMt5();
    if (result?.status === "executed" || result?.status === "partial") {
      setMt5PreviewFeedback(
        `Broker-confirmed DEMO ${result.status} deal #${result.deal_ticket || "—"} recorded in Chattrader · SL ${formatBrokerValue(result.stop_loss)} · TP ${formatBrokerValue(result.take_profit)} · SL/TP ${result.sl_tp_verified ? "verified" : "not verified"}.`
      );
    } else if (result?.status === "uncertain") {
      setMt5PreviewFeedback(
        `Outcome uncertain (${result.error_code || "unconfirmed_order"}): checked read-only and never resent. Inspect MT5, then use Reconcile uncertain order.`
      );
    } else {
      setMt5PreviewFeedback(
        `Order was not confirmed (${result?.error_code || result?.status || "failed"}): ${result?.error_message || "No broker deal was recorded."}`
      );
    }
  } catch (error) {
    setMt5PreviewFeedback(
      `${error?.payload?.detail?.message || error?.message || "Confirmation failed."} Check MT5 before retrying; no automatic resubmission.`
    );
    await refreshMt5Previews();
  } finally {
    mt5PreviewBusy = false;
    syncMt5PreviewControls();
  }
}

async function reconcileMt5PreviewAction() {
  if (mt5PreviewBusy) return;
  const uncertain = mt5Intents.find((item) => canReconcileMt5Intent(item));
  if (!uncertain) return;
  mt5PreviewBusy = true;
  syncMt5PreviewControls();
  setMt5PreviewFeedback("Checking the broker read-only for an existing deal (no order is resent)…");
  try {
    const result = await reconcileMt5DemoOrder({ intent_id: uncertain.intent_id });
    await refreshMt5Previews();
    await refreshMt5();
    if (result?.status === "executed" || result?.status === "partial") {
      setMt5PreviewFeedback(
        `Reconciliation found broker-confirmed DEMO deal #${result.deal_ticket || "—"} and recorded it in Chattrader.`
      );
    } else {
      setMt5PreviewFeedback(
        `Reconciliation found no confirmed broker deal (${result?.status || "uncertain"}). No order was resent.`
      );
    }
  } catch (error) {
    setMt5PreviewFeedback(
      `${error?.payload?.detail?.message || error?.message || "Reconciliation failed."} No order was resent.`
    );
  } finally {
    mt5PreviewBusy = false;
    syncMt5PreviewControls();
  }
}

function renderMt5OpenPositions(positions, currency = "") {
  const container = document.getElementById("mt5-open-positions");
  if (!container) return;
  container.replaceChildren();
  if (!positions.length) {
    const note = document.createElement("p");
    note.className = "muted fine-print";
    note.textContent = "No verified broker positions.";
    container.append(note);
    return;
  }
  for (const position of positions) {
    const row = document.createElement("div");
    row.className = "ecocash-transaction-row";
    const reference = document.createElement("span");
    reference.className = "ecocash-transaction-reference";
    reference.textContent = `${position.symbol || "—"} ${String(position.type ?? "—")} #${position.ticket || "—"}`;
    const detail = document.createElement("span");
    const pnl = Number(position.profit || 0) + Number(position.swap || 0);
    detail.textContent = [
      `Volume ${position.volume ?? "—"}`,
      `Open ${formatBrokerValue(position.price_open, currency)}`,
      `SL ${formatBrokerValue(position.sl, currency)}`,
      `TP ${formatBrokerValue(position.tp, currency)}`,
      `Broker P/L ${formatBrokerValue(pnl, currency)}`,
    ].join(" · ");
    row.append(reference, detail);
    container.append(row);
  }
}

function renderMt5History(history) {
  const container = document.getElementById("mt5-history");
  if (!container) return;
  container.replaceChildren();
  const signals = Array.isArray(history?.signals) ? history.signals : [];
  const executions = Array.isArray(history?.executions) ? history.executions : [];
  if (!signals.length && !executions.length) {
    const note = document.createElement("p");
    note.className = "muted fine-print";
    note.textContent = "No completed-candle signals or executions recorded yet.";
    container.append(note);
    return;
  }
  for (const signal of signals) {
    const row = document.createElement("div");
    row.className = "ecocash-transaction-row";
    const reference = document.createElement("span");
    reference.className = "ecocash-transaction-reference";
    reference.textContent = `SIGNAL ${String(signal.signal_key || "—")}`;
    const indicators = signal.indicators || {};
    const values = [
      ["EMA9", "ema_fast"],
      ["EMA21", "ema_slow"],
      ["RSI14", "rsi"],
      ["ATR14", "atr"],
    ].map(([label, key]) => `${label} ${indicators[key] ?? "—"}`).join(" · ");
    const detail = document.createElement("span");
    detail.textContent = `${signal.direction || "—"} ${signal.symbol || ""} ${signal.timeframe || ""} · ${signal.reason || "Signal"} · ${values}`;
    row.append(reference, detail);
    container.append(row);
  }
  for (const execution of executions) {
    const row = document.createElement("div");
    row.className = "ecocash-transaction-row";
    const reference = document.createElement("span");
    reference.className = "ecocash-transaction-reference";
    reference.textContent = `BROKER DEAL #${execution.deal_ticket || "—"}`;
    const detail = document.createElement("span");
    detail.textContent = [
      `${execution.symbol || "—"} ${execution.side || ""} ${execution.volume ?? "—"}`,
      `Entry ${formatBrokerValue(execution.price)}`,
      `SL ${formatBrokerValue(execution.sl)}`,
      `TP ${formatBrokerValue(execution.tp)}`,
      `Order #${execution.order_ticket || "—"}`,
      `${execution.broker_login || ""}@${execution.broker_server || ""}`.trim(),
    ].join(" · ");
    row.append(reference, detail);
    container.append(row);
  }
}

async function refreshMt5() {
  try {
    const status = await getMt5TradingStatus();
    applyMt5Status(status);
    const history = await getMt5TradingHistory(50);
    renderMt5History(history);
    setStatusNode("mt5-signals-count", String(Array.isArray(history?.signals) ? history.signals.length : 0));
    await refreshMt5Previews();
  } catch {
    // Hosted deployments honestly report unavailable.
  }
}

function bindMt5Controls() {
  const save = document.getElementById("mt5-save-settings");
  if (save && save.dataset.bound !== "true") {
    save.dataset.bound = "true";
    save.addEventListener("click", () => void updateMt5Settings());
  }
  const cycle = document.getElementById("mt5-run-cycle");
  if (cycle && cycle.dataset.bound !== "true") {
    cycle.dataset.bound = "true";
    cycle.addEventListener("click", () => void runMt5CycleAction());
  }
  for (const id of ["mt5-symbol", "mt5-risk-percent", "mt5-max-daily-loss", "mt5-max-positions", "mt5-max-drawdown"]) {
    const input = document.getElementById(id);
    if (input && input.dataset.bound !== "true") {
      input.dataset.bound = "true";
      input.addEventListener("change", () => void updateMt5Settings());
    }
  }
  for (const id of ["mt5-timeframe"]) {
    const select = document.getElementById(id);
    if (select && select.dataset.bound !== "true") {
      select.dataset.bound = "true";
      select.addEventListener("change", () => void updateMt5Settings());
    }
  }
  const reconnect = document.getElementById("mt5-reconnect");
  if (reconnect && reconnect.dataset.bound !== "true") {
    reconnect.dataset.bound = "true";
    reconnect.addEventListener("click", () => void reconnectMt5());
  }
  const stop = document.getElementById("mt5-emergency-stop");
  if (stop && stop.dataset.bound !== "true") {
    stop.dataset.bound = "true";
    stop.addEventListener("click", () => void emergencyStopMt5());
  }
  const authorize = document.getElementById("mt5-authorize-live");
  if (authorize && authorize.dataset.bound !== "true") {
    authorize.dataset.bound = "true";
    authorize.addEventListener("click", () => void authorizeMt5LiveAction());
  }
  const prepare = document.getElementById("mt5-prepare-preview");
  if (prepare && prepare.dataset.bound !== "true") {
    prepare.dataset.bound = "true";
    prepare.addEventListener("click", () => void prepareMt5PreviewAction());
  }
  const confirm = document.getElementById("mt5-confirm-order");
  if (confirm && confirm.dataset.bound !== "true") {
    confirm.dataset.bound = "true";
    confirm.addEventListener("click", () => void confirmMt5PreviewAction());
  }
  const reconcile = document.getElementById("mt5-reconcile-order");
  if (reconcile && reconcile.dataset.bound !== "true") {
    reconcile.dataset.bound = "true";
    reconcile.addEventListener("click", () => void reconcileMt5PreviewAction());
  }
  const phrase = document.getElementById("mt5-confirm-phrase");
  if (phrase && phrase.dataset.bound !== "true") {
    phrase.dataset.bound = "true";
    phrase.addEventListener("input", syncMt5PreviewControls);
  }
}

async function updateMt5Settings() {
  const status = await getMt5TradingStatus();
  const defaults = status?.settings || MT5_SETTING_DEFAULTS;
  const payload = {
    symbol: document.getElementById("mt5-symbol")?.value || defaults.symbol,
    timeframe: document.getElementById("mt5-timeframe")?.value || defaults.timeframe,
    risk_percent: Number(document.getElementById("mt5-risk-percent")?.value ?? defaults.risk_percent),
    max_daily_loss_percent: Number(document.getElementById("mt5-max-daily-loss")?.value ?? defaults.max_daily_loss_percent),
    max_open_positions: Number(document.getElementById("mt5-max-positions")?.value ?? defaults.max_open_positions),
    max_drawdown_percent: Number(document.getElementById("mt5-max-drawdown")?.value ?? defaults.max_drawdown_percent),
  };
  setStatusNode("mt5-feedback", "Saving MT5 settings…");
  try {
    await updateMt5TradingSettings(payload);
    setStatusNode("mt5-feedback", "MT5 settings saved. Demo mode never sends real orders.");
    await refreshMt5();
  } catch (error) {
    setStatusNode("mt5-feedback", `${error?.message || "The settings were not saved."} No orders were placed.`);
  }
}

async function runMt5CycleAction() {
  setStatusNode("mt5-feedback", "Running one trading cycle…");
  try {
    const result = await runMt5TradingCycle();
    const message = `Cycle finished: ${result?.status || "confirmation_required"}.`;
    setStatusNode("mt5-feedback", `${message} Orders require a prepared DEMO preview and explicit confirmation.`);
    await refreshMt5();
  } catch (error) {
    setStatusNode("mt5-feedback", `${error?.message || "The cycle failed."} No order was placed.`);
  }
}

async function reconnectMt5() {
  setStatusNode("mt5-feedback", "Reconnecting the local terminal…");
  try {
    const status = await reconnectMt5Trading();
    applyMt5Status(status);
    setStatusNode("mt5-feedback", status?.connection === "connected" ? "Terminal reconnected and verified." : "Reconnect completed; terminal is not verified.");
    await refreshMt5();
  } catch (error) {
    setStatusNode("mt5-feedback", `${error?.message || "The reconnect failed."}`);
  }
}

async function emergencyStopMt5() {
  try {
    await emergencyStopMt5Trading();
    setStatusNode("mt5-feedback", "Emergency stop active. Trading halted immediately.");
    await refreshMt5();
  } catch (error) {
    setStatusNode("mt5-feedback", `${error?.message || "The emergency stop failed."}`);
  }
}

async function authorizeMt5LiveAction() {
  const login = Number(document.getElementById("mt5-authorize-login")?.value || 0);
  const server = document.getElementById("mt5-authorize-server")?.value || "";
  const confirmation_text = document.getElementById("mt5-authorize-text")?.value || "";
  setStatusNode("mt5-feedback", "Verifying explicit LIVE authorization…");
  try {
    await authorizeMt5LiveTrading({ login, server, confirmation_text });
    setStatusNode("mt5-feedback", "LIVE account authorized for the exact verified broker login and server.");
    await refreshMt5();
  } catch (error) {
    setStatusNode("mt5-feedback", `${error?.message || "LIVE authorization was refused."} DEMO mode remains active.`);
  }
}

function repaintAccountSection(feedbackText = "") {
  if (!currentAccountPlatformId) return;
  const platform = PLATFORMS.find((item) => item.id === currentAccountPlatformId);
  if (!platform) return;
  const existing = document.getElementById(accountSectionId(platform));
  if (!existing) return;
  existing.replaceWith(renderAccountConnectionSection(platform));
  if (feedbackText) setAccountFeedback(platform, feedbackText);
}

function accountConnectionRow(connection, { compact = false } = {}) {
  const platform = PLATFORMS.find((item) => item.id === connection.provider_id);
  const row = make("div", "account-connection-row");
  const identity = make("div", "account-connection-identity");
  identity.append(
    make(
      "strong",
      "",
      `${platform?.name || connection.provider_id} · ${connection.masked_identifier || "••••"}`
    ),
    make(
      "span",
      "muted fine-print",
      `${connection.display_name || ""}${connection.display_name ? " · " : ""}${accountTypeLabel(connection.account_type, connection.provider_id)}${connection.currency ? ` · ${connection.currency}` : ""}${connection.is_active ? " · Active" : ""}`
    )
  );
  row.append(identity);

  const badge = make(
    "span",
    `connection-status-badge ${connection.is_active ? "connection-status-connected" : "connection-status-not-tested"}`,
    connection.is_active ? "Connected (verified)" : "Recognized (inactive)"
  );
  row.append(badge);

  const actions = make("div", "account-connection-actions");
  if (!connection.is_active) {
    const activate = make("button", "button button-ghost account-connection-action", "Make active");
    activate.type = "button";
    activate.disabled = accountBusyConnections.has(connection.id);
    activate.addEventListener("click", () => runAccountActivate(connection));
    actions.append(activate);
  }
  const disconnect = make(
    "button",
    "button button-ghost account-connection-action",
    "Disconnect"
  );
  disconnect.type = "button";
  disconnect.disabled = accountBusyConnections.has(connection.id);
  disconnect.addEventListener("click", () => runAccountDisconnect(connection));
  actions.append(disconnect);
  if (!compact && platform) {
    const details = make("button", "button button-ghost account-connection-action", "Details");
    details.type = "button";
    details.addEventListener("click", () => openDetails(platform.id));
    actions.append(details);
  }
  row.append(actions);
  return row;
}

async function runAccountDisconnect(connection) {
  if (accountBusyConnections.has(connection.id)) return;
  accountBusyConnections.add(connection.id);
  repaintAccountSection();
  paintAccountSummary();
  let message = "";
  try {
    const payload = await disconnectProviderAccount(connection.id);
    applyAccountPayload(payload);
    message = `${connection.masked_identifier} disconnected.`;
    paintAccountSummary();
    refreshProviderAccountHint();
  } catch (error) {
    if (error?.status !== 401) message = accountErrorMessage(error); // 401: auth gate handles it
  } finally {
    accountBusyConnections.delete(connection.id);
    paintAccountSummary();
    setAccountSummaryFeedback(message);
    repaintAccountSection(message);
  }
}

async function runAccountActivate(connection) {
  if (accountBusyConnections.has(connection.id)) return;
  accountBusyConnections.add(connection.id);
  let message = "";
  try {
    const payload = await activateProviderAccount(connection.id);
    applyAccountPayload(payload);
    message = `${connection.masked_identifier} is now the active ${PLATFORMS.find((item) => item.id === connection.provider_id)?.name || "provider"} account.`;
    paintAccountSummary();
    refreshProviderAccountHint();
  } catch (error) {
    if (error?.status !== 401) message = accountErrorMessage(error);
  } finally {
    accountBusyConnections.delete(connection.id);
    paintAccountSummary();
    setAccountSummaryFeedback(message);
    repaintAccountSection(message);
  }
}

async function runAccountConnect(platform, payload) {
  if (accountBusyProviders.has(platform.id)) return;
  accountBusyProviders.add(platform.id);
  const button = document.getElementById(`${statusPrefix(platform)}-account-connect-button`);
  if (button) {
    button.disabled = true;
    button.textContent = "Verifying…";
  }
  setAccountFeedback(platform, "Verifying with the provider (read-only)…");
  let message = "";
  try {
    const result = await connectProviderAccount(platform.id, payload);
    await refreshAccountConnections("");
    const symbols = Array.isArray(result?.symbols) ? result.symbols.length : 0;
    const recognized = result?.connection?.masked_identifier || "Account";
    message = `${recognized} recognized.${symbols ? ` ${symbols} symbol${symbols === 1 ? "" : "s"} available from this provider/terminal.` : ""} ${result?.detail || ""}`.trim();
    paintAccountSummary();
    refreshProviderAccountHint();
  } catch (error) {
    if (error?.status !== 401) message = accountErrorMessage(error); // 401: auth gate handles it
  } finally {
    accountBusyProviders.delete(platform.id);
    repaintAccountSection(message);
  }
}

function secretField(platform, suffix, labelText, placeholder, onSubmit) {
  const fieldId = `${statusPrefix(platform)}-account-${suffix}`;
  const label = make("label", "account-secret-field");
  label.append(make("span", "", labelText));
  const input = make("input", "account-secret-input");
  input.id = fieldId;
  input.type = "password";
  input.autocomplete = "off";
  input.spellcheck = false;
  input.placeholder = placeholder;
  input.setAttribute("aria-label", labelText);
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      onSubmit();
    }
  });
  label.append(input);
  return { label, input };
}

function renderAccountConnectionSection(platform) {
  const prefix = statusPrefix(platform);
  const capability = accountCapabilityFor(platform);
  const supported = Boolean(capability.account_connection_supported);
  const connections = accountConnections.filter((item) => item.provider_id === platform.id);
  const activeConnection = connections.find((item) => item.is_active) || null;

  const sectionEl = make("section", "detail-section connection-status-section account-connection-section");
  sectionEl.id = accountSectionId(platform);
  sectionEl.append(make("h3", "", "Existing account"));

  const statusLine = make("p", "account-connection-status", "");
  if (!accountConnectionsLoaded && !accountConnectionsError) {
    statusLine.textContent = "Checking account-connection support…";
  } else if (accountConnectionsError) {
    statusLine.textContent =
      accountConnectionsError.status === 401
        ? "Sign in to connect an existing account. Public market data and preview need no account."
        : "Account connections could not be loaded from the backend right now.";
  } else if (activeConnection) {
    statusLine.textContent = `Connected account: ${activeConnection.masked_identifier} · ${activeConnection.display_name || platform.name} · ${accountTypeLabel(activeConnection.account_type, platform.id)}`;
  } else if (connections.length > 0) {
    statusLine.textContent = `${connections.length} recognized account${connections.length === 1 ? "" : "s"} saved (none active).`;
  } else if (supported) {
    statusLine.textContent = "No existing account connected yet.";
  } else {
    statusLine.textContent = "Account connection is not available for this provider.";
  }
  sectionEl.append(statusLine);

  if (connections.length > 0) {
    const list = make("div", "account-connection-list");
    connections.forEach((connection) => list.append(accountConnectionRow(connection, { compact: true })));
    sectionEl.append(list);
  }

  sectionEl.append(make("p", "fine-print", capability.detail || ACCOUNT_FALLBACK_DETAIL[platform.id] || ""));

  const feedback = make("p", "connection-feedback account-connection-feedback", "");
  feedback.id = accountFeedbackId(platform);
  feedback.setAttribute("role", "status");

  if (!supported) {
    sectionEl.append(
      make(
        "p",
        "fine-print account-connection-unavailable",
        "No connect action is offered for this provider — Chattrader will not pretend to connect an account it cannot verify."
      )
    );
    sectionEl.append(feedback);
    return sectionEl;
  }

  const busy = accountBusyProviders.has(platform.id);
  const button = make(
    "button",
    "button button-primary account-connect-button",
    connections.length > 0
      ? platform.id === "metatrader-5"
        ? "Re-check terminal account"
        : "Connect / re-verify account"
      : platform.id === "metatrader-5"
        ? "Recognize logged-in terminal account"
        : "Connect existing account"
  );
  button.type = "button";
  button.id = `${prefix}-account-connect-button`;
  button.disabled = busy || !accountConnectionsLoaded;
  if (busy) button.textContent = "Verifying…";

  if (platform.id === "metatrader-5") {
    const guidance = make("ul", "plain-list account-connection-guidance");
    [
      "Install MetaTrader 5 from your broker or MetaQuotes and start the terminal on this machine.",
      "Log in inside the terminal itself (File > Login to Trade Account) — never type your MT5 password into Chattrader.",
      "If the official MetaTrader5 Python package or a running logged-in terminal is missing, Chattrader reports that honestly instead of inventing an account.",
    ].forEach((item) => guidance.append(make("li", "", item)));
    sectionEl.append(guidance);
    button.addEventListener("click", () => runAccountConnect(platform, {}));
    sectionEl.append(button);
  } else if (platform.id === "deriv") {
    let tokenInput = null;
    const submit = () => {
      const value = tokenInput?.value || "";
      if (tokenInput) tokenInput.value = "";
      runAccountConnect(platform, { api_token: value });
    };
    const field = secretField(platform, "token", "Deriv API token (read-only scope)", "Read-only-scope API token", submit);
    tokenInput = field.input;
    sectionEl.append(field.label);
    sectionEl.append(
      make(
        "p",
        "fine-print",
        "Create the token in Deriv with the read-only scope only — no trading, payments or admin access. It is used once to authorize, then discarded; only a masked identity (•••• + last 4) is saved."
      )
    );
    button.addEventListener("click", submit);
    sectionEl.append(button);
  } else if (platform.id === "kraken") {
    let keyInput = null;
    let secretInput = null;
    const submit = () => {
      const apiKey = keyInput?.value || "";
      const apiSecret = secretInput?.value || "";
      if (keyInput) keyInput.value = "";
      if (secretInput) secretInput.value = "";
      runAccountConnect(platform, { api_key: apiKey, api_secret: apiSecret });
    };
    const keyField = secretField(platform, "api-key", "Kraken API key", "Read/query-only API key", submit);
    keyInput = keyField.input;
    const secretFieldNode = secretField(platform, "api-secret", "Kraken API secret", "API secret (used once, never stored)", submit);
    secretInput = secretFieldNode.input;
    sectionEl.append(keyField.label, secretFieldNode.label);
    sectionEl.append(
      make(
        "p",
        "fine-print",
        "Create the key with Query funds (read) permission only — no trading, funding or withdrawal permissions. Kraken verifies the signature once; balances are discarded in-process and never returned to this browser."
      )
    );
    button.addEventListener("click", submit);
    sectionEl.append(button);
  }

  sectionEl.append(feedback);
  return sectionEl;
}

function paintAccountSummary() {
  const summary = document.getElementById("account-connections-summary");
  if (!summary) return;
  summary.replaceChildren();

  if (!accountConnectionsLoaded && !accountConnectionsError) {
    summary.append(make("p", "muted", "Loading your connected accounts…"));
    return;
  }
  if (accountConnectionsError) {
    summary.append(
      make(
        "p",
        "muted",
        "Your connected accounts could not be loaded. Sign in and check your connection, then reopen Connections."
      )
    );
    return;
  }
  if (accountConnections.length === 0) {
    summary.append(
      make(
        "p",
        "muted",
        "No existing account is connected yet. Open MetaTrader 5, Deriv or Kraken in the directory below to recognize an account you already own — read-only recognition only; trading stays paper."
      )
    );
    return;
  }
  const list = make("div", "account-connection-list");
  [...accountConnections]
    .sort((a, b) => Number(b.is_active) - Number(a.is_active) || String(a.provider_id).localeCompare(String(b.provider_id)))
    .forEach((connection) => list.append(accountConnectionRow(connection)));
  summary.append(list);
}

function refreshProviderAccountHint(event) {
  const hint = document.getElementById("provider-account-hint");
  if (!hint) return;
  // Prefer the select that actually fired the change event: the dashboard
  // synchronizes provider-select programmatically (without firing its own
  // change event), so reading provider-select alone would be stale when the
  // Overview/Workspace selector is the one the user changed.
  const select = document.getElementById("provider-select");
  const providerId = event?.target?.value || select?.value || "deriv";
  const platform = PLATFORMS.find((item) => item.id === providerId);
  const providerName = platform?.name || "Selected provider";
  if (!accountConnectionsLoaded) {
    hint.textContent =
      "Public market data needs no login. Existing-account recognition (read-only) is available in Connections where supported.";
    return;
  }
  const connections = accountConnections.filter((item) => item.provider_id === providerId);
  const active = connections.find((item) => item.is_active);
  if (active) {
    hint.textContent = `${providerName} account recognized: ${active.masked_identifier} (${accountTypeLabel(active.account_type, providerId)}). Recognition is read-only; trading stays paper.`;
  } else if (connections.length > 0) {
    hint.textContent = `${providerName}: a recognized account is saved but not active. Manage it in Connections.`;
  } else if (providerId === "deriv" || providerId === "kraken") {
    hint.textContent = `Optional: connect an existing ${providerName} account read-only in Connections. No token is needed for public market data.`;
  } else if (providerId === "metatrader-5") {
    hint.textContent =
      "MetaTrader 5 market data comes from your local terminal. Recognize its logged-in account read-only in Connections.";
  } else {
    hint.textContent = "Public market data needs no account. Existing-account recognition is available in Connections where supported.";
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
    banner.append(make("p", "", "Connection status is shown only after a real public market-data request succeeds. Existing-account recognition below (where offered) is read-only, stores only a masked identity, and never enables trading, deposits or withdrawals. Delayed providers remain labelled as historical-only."));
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
  container.append(renderAccountConnectionSection(platform));
  if (platform.id === "deriv") container.append(renderDerivDemoTradingSection());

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
    workflow.append(make("p", "muted", "Charts and analysis request validated historical candles through the backend read-only provider chain. Deriv and Kraken can open one public tick stream for supported charts; Yahoo Finance supplies delayed historical snapshots only and never opens a tick stream. The default Deriv path keeps its Yahoo Finance or labelled demo fallback; an explicit Kraken selection never substitutes a different provider."));
    addList(workflow, [
      "Public read-only request for historical OHLC candles and optional public ticks only.",
      "Market data needs no brokerage password. Where account recognition is offered (MT5 local terminal, Deriv read-only token, Kraken read/query key), any secret is used once to verify and is never stored or shown again; MT5 passwords are never asked for.",
      "Where a provider documents live ticks, they are validated, deduplicated, bounded per browser socket and closed when the chart view exits.",
      "Yahoo Finance has no live ticks, no credentials and no orders; its delayed candles stay labelled as historical snapshots.",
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

// ─────────────────────────────────────────────────────────────────────────────
// Deriv DEMO automated trading controls (official REST/OTP + demo WebSocket).
// Real-money accounts and live execution are disabled server-side. Secrets are
// typed into a password field, submitted once over the authenticated/CSRF
// session, and cleared immediately from the DOM — never stored in the browser.
// ─────────────────────────────────────────────────────────────────────────────

let derivDemoStatus = null;
let derivDemoBusy = false;
let derivDemoFeedback = "";
let derivDemoInstruments = [];

function derivDemoMessage(error) {
  const message = String(error?.message || "").trim();
  return message || "Deriv demo request failed. Check your connection and try again.";
}

function derivDemoButton(label, action, className = "button button-ghost", disabled = false) {
  const button = make("button", className, label);
  button.type = "button";
  button.dataset.derivDemoAction = action;
  button.disabled = disabled || derivDemoBusy;
  return button;
}

function derivDemoNumberField(labelText, id, value, step, min, max) {
  const label = make("label", "account-secret-field");
  label.append(make("span", "", labelText));
  const input = make("input", "account-secret-input");
  input.id = id;
  input.type = "number";
  input.step = String(step);
  input.min = String(min);
  input.max = String(max);
  input.value = String(value);
  input.autocomplete = "off";
  label.append(input);
  return { label, input };
}

function derivDemoFieldValue(id, fallback) {
  const node = document.getElementById(id);
  if (!node) return fallback;
  const parsed = Number(node.value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function renderDerivDemoTradingSection() {
  const wrap = make("section", "detail-section connection-status-section deriv-demo-trading-section");
  wrap.id = "deriv-demo-trading-section";
  wrap.append(make("h3", "", "Deriv DEMO automated trading"));

  const banner = make("p", "fine-print");
  banner.textContent =
    "Official Deriv API · DEMO accounts only (real-money execution is disabled) · server-side $10 stake cap · Demo Simulation and Paper Trading stay separate. Your trade-scoped token is encrypted on the server and never returned to the browser.";
  wrap.append(banner);

  const status = derivDemoStatus || {
    connected: false,
    connection_state: "disconnected",
    engine_state: "idle",
    emergency_stop: false,
    running: false,
    demo_only: true,
    live_trading_enabled: false,
    last_error: null,
    positions: [],
    settings: {},
    recent_events: [],
  };
  const badgeClass = status.emergency_stop
    ? "connection-status-unavailable"
    : status.connected
      ? "connection-status-connected"
      : "connection-status-not-tested";
  const badgeLabel = status.emergency_stop
    ? "Emergency stop"
    : status.connected
      ? status.engine_state === "running"
        ? "Connected · running (DEMO)"
        : "Connected · paused (DEMO)"
      : "Not connected (DEMO)";
  wrap.append(make("span", `connection-status-badge ${badgeClass}`, badgeLabel));

  const facts = make("dl", "connection-facts");
  addConnectionFact(facts, "Connection", status.connection_state || "disconnected", "deriv-demo-connection-state");
  addConnectionFact(facts, "Engine", status.engine_state || "idle", "deriv-demo-engine-state");
  addConnectionFact(facts, "Account", status.masked_identifier || "None", "deriv-demo-account");
  addConnectionFact(
    facts,
    "Demo balance",
    status.balance == null ? "Sync to load" : `${status.balance.toFixed(2)} ${status.currency || "USD"}`,
    "deriv-demo-balance"
  );
  addConnectionFact(facts, "Last error", status.last_error || "None", "deriv-demo-last-error");
  addConnectionFact(facts, "Real-money execution", "Disabled", "deriv-demo-real-policy");
  wrap.append(facts);

  const feedback = make("p", "account-connection-feedback", derivDemoFeedback);
  feedback.id = "deriv-demo-feedback";
  feedback.setAttribute("aria-live", "polite");
  wrap.append(feedback);

  const tokenLabel = make("label", "account-secret-field");
  tokenLabel.append(make("span", "", "Deriv API token (trade scope, DEMO account only)"));
  const tokenInput = make("input", "account-secret-input deriv-demo-token-input");
  tokenInput.id = "deriv-demo-token-input";
  tokenInput.type = "password";
  tokenInput.autocomplete = "off";
  tokenInput.spellcheck = false;
  tokenInput.placeholder = "Paste your Deriv API token";
  tokenLabel.append(tokenInput);
  wrap.append(tokenLabel);

  const appLabel = make("label", "account-secret-field");
  appLabel.append(make("span", "", "Deriv App ID (required for PAT tokens)"));
  const appInput = make("input", "account-secret-input");
  appInput.id = "deriv-demo-app-id-input";
  appInput.type = "text";
  appInput.autocomplete = "off";
  appInput.placeholder = "Optional for OAuth tokens";
  appLabel.append(appInput);
  wrap.append(appLabel);

  const connectRow = make("div", "account-connection-actions");
  connectRow.append(derivDemoButton("Connect DEMO account", "connect", "button button-primary"));
  connectRow.append(derivDemoButton("Disconnect", "disconnect", "button button-ghost", !status.connected));
  wrap.append(connectRow);

  const settings = status.settings || {};
  const settingsGrid = make("div", "detail-grid");
  const symbolField = make("label", "account-secret-field");
  symbolField.append(make("span", "", "Symbol"));
  const symbolInput = make("input", "account-secret-input");
  symbolInput.id = "deriv-demo-symbol-input";
  symbolInput.type = "text";
  symbolInput.value = String(settings.symbol || "R_50");
  symbolInput.autocomplete = "off";
  symbolField.append(symbolInput);

  const stake = derivDemoNumberField("Stake (USD, max 10)", "deriv-demo-stake-input", settings.stake_usd ?? 1, 0.01, 0.01, 10);
  const stop = derivDemoNumberField("Stop loss ratio", "deriv-demo-sl-input", settings.stop_loss_ratio ?? 0.5, 0.05, 0.01, 2);
  const take = derivDemoNumberField("Take profit ratio", "deriv-demo-tp-input", settings.take_profit_ratio ?? 1, 0.05, 0.01, 2);
  const cycle = derivDemoNumberField("Cycle seconds", "deriv-demo-cycle-input", settings.cycle_seconds ?? 20, 1, 10, 120);
  settingsGrid.append(symbolField.label, stake.label, stop.label, take.label, cycle.label);
  wrap.append(settingsGrid);

  const controlRow = make("div", "account-connection-actions");
  controlRow.append(derivDemoButton("Save settings", "settings", "button button-ghost", !status.connected));
  controlRow.append(derivDemoButton(status.running ? "Stop automation" : "Start automation", status.running ? "stop" : "start", "button button-primary", !status.connected || status.emergency_stop));
  controlRow.append(derivDemoButton("Sync account", "sync", "button button-ghost", !status.connected));
  controlRow.append(derivDemoButton("Run one cycle", "cycle", "button button-ghost", !status.connected || status.emergency_stop));
  controlRow.append(derivDemoButton("Refresh instruments", "instruments", "button button-ghost"));
  controlRow.append(derivDemoButton("Latest quote", "quote", "button button-ghost"));
  controlRow.append(derivDemoButton("Emergency stop", "emergency-stop", "button button-ghost", !status.connected || status.emergency_stop));
  controlRow.append(derivDemoButton("Clear emergency stop", "clear-emergency-stop", "button button-ghost", !status.emergency_stop));
  wrap.append(controlRow);

  if (derivDemoInstruments.length) {
    const instruments = section("Tradable Deriv instruments (live public list)");
    instruments.append(
      make("p", "fine-print", derivDemoInstruments.slice(0, 12).map((item) => `${item.symbol} (${item.name || item.market})`).join(" · "))
    );
    wrap.append(instruments);
  }

  const positions = section("Open DEMO contracts");
  const items = Array.isArray(status.positions) ? status.positions : [];
  if (!items.length) {
    positions.append(make("p", "muted fine-print", "No open Deriv demo contracts."));
  } else {
    for (const position of items) {
      const row = make("div", "account-connection-row");
      row.append(
        make(
          "span",
          "",
          `#${position.contract_id ?? "—"} · ${position.underlying_symbol || position.shortcode || "Deriv"} · bid ${position.bid_price ?? "—"} · profit ${position.profit ?? "—"}`
        )
      );
      const actions = make("div", "account-connection-actions");
      actions.append(derivDemoButton("Close", "close", "button button-ghost"));
      actions.lastChild.dataset.contractId = String(position.contract_id || "");
      actions.append(derivDemoButton("Set SL/TP", "limit-orders", "button button-ghost"));
      actions.lastChild.dataset.contractId = String(position.contract_id || "");
      row.append(actions);
      positions.append(row);
    }
  }
  wrap.append(positions);

  const events = section("Recent connection and execution events");
  const recent = Array.isArray(status.recent_events) ? status.recent_events : [];
  addList(
    events,
    recent.length ? recent.slice(0, 8).map((item) => `${formatConnectionTime(item.created_at)} · ${item.event_type}: ${item.message}`) : ["No events yet."]
  );
  wrap.append(events);

  wrap.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-deriv-demo-action]");
    if (!button || button.disabled) return;
    runDerivDemoAction(button.dataset.derivDemoAction, button.dataset.contractId);
  });
  tokenInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      runDerivDemoAction("connect");
    }
  });
  return wrap;
}

async function refreshDerivDemoStatus(message = "") {
  try {
    derivDemoStatus = await getDerivTradingStatus();
  } catch (error) {
    if (error?.status === 401) return;
    derivDemoFeedback = derivDemoMessage(error);
  }
  if (message) derivDemoFeedback = message;
  repaintDerivDemoSection();
}

function repaintDerivDemoSection() {
  const existing = document.getElementById("deriv-demo-trading-section");
  if (!existing) return;
  existing.replaceWith(renderDerivDemoTradingSection());
}

async function runDerivDemoAction(action, contractId = "") {
  if (derivDemoBusy) return;
  derivDemoBusy = true;
  repaintDerivDemoSection();
  let message = "";
  try {
    if (action === "connect") {
      const tokenInput = document.getElementById("deriv-demo-token-input");
      const appInput = document.getElementById("deriv-demo-app-id-input");
      const apiToken = String(tokenInput?.value || "").trim();
      const appId = String(appInput?.value || "").trim();
      if (tokenInput) tokenInput.value = ""; // clear immediately after reading
      const payload = { api_token: apiToken };
      if (appId) payload.app_id = appId;
      derivDemoStatus = await connectDerivDemoTrading(payload);
      message = "Deriv DEMO account connected with an encrypted credential. Real-money trading is disabled.";
    } else if (action === "disconnect") {
      derivDemoStatus = await disconnectDerivDemoTrading();
      message = "Deriv DEMO connection and encrypted credential removed.";
    } else if (action === "settings") {
      derivDemoStatus = await updateDerivDemoSettings({
        symbol: String(document.getElementById("deriv-demo-symbol-input")?.value || "R_50").trim(),
        stake_usd: derivDemoFieldValue("deriv-demo-stake-input", 1),
        stop_loss_ratio: derivDemoFieldValue("deriv-demo-sl-input", 0.5),
        take_profit_ratio: derivDemoFieldValue("deriv-demo-tp-input", 1),
        cycle_seconds: derivDemoFieldValue("deriv-demo-cycle-input", 20),
      });
      message = "DEMO trading settings saved within safety limits.";
    } else if (action === "start") {
      derivDemoStatus = await startDerivDemoTrading();
      message = "Deriv DEMO automation started.";
    } else if (action === "stop") {
      derivDemoStatus = await stopDerivDemoTrading();
      message = "Deriv DEMO automation paused.";
    } else if (action === "sync") {
      const snapshot = await syncDerivDemoTrading();
      derivDemoStatus = await getDerivTradingStatus();
      message = `Synced broker-confirmed DEMO balance (${snapshot.balance ?? "—"}) and ${(snapshot.positions || []).length} open contract(s).`;
    } else if (action === "cycle") {
      const outcome = await runDerivDemoCycle();
      derivDemoStatus = await getDerivTradingStatus();
      message = `DEMO cycle: ${outcome.status}${outcome.contract_id ? ` (contract ${outcome.contract_id})` : ""}.`;
    } else if (action === "instruments") {
      const result = await getDerivTradingInstruments(100);
      derivDemoInstruments = Array.isArray(result.instruments) ? result.instruments : [];
      message = `Loaded ${derivDemoInstruments.length} live Deriv instruments.`;
    } else if (action === "quote") {
      const symbol = String(document.getElementById("deriv-demo-symbol-input")?.value || "R_50").trim();
      const quote = await getDerivTradingQuote(symbol);
      message = `Fresh ${quote.symbol || symbol} spot ${quote.quote ?? "—"} (${quote.age_seconds ?? "?"}s old).`;
    } else if (action === "emergency-stop") {
      const result = await emergencyStopDerivDemoTrading({ close_positions: false });
      derivDemoStatus = result;
      message = "Emergency stop engaged. No new Deriv demo orders can be placed.";
    } else if (action === "clear-emergency-stop") {
      derivDemoStatus = await clearDerivDemoEmergencyStop();
      message = "Emergency stop cleared. Automation stays paused until started.";
    } else if (action === "close") {
      const contractIdNum = Number(contractId);
      const result = await closeDerivDemoContract(contractIdNum);
      derivDemoStatus = await getDerivTradingStatus();
      message = `Contract ${contractIdNum} closed via ${result.action || "sell"}.`;
    } else if (action === "limit-orders") {
      const contractIdNum = Number(contractId);
      const stopLoss = derivDemoFieldValue("deriv-demo-sl-input", 0.5);
      const takeProfit = derivDemoFieldValue("deriv-demo-tp-input", 1);
      await updateDerivDemoLimitOrders({ contract_id: contractIdNum, stop_loss: stopLoss, take_profit: takeProfit });
      derivDemoStatus = await getDerivTradingStatus();
      message = `Stop loss / take profit requested for contract ${contractIdNum}.`;
    }
  } catch (error) {
    if (error?.status !== 401) message = derivDemoMessage(error);
  } finally {
    derivDemoBusy = false;
    derivDemoFeedback = message;
    repaintDerivDemoSection();
  }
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
  last_error_at: null,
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
  currentAccountPlatformId = id;
  renderDetails(platform, detailsContainer);
  refreshProviderStatus(platform);
  refreshAccountConnections();
  if (id === "deriv") refreshDerivDemoStatus();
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
    const supported = supportedPlatforms();
    supportNote.textContent = supported.length === 0
      ? "No read-only Chattrader market-data integrations are implemented in this build."
      : `${supported.length} read-only Chattrader market-data integrations implemented: ${joinSummaries(supported.map((platform) => platform.integrationSummary || platform.name))} (all read-only; MetaTrader requires a running local terminal).`;
  }
  renderDirectory();
  refreshProviderDirectory();
  refreshAccountConnections();
  bindPaymentCheckout();
  refreshPaymentCapabilities();
  bindWithdrawals();
  refreshWithdrawals();
  bindMt5Controls();
  refreshMt5();
  ["provider-select", "overview-provider-select", "workspace-provider-select"].forEach((id) => {
    document.getElementById(id)?.addEventListener("change", refreshProviderAccountHint);
  });
  refreshProviderAccountHint();
}
