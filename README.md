# Python Chart Analysis Bot

An educational **chart-analysis chatbot** with a dashboard and virtual paper trading, built with Python (FastAPI backend) and plain HTML/CSS/JavaScript (frontend).

> **Important:** This project is for learning and analysis only. It does **not** predict prices with certainty, does not connect to a broker, and never executes real-money trades. Every signal is an observation about historical data, not a guaranteed future outcome.

## Project layout

```text
Python-Chart-Analysis-Bot/
├── frontend/          # Browser UI: HTML, CSS, JavaScript
│   ├── index.html     # Dashboard plus integrated educational chat panel
│   ├── package.json
│   ├── server.mjs
│   ├── src/
│   │   ├── main.js
│   │   ├── styles/
│   │   ├── components/
│   │   ├── pages/
│   │   └── services/
│   └── README.md
├── backend/           # Python business logic and API
│   ├── app/
│   │   ├── main.py
│   │   ├── api/
│   │   ├── analysis/
│   │   ├── indicators/
│   │   ├── data/
│   │   ├── integrations/  # Future read-only/demo adapter boundary
│   │   ├── models/
│   │   └── services/
│   ├── tests/
│   ├── requirements.txt
│   └── README.md
├── .env.example
├── .gitignore
└── README.md
```

Application source lives only inside `frontend/` and `backend/`. The project root contains documentation and configuration only.

## Requirements

- Python 3.11+ (developed and tested with Python 3.15)
- Node.js 18+ and npm (only used to run the tiny zero-dependency static file server)
- No API keys, paid plans, or subscriptions are required

## Setup (Windows PowerShell)

```powershell
# 1. Go to this folder
cd "C:\Users\Malvic\OneDrive\Desktop\chattrader\Python-Chart-Analysis-Bot"

# 2. Create and activate a virtual environment
cd backend
py -m venv .venv
.\.venv\Scripts\Activate.ps1

# 3. Install dependencies
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cd ..
```

If PowerShell blocks the activation script, run `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass` first.

## Running locally

Use **two terminals**, both starting from the project root.

Terminal 1 — backend API:

```powershell
cd backend
.\.venv\Scripts\Activate.ps1
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Terminal 2 — frontend:

```powershell
cd frontend
npm start
```

Then open <http://127.0.0.1:5173> in your browser.

- API docs: <http://127.0.0.1:8000/docs>
- Health check: <http://127.0.0.1:8000/api/health>

## Using the dashboard

1. In **Market selection**, choose a symbol, interval, and historical range, then select **Load chart**.
2. Check the **Chart source** badge. It says whether the candles are public market data, a
   labelled demo fallback, or unavailable. Public data can be delayed.
3. Toggle optional moving averages, RSI, MACD, volume, ATR, and pattern markers below the chart.
4. Read the analysis cards and evidence summary. They separate bullish, bearish, conflicting,
   and informational observations; they do not predict prices.
5. Use the theme button to switch dark/light mode. Your choice is remembered locally.

The chart source badge resets while a new chart loads, so an old "demo" or "live" label is never
left over from a previous request.

## Using the chatbot

Type a question in the **Educational chart assistant** panel or click a suggested question.
Useful examples:

- `Analyse AAPL on the 1h chart`
- `What is the current trend?`
- `Explain RSI`
- `What does the MACD indicate?`
- `Where are support and resistance?`
- `What patterns can you identify?`
- `Is the evidence conflicting?`
- `Compare the 1h and 4h charts`
- `Compare it with the 4-hour timeframe`
- `What would invalidate this analysis?`
- `Explain the last analysis in simpler language`

"Explain the last analysis", "it", "that trend", and "the other timeframe" refer to the same
conversation. If you choose a new symbol in **Market selection**, the next grounded answer uses
that new symbol. If you type a symbol in the question, that symbol wins over the dashboard
selection. Answers are structured as a short answer, chart observations, supporting and
conflicting evidence, uncertainties, an educational note, and what to monitor next. A phrase such
as "What is a trend?" asks for a definition; "What is the trend?" asks about the selected chart.

The assistant is rule-based and local. It has no external model, no API key, and no trading
ability.

## Using automated paper trading

1. Load the chart you want the bot to analyse.
2. In the robot panel, choose the virtual session loss limit (`$1.00`, `$1.25`, or `$1.50`) and
   the close policy, then select **Start bot**.
3. Watch **Bot status**, marked session P/L, activity, and open virtual positions.
4. Select **Stop bot** at any time, or let the configured loss limit stop new entries.
5. If the bot pauses or reaches its loss limit, review the reason and start it manually when ready.

The bot only trades the simulated account. It uses completed candles, avoids conflicting
evidence and high volatility, tracks its own virtual quantity, closes only bot-owned quantity at
a risk stop, and never resets the paper account. The loss limit is not a guarantee: delayed data,
gaps, and simulation assumptions can affect results.

Demo data is always labelled. The bot does not open new positions on unverified demo data.

## Implemented features

- Dashboard with dark/light theme (remembered in this browser), responsive layout, and
  theme-aware chart indicator colours.
- Candlestick chart from free public Yahoo Finance data (no key), with clearly labelled
  deterministic demo data when the network source is unavailable or rate-limited.
- Historical price loading with symbol, timeframe, and range selection.
- Moving averages (short/long SMA, EMA), RSI, and MACD overlays/panels.
- Swing-point support/resistance clustering and cautious trend classification.
- Rule-based candlestick pattern cards with documented body/shadow thresholds.
- Volume moving average and relative-volume observation with price/volume context.
- Timeframe-aware ATR and historical-volatility readings with explicit interval bases.
- Plain-language explanations and a combined-observations section that separates
  bullish-leaning evidence, bearish-leaning evidence, conflicts, and data gaps.
- Local deterministic educational chatbot with conversational follow-ups: asks about
  symbols, intervals, ranges, indicators, candlestick patterns, trends, risks, contradictions,
  and multi-timeframe comparisons in plain language.
- Message-aware chart context: a symbol or timeframe typed in the question wins; otherwise
  the selected dashboard chart is used and the resolved context is shown on the answer.
- Structured chat reports with bullish/bearish/neutral/conflicting/informational
  evidence, uncertainty, data quality, interval labels, and live/demo source labels.
- Clickable follow-up prompts, a visible pending state, safe text-only rendering, and a
  capped in-browser message list.
- Multi-timeframe summaries for `1h`, `4h`, `1d` and `1wk`; `4h` candles are aggregated
  locally from `1h` data and all intervals remain explicitly labelled.
- In-memory conversation history only; no permanent chat storage or API key is required.
- Future-compatible read-only/demo integration boundary for external applications; no
  broker connection, live account access, order placement, or real-money trading exists.
- Virtual paper trading: balance, simulated buys/sells, entry prices, realised and
  unrealised P/L, trade history, and risk-management reminders.
- Persistent paper trading using built-in SQLite (schema version 2). Balances, positions,
  trade IDs, an account epoch, and UTC timestamps survive backend restarts and browser refreshes.
- Automated paper trading (robot mode): Start/Stop controls, deterministic explained entries
  and exits, marked session P/L, configurable $1.00-$1.50 virtual loss limit, and no broker.
- Documented JSON API with interactive Swagger docs.

## API endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/health` | Liveness/version |
| GET | `/api/market/data` | OHLCV candles (`symbol`, `interval`, `range`) |
| GET | `/api/analysis` | Indicators, patterns, volume, timeframe-aware volatility, levels, trend, explanations |
| POST | `/api/chat` | Grounded educational chat answer with structured evidence |
| GET | `/api/paper/account` | Virtual account snapshot |
| POST | `/api/paper/trade` | Simulated buy/sell |
| POST | `/api/paper/reset` | Reset virtual account |
| GET | `/api/bot/status` | Bot status, marked session P/L, activity, and account snapshot |
| POST | `/api/bot/start` | Start one deterministic virtual trading session |
| POST | `/api/bot/stop` | Stop the bot manually (idempotent) |
| GET | `/api/bot/session` | Current or most recent session summary |
| GET | `/api/bot/history` | Completed in-memory sessions and activity |
| POST | `/api/bot/settings` | Change loss limit/stop policy while stopped |

## Analysis methodology (Phase 3)

`/api/analysis` keeps every original field and adds these fields: `patterns`, `volume`,
`volatility`, `volume_ma`, `relative_volume`, `atr`, and `historical_volatility`.

- **Candlestick patterns** use fixed OHLC geometry rules (body/span and shadow/body ratios)
  with context checks for hammers, shooting stars, engulfing shapes, harami, morning/evening
  stars, and doji. Doji needs only one valid candle; star patterns require the small middle
  body to stay wholly in the lower or upper half of the first body. Invalid or incomplete
  candles are skipped. Duplicate timestamps keep the last valid candle, then candles are
  processed chronologically so one timestamp cannot create duplicate cards or markers.
  Pattern times without an explicit offset are displayed as UTC. Results are capped at 25, and
  strength labels appear only when documented thresholds are met.
- **Volume analysis** uses a simple moving average and `volume / volume MA`. The latest reading
  is `unusually_high` at `>=2.0`, `above_average` at `>=1.2`, `normal` at `>=0.8`,
  `below_average` at `>0.5`, and `unusually_low` at `<=0.5`. Missing, zero, or non-finite
  volume is reported as unavailable rather than converted into a ratio.
- **Volatility analysis** uses standard Wilder-smoothed ATR, ATR% (`ATR / close x 100`), and
  rolling sample standard deviation of log returns. ATR is seeded with the SMA of the first
  valid true-range window; missing or invalid ranges delay or restart that seed rather than
  carrying stale values forward. ATR% is classified against percentile ranks from the
  **same chart interval's** history (`<=33rd` low, `<=66th` moderate, above that high),
  with at least 30 valid readings required; otherwise it is `insufficient`.
- **Timeframe awareness** is explicit. Historical volatility is annualized using a documented
  approximate bars-per-year basis (`1m` 98,280; `5m` 19,656; `15m` 6,552; `30m` 3,276;
  `1h` 1,638; `1d` 252; `1wk` 52; `1mo` 12). Values from different intervals are **not**
  directly comparable. The API response and dashboard both state this.

Optional volume and ATR chart panels and pattern markers are controlled by toggles. Charts are
created once; toggles only show/hide panels or clear/populate series data. Pattern markers are
off by default and capped at 12 to avoid clutter, while the primary pattern display is cards.
Charts and analysis labels use the interval of the successfully loaded data, not a newly
selected but unloaded timeframe. Starting a new load clears old chart series and analysis state;
a failed load leaves charts clear with an error message and can be retried. Panel resizing is
deferred until after the browser applies the visibility change.

Market and analysis requests share a short-lived in-process cache (10 seconds) keyed by the
normalized symbol, interval, and range. Concurrent identical requests share one provider call,
and every caller receives an isolated deep copy of the cached DataFrame. Live and demo results
are both cached briefly, provider failures still fall back to labelled demo data, callers that
forbid demo data never receive a cached demo frame, and nothing is retained indefinitely.

## Chatbot and multi-timeframe analysis (Phase 4)

`POST /api/chat` accepts a natural-language `message` plus optional `symbol`, `interval`,
`range`, and `conversation_id` context. The default engine is entirely local and rule-based:
it parses the question, fetches labelled OHLCV data through the existing free/demo layer,
builds the same indicator/pattern/volume/volatility analysis used by the dashboard, and
returns a guarded answer with structured evidence. It never calls an external AI service,
reads a secret, connects to a broker, or executes a trade.

Example requests:

```json
{ "message": "What is the trend for AAPL?" }
{ "message": "Explain RSI on the 1h chart", "symbol": "AAPL", "interval": "1h" }
{ "message": "Compare timeframes for MSFT" }
```

Responses include:

- `answer`: beginner-friendly, non-predictive wording grounded in the current analysis.
- `intent`, `needs_clarification`, and `follow_up_questions`.
- `resolved_symbol`, `resolved_interval`, `resolved_range`, and `context_inferred`, so the UI
  can show exactly which chart context was used.
- `source`: `live`, `demo`, or `none`, with explicit source labels on reports.
- `report` for single-timeframe questions, or `multi_timeframe` for comparisons.
- Evidence categories: `bullish`, `bearish`, `neutral`, `conflicting`, and `informational`.
- `uncertainty` (`low`/`moderate`/`high`), `data_quality`, data notes, and the educational disclaimer.

Conversation history is capped and stored only in backend memory while the process runs;
the browser keeps only the returned conversation ID. Nothing is written to disk. The approved
multi-timeframe set is `1h`, `4h`, `1d`, and `1wk`. Each interval is reported separately and
values from different intervals are never treated as directly comparable. The `4h` view is
created by locally aggregating `1h` OHLCV candles, so no unsupported provider interval is
requested.

`backend/app/integrations/trading_app_adapter.py` defines a minimal read-only snapshot
interface for future external-app compatibility. Phase 4 includes only the local demo adapter;
there are no account, order, position, or broker methods.

## Automated paper trading (robot mode)

The robot reuses the selected symbol/timeframe/range from Market selection, `get_ohlcv()`,
`build_analysis()`, evidence builders, and `PaperTradingAccount`. A single daemon thread runs a
bounded loop with a 5-second poll; it never blocks FastAPI request handling. Start creates one
session from the current virtual equity. Stop sets a stop event, archives the session, and joins
the thread briefly. Duplicate start requests receive HTTP 409; stop is idempotent.

Entries are long-only and deterministic. The bot rejects candles that are missing, stale,
malformed, or shorter than 30 readings. It also skips conflicting evidence, bearish patterns in
the latest three candles, high volatility, RSI outside 45-65, weak volume confirmation, or fewer
than 7 of 9 documented checks. It fills at the latest selected-chart close through the existing
paper account's `buy()`/`sell()` methods; fees and slippage are not simulated. One entry per
candle, a 60-second cooldown, at most 2 open bot positions, and at most 4 entries per session
prevent duplicate or excessive orders. Every entry, exit, and rejection records an explanation.

Session P/L is marked to market: `realized account P/L since session start + unrealized P/L on
current positions`, using the latest analysed close for the bot symbol. At `-$1.00` to `-$1.50`
(configurable, default `$1.50`) the bot sets `Risk Limit Reached`, stops new entries, optionally
sells only bot-managed quantity through `sell()`, and requires a manual restart. The loss counter
is never silently reset; restart creates a new session from current equity and preserves the old
one in history. Gaps, delayed data, and simulation assumptions mean the limit is not a guarantee.

Session and activity records are held in backend memory only (capped), so they clear on restart;
the underlying virtual trades and balances remain in the existing SQLite database. A restart never
resumes a bot automatically. No broker, login, API key, deposit, withdrawal, leverage, or real
order path exists.

## Tests

```powershell
# Backend
cd backend
.\.venv\Scripts\Activate.ps1
python -m pytest -q
cd ..

# Frontend (no build step or extra packages needed)
cd frontend
npm test
node --check src/pages/dashboard.js
```

Use an isolated test database when running backend tests from a custom script:

```powershell
$env:PAPER_TRADING_DB_PATH = Join-Path $env:TEMP "chattrader-tests.sqlite3"
```

The suite covers indicator maths, support/resistance and trend logic, every documented
candlestick pattern, false-positive and invalid-candle handling, duplicate timestamps, volume
boundary classification, ATR seeding/reseeding, timeframe-aware annualization, non-finite values,
market-data cache expiry/isolation/concurrency, API validation, fallback labelling, chat intent
parsing, grounded answers, clarification and out-of-scope handling, in-memory conversation limits,
evidence categories, uncertainty/data-quality fields, multi-timeframe labels, duplicate-hour
protection during `4h` aggregation, read-only adapter capabilities, simulated trade accounting,
SQLite persistence, schema upgrades, rollback behaviour, and a fresh-process restart simulation.
Chat tests cover follow-up context, symbol switching, interval/range parsing, multi-timeframe
subsets, resolved context, and graceful analysis failures; they also assert that no paper-trading
function is invoked. Bot tests cover start/stop, duplicate and concurrent starts, newest-first
pattern handling, partial settings updates, buy/bookkeeping failures, reset detection by account
epoch, duplicate candles, valid/conflicting signals, explained entries/exits, unrealized and
realized session P/L, both risk stop policies, final archived risk metrics, manual restart,
existing positions, market-data failures, invalid data/settings, history, and backend restart.
Frontend tests cover chat payload context, safe pending/follow-up rendering, message capping,
API headers/errors, source badges, bot controls, and DOM id consistency. Tests use deterministic
fixtures and temporary databases; they never touch the real application database or use live
market data.

## Paper-trading storage

Default location: `backend/data/paper_trading.sqlite3` (created automatically). Override with
`PAPER_TRADING_DB_PATH` in the environment; relative paths are resolved from the backend folder.
Database files are git-ignored. Only virtual funds are ever involved.

## Deployment readiness

This application is currently a **local-first project** and has **not** been deployed to any
public host. The frontend is plain static files, but the backend is a long-lived FastAPI process
with SQLite persistence and a background paper-trading worker. A serverless static-only host
(for example, Vercel's static site hosting) cannot run that backend, database, or worker as-is.

Before any production hosting is considered, the following decisions are still required:

- A backend host that supports a persistent Python process and a writable, durable database.
- A persistent database location or managed database plan; the current SQLite file is local.
- Explicit CORS configuration for the deployed frontend origin.
- A public backend URL for the frontend's `window.CHART_APP_API_BASE_URL` setting.
- A worker-compatible design for the automated paper-trading thread (or a scheduled-job design).
- Confirmation that no credentials or secrets are required; this app intentionally uses none.

No deployment commands have been run, no hosting resources were created, and no production URL
exists. Nothing in this repository connects to a broker or places real-money orders.

## Still pending / possible next steps

- Verify authenticated GitHub access and the exact repository name before any push; no push has
  been made and no remote repository has been created or confirmed.
- Add automated browser-level UI tests and visual regression checks.
- Add opt-in caching of historical data to reduce repeated network requests.
- Add an optional dashboard control for resuming an intentionally paused bot session.
- Decide on a backend host, persistent database, CORS origin, and worker model before deploying.

## Educational disclaimer

Technical indicators describe **past** price behaviour. They can help you frame questions and manage risk, but they cannot guarantee future results. Chatbot answers, structured reports, and all paper-trading activity are educational only; paper trades use virtual funds. Never treat output from this application as financial advice.
