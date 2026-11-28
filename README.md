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

## Implemented features

- Dashboard with dark/light theme and responsive layout.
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
- Local deterministic educational chatbot: asks about symbols, intervals, ranges,
  indicators, candlestick patterns, trends, and market conditions in plain language.
- Structured chat reports with bullish/bearish/neutral/conflicting/informational
  evidence, uncertainty, data quality, interval labels, and live/demo source labels.
- Multi-timeframe summaries for `1h`, `4h`, `1d` and `1wk`; `4h` candles are aggregated
  locally from `1h` data and all intervals remain explicitly labelled.
- In-memory conversation history only; no permanent chat storage or API key is required.
- Future-compatible read-only/demo integration boundary for external applications; no
  broker connection, live account access, order placement, or real-money trading exists.
- Virtual paper trading: balance, simulated buys/sells, entry prices, realised and
  unrealised P/L, trade history, and risk-management reminders.
- Persistent paper trading using built-in SQLite (schema version 1). Balances, positions,
  trade IDs and UTC timestamps survive backend restarts and browser refreshes.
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
cd backend
.\.venv\Scripts\Activate.ps1
python -m pytest -q
```

The suite covers indicator maths, support/resistance and trend logic, every documented
candlestick pattern, false-positive and invalid-candle handling, duplicate timestamps, volume
boundary classification, ATR seeding/reseeding, timeframe-aware annualization, non-finite values,
market-data cache expiry/isolation/concurrency, API validation, fallback labelling, chat intent
parsing, grounded answers, clarification and out-of-scope handling, in-memory conversation limits,
evidence categories, uncertainty/data-quality fields, multi-timeframe labels and `4h` aggregation,
read-only adapter capabilities, simulated trade accounting, SQLite persistence, schema upgrades,
rollback behaviour, and a fresh-process restart simulation. Chat tests also assert that no
paper-trading function is invoked. Bot tests cover start/stop, duplicate and concurrent starts,
duplicate candles, valid/conflicting signals, explained entries/exits, unrealized and realized
session P/L, both risk stop policies, manual restart, existing positions, market-data failures,
invalid data/settings, history, and backend restart. Tests use deterministic fixtures and
temporary databases; they never touch the real application database or use live market data.

## Paper-trading storage

Default location: `backend/data/paper_trading.sqlite3` (created automatically). Override with
`PAPER_TRADING_DB_PATH` in the environment; relative paths are resolved from the backend folder.
Database files are git-ignored. Only virtual funds are ever involved.

## Still pending / possible next steps

- Add automated browser-level UI tests and visual regression checks.
- Add opt-in caching of historical data to reduce repeated network requests.
- Add an optional dashboard control for resuming an intentionally paused bot session.

## Educational disclaimer

Technical indicators describe **past** price behaviour. They can help you frame questions and manage risk, but they cannot guarantee future results. Chatbot answers, structured reports, and all paper-trading activity are educational only; paper trades use virtual funds. Never treat output from this application as financial advice.
