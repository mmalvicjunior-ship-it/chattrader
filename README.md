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
cd "path\to\Python-Chart-Analysis-Bot"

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

The validated one-command launcher starts (or reuses) both servers, checks that the backend
actually exposes the current routes and provider schema, and prints the URLs, health, database
path, and implemented providers. From the project root:

```powershell
.\scripts\dev.ps1
```

Then open <http://localhost:5173> in your browser. Add `-Reload` if you want uvicorn to watch
source files (`watchfiles` is included in `backend/requirements.txt`). Use an isolated paper
database for QA without touching the default one:

```powershell
.\scripts\dev.ps1 -DatabasePath "$env:TEMP\chattrader-qa.sqlite3"
```

You can still run two terminals manually:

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

- API docs: <http://127.0.0.1:8000/docs>
- Health check: <http://127.0.0.1:8000/api/health>
- Frontend: <http://localhost:5173>

### Troubleshooting: stale backend

If the dashboard says the provider directory is missing implemented-provider details, or
`/api/market/catalog` returns 404 while the frontend is current, an older backend process is
still holding port 8000. This happened when `--reload` was started without `watchfiles` and an
orphaned child kept the socket open after the parent died. Do **not** edit the registry to work
around it:

1. Run `.\scripts\dev.ps1`. It refuses to trust or duplicate a stale listener and prints the PID
   to stop.
2. Stop the reported PID: `Stop-Process -Id <PID> -Force`. If a multiprocessing child is still
   listening, stop that PID too (check `netstat -ano | findstr :8000`).
3. Rerun `.\scripts\dev.ps1` and reload the browser tab. The launcher verifies
   `/api/providers` contains `implemented` / `supported_symbols` and `/api/market/catalog`
   answers 200 before it reports success.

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
malformed, or shorter than 30 readings. Hard blockers are a non-uptrend classification, bearish
patterns in the latest three candles, high or insufficient volatility, or missing indicators.
Mixed (conflicting) bullish and bearish evidence is a score deduction that withholds the
agreement confirmation rather than an automatic veto. A buy needs at least 7 of 9 documented
checks (6 of 8 when volume is unavailable). It fills at the latest selected-chart close through
the existing paper account's `buy()`/`sell()` methods; fees and slippage are not simulated. One
entry per candle, a 60-second cooldown, at most 2 open bot positions, and at most 4 entries per
session prevent duplicate or excessive orders. Every entry, exit, and rejection records an
explanation.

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
API headers/errors, source badges, bot controls, and DOM id consistency. Auth tests cover
registration, duplicate and invalid input, login/logout, generic invalid-credential messages,
session expiry, CSRF enforcement, bearer access, password/token hashing, login throttling, and
production secret/cookie/CORS refusal. Isolation tests create two accounts against temporary
databases and prove that paper balances, trades, positions, resets, bot settings, and demo
lifecycle never cross accounts. Tests use deterministic fixtures and temporary databases; they
never touch the real application database or use live market data.

## Paper-trading storage

Default location: `backend/data/paper_trading.sqlite3` (created automatically). Override with
`PAPER_TRADING_DB_PATH` in the environment; relative paths are resolved from the backend folder.
Database files are git-ignored. Only virtual funds are ever involved.

SQLite remains the zero-configuration default. Setting `DATABASE_URL` to a PostgreSQL/Neon DSN
switches the server to PostgreSQL instead; see [PostgreSQL / Neon backend](#postgresql--neon-backend-opt-in).

## Accounts and authentication

Every account is private. Registration and sign-in are public; the paper account, automated bot,
and demo simulation APIs require a signed-in session.

- Passwords are hashed with **scrypt** (salted, constant-time verification). Plaintext passwords
  are never stored or returned.
- Browsers receive an **HttpOnly** session cookie (`chattrader_session`) plus a readable
  double-submit CSRF cookie (`chattrader_csrf`). Unsafe cookie-authenticated requests must send the
  `X-CSRF-Token` header; the frontend does this automatically.
- Session and CSRF tokens are stored only as keyed hashes. No token is ever returned in JSON.
- Login throttling is persisted: 5 failures per email and 20 per IP by default, then a 15-minute
  lockout. Unknown emails and wrong passwords share one generic message.
- API clients and tests may use `Authorization: Bearer <token>` instead of cookies; bearer requests
  do not require the CSRF header.

Auth configuration (all optional locally; see `.env.example`):

| Variable | Default | Purpose |
| --- | --- | --- |
| `AUTH_SECRET` | dev fallback | Key for hashing session/CSRF tokens. Required in production, ≥32 chars. |
| `AUTH_DB_PATH` | `data/auth.sqlite3` | Users, sessions, and login-throttle database. |
| `USER_DATA_ROOT` | `data/users` | Per-user paper and demo database root. |
| `AUTH_SESSION_DAYS` | `30` | Session lifetime. |
| `AUTH_COOKIE_SECURE` | `true` in production | Must be explicitly true in production. |
| `AUTH_COOKIE_SAMESITE` | `lax` | Cookie SameSite policy. |
| `CORS_ORIGINS` | local origins in development | Explicit HTTPS origins required in production. |
| `TRUSTED_PROXY_IPS` | none | Trusted reverse-proxy IPs/networks; wildcard trust is rejected. |
| `AUTH_MAX_FAILED_ATTEMPTS` / `AUTH_IP_MAX_FAILED_ATTEMPTS` | `5` / `20` | Login throttle thresholds. |
| `AUTH_LOCKOUT_SECONDS` | `900` | Lockout duration. |
| `DATABASE_URL` | unset (SQLite) | PostgreSQL/Neon DSN. When set, all storage uses PostgreSQL instead of SQLite. |
| `DATABASE_SCHEMA` | unset (`public`) | Optional isolated PostgreSQL schema for all application tables. |
| `TEST_DATABASE_URL` | unset | Test-only disposable PostgreSQL DSN; enables the opt-in PG suite. |

Each real user gets independent files under `USER_DATA_ROOT/user-<id>/`:
`paper_trading.sqlite3` and `demo_simulation.sqlite3`. A new account starts with its own
**$10,000 virtual balance**, empty trade history, and its own demo lifecycle. There is no
account-id parameter in the API, so one session can never read or write another user's data.
The pre-authentication personal database in `backend/data/paper_trading.sqlite3` is left untouched
and is **not** attached to new accounts.

When `DATABASE_URL` is set, a user's paper and demo ledgers live in the same PostgreSQL database,
scoped by `(user_id, namespace)` (`paper` or `demo`) instead of in per-user files. Authentication,
sessions, and login throttling also move into PostgreSQL. Other users' rows are never read or
written because every query is scoped to the authenticated user id.

### Local development vs production

Local development works without `AUTH_SECRET` using a clearly named fallback. Production
(`APP_ENV=production` or `ENVIRONMENT=production`) requires a strong environment-provided
`AUTH_SECRET`, `AUTH_COOKIE_SECURE=true`, at least one exact HTTPS `CORS_ORIGINS` entry,
`TRUSTED_PROXY_IPS`, and absolute `AUTH_DB_PATH`, `USER_DATA_ROOT`, `PAPER_TRADING_DB_PATH`,
and `DEMO_SIMULATION_DB_PATH` locations outside the checkout. The top-level database files must
be separate from one another and from `USER_DATA_ROOT`. Wildcard CORS/proxy trust, malformed
cookie settings, and HTTP CORS origins fail startup. Production email verification and password
reset are not implemented; no paid email provider is configured.

## PostgreSQL / Neon backend (opt-in)

SQLite stays the default and needs no configuration. Setting `DATABASE_URL` to a PostgreSQL DSN
(`postgresql://...` or `postgres://...`) switches the server to PostgreSQL. This path was added as a
staged, reversible change for hosted deployments; it has **not** been deployed and is not a claim
that hosted operation is production-ready.

```powershell
cd backend
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-postgres.txt   # psycopg driver, optional
$env:DATABASE_URL = "postgresql://USER:PASSWORD@HOST/DBNAME?sslmode=require"
```

- **Schema.** One database holds everything. Authentication, sessions, and login throttling use
  global tables. Paper and Demo ledgers are scoped by a `(user_id, namespace)` composite key where
  `namespace` is `paper` or `demo`. `DATABASE_SCHEMA` may point every table at a dedicated schema
  (created automatically) so tests or a Neon branch stay isolated from `public`.
- **Isolation and safety.** Every ledger query and mutation is filtered by the authenticated
  `user_id`, so one session cannot read or write another user's account. Fills run in one
  transaction that first locks the account row with `SELECT ... FOR UPDATE NOWAIT`; lock contention
  fails fast and is retried a bounded number of times before surfacing an error. Balances are
  stored as `DOUBLE PRECISION` so the existing float arithmetic and starting balances are unchanged.
- **Configuration validation is not weakened.** The production checks for `AUTH_SECRET`,
  `AUTH_COOKIE_SECURE`, exact HTTPS `CORS_ORIGINS`, `TRUSTED_PROXY_IPS`, and cookie settings stay in
  force. Only the four SQLite storage-path checks are skipped when `DATABASE_URL` is present. A
  non-loopback database host must use `sslmode=require` (or stronger) in production; loopback hosts
  are allowed without TLS so local tests work.
- **Migration is explicit and reversible.** `app/services/migration.py` copies one existing SQLite
  paper account into a PostgreSQL `(user, namespace)` scope. It opens the SQLite source read-only,
  copies inside one transaction, and verifies every field before commit, so a failure leaves the
  target untouched. It refuses to overwrite an existing scope unless `replace=True`, and
  `rollback_paper_scope` deletes only the migrated scope. Run it directly; nothing migrates
  automatically. Do not point it at the personal database or production credentials.

```powershell
# Example: migrate one account into a temporary/isolated target, then roll back
python -c "from app.services.migration import migrate_paper_account; \
print(migrate_paper_account('data/paper_trading.sqlite3', user_id=1, \
dsn='postgresql://USER:PASSWORD@HOST/DB?sslmode=require', schema='staging'))"
```

- **Tests.** The PostgreSQL suite is opt-in and writes only to a disposable database. Point
  `TEST_DATABASE_URL` at a temporary PostgreSQL database or an isolated Neon branch; each test
  creates a unique schema and drops it afterwards.

```powershell
$env:TEST_DATABASE_URL = "postgresql://postgres@127.0.0.1:55432/postgres"
python -m pytest tests/test_postgres_backend.py -q
```

The local development run used **PGlite** (real PostgreSQL compiled to WebAssembly) because no Neon
credentials were used. PGlite serialises its query queue, so the concurrency test proves the ledger
invariants (no lost fills, non-negative balance, unique trade ids) but cannot prove that
`FOR UPDATE NOWAIT` actually blocks a competing writer.

The strict `FOR UPDATE NOWAIT` contention tests use two independent connections and only run against
a real PostgreSQL server. They are skipped unless `TEST_DATABASE_STRICT_LOCK=1` is also set, because
PGlite would serialise the second connection instead of returning `LockNotAvailable`. Run them
against a disposable Neon branch, never production:

```powershell
$env:TEST_DATABASE_URL = "postgresql://USER:PASSWORD@HOST/DB?sslmode=require"  # disposable branch
$env:TEST_DATABASE_STRICT_LOCK = "1"
python -m pytest tests/test_postgres_backend.py -q -k "real_lock or lock_retry"
```

Row-lock contention must be confirmed this way against a real PostgreSQL/Neon endpoint before relying
on it; a PGlite-only run does not prove it.

## Deployment readiness

The application has not been deployed publicly. The frontend is static, but the backend is a
long-lived FastAPI process with SQLite accounts and process-local Bot/Demo workers. It requires a
durable mounted filesystem and exactly one backend worker/replica; startup fails closed before
SQLite-backed API services import if required production configuration is unsafe. The production
launcher is `backend/run_production.py`. Nothing connects to a broker or places real-money orders.

The opt-in PostgreSQL backend removes the *durable local disk* requirement, but hosting is still not
validated. See the hosting limitations below before treating any host as production-ready.

### Staging hosting Blueprint (Render + Neon + Vercel)

`render.yaml` is a **staging-only** Blueprint. It deploys the `staging` branch to a free Render web
service named `chattrader-backend-staging`, with `rootDir: backend`, build command
`pip install -r requirements.txt -r requirements-postgres.txt`, start command
`python run_production.py`, and health check `/api/health`. The PostgreSQL driver is installed
explicitly because `backend/requirements.txt` alone does not contain it.

Required backend environment variable **names** (no values are stored in Git):

| Name | Purpose |
| --- | --- |
| `APP_ENV` | Enables the repository's existing fail-closed production validation. It does not enable live money or real trading. |
| `DATABASE_URL` | Isolated Neon PostgreSQL/branch DSN with `sslmode=require` (or stronger). Marked `sync: false`; enter it only in the Render Dashboard. |
| `AUTH_SECRET` | Strong, unique server-side secret (at least 32 characters). Marked `sync: false`; enter it only in the Render Dashboard. |
| `CORS_ORIGINS` | Exact HTTPS Vercel frontend origin(s), comma-separated, no wildcards. Marked `sync: false`. |
| `AUTH_COOKIE_SECURE` | `true`; session cookies are HTTPS-only. |
| `AUTH_COOKIE_SAMESITE` | `none`; required for cross-site Vercel → Render cookies, and valid only with `AUTH_COOKIE_SECURE=true`. |
| `AUTH_RENDER_PROXY_MODE` | `true`; the single explicit proxy-trust mode for Render ingress. |
| `PAYMENTS_MODE` | `sandbox`; keeps the EcoCash adapter mock/sandbox-only. `CARD_GATEWAY_MODE` is left unset, so cards stay `unavailable`. |

Optional and **not** in the Blueprint: `TRUSTED_PROXY_IPS` (must not be combined with
`AUTH_RENDER_PROXY_MODE`) and `DATABASE_SCHEMA` (an isolated schema inside the staging database).
Never set wildcard CORS or proxy trust. No connection string, API key, password, or secret belongs
in `render.yaml`; values marked `sync: false` are prompted for in the Render Dashboard.

Vercel integration is unchanged by this Blueprint. The existing root `vercel.json` serves the static
frontend and rewrites `/api/*` to the bundled FastAPI function for same-origin deployments. For a
separate Vercel frontend and Render backend:

- The frontend API base is `window.CHART_APP_API_BASE_URL`, read from the
  `meta[name="chattrader-api-base"]` tag in `frontend/index.html`. Set that tag's content to the
  exact HTTPS Render origin before deploying the frontend. Setting `CHART_APP_API_BASE_URL` as a
  Vercel environment variable alone does **not** rewrite the static HTML; it is consumed by the
  local `frontend/server.mjs` development server.
- `CORS_ORIGINS` on Render must include the exact HTTPS Vercel origin. Requests use
  `credentials: "include"`, and the backend enables credentialed CORS. Cross-site cookies require
  `AUTH_COOKIE_SECURE=true` with `AUTH_COOKIE_SAMESITE=none`.
- CSRF protection is cookie-based: the frontend reads the host-only `chattrader_csrf` cookie and
  sends it as `X-CSRF-Token` on non-GET/HEAD/OPTIONS requests. Do not block third-party cookies in
  the browser for the Vercel origin.
- Keep `/api/health` reachable on Render. Vercel rewrites do not proxy WebSocket upgrades, so
  `/api/live/ticks` must target the Render origin directly if live ticks are needed.

No Vercel setting is changed by this repository work. A Neon staging project/branch must be
confirmed separately; no project ID, branch ID, or DSN is fabricated or committed here.

## Production preparation checklist

1. Select an always-on Python host, durable mounted storage, a TLS-terminating reverse proxy, and
   an HTTPS frontend domain. Set `TRUSTED_PROXY_IPS` to only the proxy's exact IPs/networks.
   Set `BACKEND_HOST` to the proxy-reachable private interface (`0.0.0.0` only behind host
   firewall/proxy restrictions; use loopback for a same-host proxy).
2. Set `APP_ENV=production`, `AUTH_COOKIE_SECURE=true`, a unique `AUTH_SECRET` (at least 32
   characters), and exact HTTPS `CORS_ORIGINS`.
3. Choose durable storage. Either configure distinct absolute paths on the persistent mount for
   `AUTH_DB_PATH`, `USER_DATA_ROOT`, `PAPER_TRADING_DB_PATH`, and `DEMO_SIMULATION_DB_PATH` (never
   point these at the personal legacy database or the application checkout), **or** set
   `DATABASE_URL` to a managed PostgreSQL/Neon database with `sslmode=require` and leave the SQLite
   paths unset. Do not mix the two backends for one running deployment.
4. Prefer one HTTPS origin: route frontend assets and `/api/*` through the reverse proxy to their
   respective services. An unmodified static `index.html` uses its hosting origin for API calls
   when no injected URL is present. Remove the local `http://127.0.0.1:8000` API-base setting
   from production config for same-origin routing. If frontend/backend use separate origins, set
   the HTTPS backend URL in the frontend API-base meta tag and allow the HTTPS frontend origin in
   CORS. Keep `/api/health` available for readiness checks.
5. From `backend/`, start with `python run_production.py`. Do not add workers or replicas:
   locks, bot/demo state, and background tasks are process-local. A restart does not resume Bot
   or Demo workers; graceful shutdown stops the Bot and pauses Demo without resetting accounts.
6. Back up the auth database, all per-user databases, and separate legacy Paper/Demo databases
   using SQLite's online backup API. Follow the verified backup/recovery procedure in
   `backend/README.md`; keep backups outside the application volume and verify integrity and hashes.

### Single-origin deployment: Caddy + FastAPI + PostgreSQL/Neon (prepared, not deployed)

The repository ships a single-origin deployment kit in `deploy/`. It has not been deployed or
validated on a public host yet. The topology it targets is:

```
Browser --HTTPS/WSS--> Caddy --HTTP/WS--> FastAPI (exactly 1 worker) --TLS--> PostgreSQL/Neon
                          |
                          +-- static frontend (index.html, src/, assets/, vendor/)
```

Prepared files:

| File | Purpose |
| --- | --- |
| `deploy/Caddyfile` | TLS, security headers, static frontend, `/api/*` HTTP + `/api/live/ticks` WebSocket proxy, active health check. |
| `deploy/chattrader-backend.service` | systemd unit for the single-worker backend, `SIGTERM` graceful shutdown, filesystem hardening. |
| `deploy/backend.env.example` | Production `EnvironmentFile` template (placeholders only, no secrets). |
| `deploy/README.md` | Short operator runbook and health/WebSocket probes. |

The examples assume Debian/Ubuntu, `/opt/chattrader` for the application, `/srv/chattrader/frontend`
for static files, `/var/lib/chattrader` for optional SQLite storage, and `/etc/chattrader` for env
files. Adjust paths consistently in the unit and Caddyfile if you choose different locations.

1. **Create the service user and directories.**

```bash
sudo useradd --system --home /opt/chattrader --shell /usr/sbin/nologin chattrader
sudo install -d -o chattrader -g chattrader /opt/chattrader/backend
sudo install -d -o chattrader -g chattrader /srv/chattrader/frontend
sudo install -d -o chattrader -g chattrader -m 0700 /var/lib/chattrader
sudo install -d -o root -g chattrader -m 0750 /etc/chattrader
```

2. **Copy the code (never copy local databases or secrets) and install dependencies.**

```bash
# Run from the repository root. Excluded paths must not ship to the server.
sudo rsync -a --exclude '.venv' --exclude 'backend/data' --exclude 'frontend/logs' \
  ./ /opt/chattrader/
sudo cp -a frontend/. /srv/chattrader/frontend/
sudo -u chattrader python3 -m venv /opt/chattrader/backend/.venv
sudo -u chattrader /opt/chattrader/backend/.venv/bin/pip install \
  -r /opt/chattrader/backend/requirements.txt \
  -r /opt/chattrader/backend/requirements-postgres.txt
```

3. **Configure the backend environment.**

```bash
sudo cp deploy/backend.env.example /etc/chattrader/backend.env
sudo chmod 600 /etc/chattrader/backend.env
sudoedit /etc/chattrader/backend.env
```

Set at minimum:

- `APP_ENV=production`, `BACKEND_HOST=127.0.0.1`, `BACKEND_PORT=8000`.
- `AUTH_SECRET` to a unique random value of at least 32 characters. Generate it locally with
  `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`; never commit or reuse an example.
- `AUTH_COOKIE_SECURE=true`, `AUTH_COOKIE_SAMESITE=lax` (same-origin, so do not use `none`).
- `CORS_ORIGINS=https://<your-domain>` (required in production; the exact HTTPS origin).
- `TRUSTED_PROXY_IPS=127.0.0.1,::1` because Caddy runs on the same host.
- `DATABASE_URL=postgresql://USER:PASSWORD@HOST/DBNAME?sslmode=require` (or stronger) and
  `DATABASE_SCHEMA=chattrader`.
- Leave `CHART_APP_API_BASE_URL` unset so the browser uses its own origin.

4. **Install and start the backend unit.**

```bash
sudo cp deploy/chattrader-backend.service /etc/systemd/system/chattrader-backend.service
sudo systemctl daemon-reload
sudo systemctl enable --now chattrader-backend
sudo systemctl status chattrader-backend
```

5. **Install Caddy and enable the site.** Use Caddy's official package repository, then copy the
   prepared config and provide its environment variables through a systemd drop-in.

```bash
sudo cp deploy/Caddyfile /etc/caddy/Caddyfile
sudo install -d -m 0755 /etc/systemd/system/caddy.service.d
sudo tee /etc/systemd/system/caddy.service.d/chattrader.conf >/dev/null <<'EOF'
[Service]
Environment=CHATTRADER_DOMAIN=app.example.com
Environment=CHATTRADER_FRONTEND_ROOT=/srv/chattrader/frontend
Environment=CHATTRADER_BACKEND=127.0.0.1:8000
EOF
sudo systemctl daemon-reload
sudo CHATTRADER_DOMAIN=app.example.com \
  CHATTRADER_FRONTEND_ROOT=/srv/chattrader/frontend \
  CHATTRADER_BACKEND=127.0.0.1:8000 \
  caddy validate --config /etc/caddy/Caddyfile
sudo systemctl reload-or-restart caddy
```

Caddy obtains and renews the TLS certificate automatically. The browser loads the frontend and calls
`/api/*` on the same origin, preserving `Secure`, `HttpOnly`, and `SameSite=Lax` cookies. Caddy's
`reverse_proxy` upgrades `/api/live/ticks` WebSocket connections and `flush_interval -1` prevents
response buffering; no separate WebSocket server is needed.

6. **Verify health and the WebSocket handshake.**

```bash
curl -fsS https://app.example.com/api/health
curl -fsSI https://app.example.com/
curl -i -N -H "Connection: Upgrade" -H "Upgrade: websocket" \
  -H "Sec-WebSocket-Version: 13" -H "Sec-WebSocket-Key: SGVsbG8sIHdvcmxkIQ==" \
  https://app.example.com/api/live/ticks
```

The last command is a handshake probe; a `101 Switching Protocols` response confirms the upgrade.
Caddy also polls `/api/health` every 30 seconds as an active upstream check.

#### PostgreSQL/Neon requirements

- Create a **free Neon project** and copy the **pooled** connection string (the host containing
  `-pooler`) with `sslmode=require`. Use the direct string only for manual migrations, which this
  project does not run automatically.
- Every non-loopback `DATABASE_URL` must use `sslmode=require` (or `verify-ca`/`verify-full`) in
  production; startup fails otherwise. Install `backend/requirements-postgres.txt` (`psycopg`).
- Tables are created idempotently at startup. **Do not run migration scripts against production**;
  `app/services/migration.py` is an explicit, opt-in tool and is not invoked by the server.
- Neon Free computes scale to zero after five minutes idle and resume in a few hundred milliseconds.
  This does not stop the in-process Bot/Demo workers, but the first database query after idle is
  slower. Free limits (December 2026): 100 CU-hours per project per month, 1 GB storage per project,
  5 GB egress per project. Monitor usage; exceeding a limit suspends compute until the next month.
- Neon Free provides a six-hour instant-restore window and one manual snapshot. Take a snapshot
  before any schema or data change, and keep an off-provider backup of valuable data.

#### Graceful shutdown and persistent data

`systemctl stop chattrader-backend` sends `SIGTERM`; Uvicorn stops accepting connections, the
FastAPI lifespan stops the Bot and pauses Demo without resetting accounts, and the unit allows 30
seconds before a forced stop. Run exactly one worker and one replica. With PostgreSQL, persistence
is managed by Neon; with the SQLite fallback, all four storage paths must be absolute, outside the
checkout, on a persistent volume, and backed up with SQLite's online backup API as described in
`backend/README.md`.

#### Free hosting options (verified December 2026)

The prepared stack runs on any Linux VM with a public IP and inbound WebSocket support. The honest
constraint is that no verified provider offers **always-on compute + WebSockets + persistent storage
+ no credit card + $0** simultaneously:

- **Neon Free (database):** $0, no card reported, 100 projects, pooled connections, scale-to-zero.
  This is the recommended persistent database for any host below.
- **Oracle Cloud Always Free (compute):** 2 × AMD micro (1 GB) or up to 2 OCPU / 12 GB Ampere A1,
  200 GB block storage, always-on and WebSocket-capable. A card is normally required for identity
  verification (not charged unless you upgrade), capacity varies by region, and Oracle may reclaim
  instances that stay below its idle thresholds. Best fit for this Caddy + FastAPI stack if a card
  is acceptable; keep off-host backups.
- **Render Free (compute):** no card, supports WebSockets, but spins down after 15 minutes without
  traffic, cannot attach a persistent disk, and its free Postgres expires after 30 days. With Neon
  it can host a demo, but spin-down stops the in-process Bot/Demo workers, so it is **not suitable
  for continuous automation**.
- **Koyeb Free:** closed to new sign-ups as of late 2026 and requires a card; the free instance
  scales to zero after one hour and cannot use volumes. Not recommended.
- **Self-hosted existing hardware:** the only no-card, always-on option if you already own the
  machine and electricity. Put Caddy in front for TLS and either forward ports or use a tunnel; a
  public hostname/certificate still requires a domain, which is not free.

The free-hosting notes above supersede the earlier generic guidance. No host, public URL, or cloud
account has been configured, and nothing in `deploy/` has been deployed.

### Hosting architecture and limitations (prepared, not yet validated)

The single-origin `deploy/` kit addresses the cookie and WebSocket constraints in principle, but it
has not been run on a public host. These constraints still apply to any deployment:

- **Render free web services sleep.** A free Render web service spins down after inactivity and
  cold-starts on the next request. While asleep the process is stopped, so the in-process Bot and
  Demo workers do **not** run. After a cold start or restart, Bot and Demo are **not** resumed
  automatically; the Bot stops and the Demo pauses, and the user must restart them. Account data is
  preserved (in Neon when `DATABASE_URL` is set), but continuous automation during sleep must not be
  claimed. A worker per user cannot run while the single process is asleep.
- **Process-local workers.** Bot and Demo state lives in the backend process. A restart, redeploy,
  or free-tier sleep interrupts them. Running more than one replica would split state and is
  unsupported; keep exactly one backend worker/replica.
- **Cookies need a single origin.** Session and CSRF cookies are `Secure`, `SameSite=Lax`, and
  `HttpOnly`. Serving the static frontend and the API from different registrable domains breaks
  cookie delivery under modern browser policies. Route frontend assets and `/api/*` through one
  HTTPS origin via a reverse proxy, and set `CORS_ORIGINS` to that exact HTTPS origin (production
  requires at least one entry, even when it is same-origin). Do not rely on `AUTH_COOKIE_DOMAIN` to
  bridge unrelated hosts.
- **Live WebSockets need proxy support.** The live market stream upgrades to WebSocket. It requires
  a host/proxy that forwards `Upgrade`/`Connection` headers and does not buffer the connection.
  Caddy's `reverse_proxy` handles this, but **Vercel rewrites do not proxy WebSocket upgrades**, so a
  Vercel-hosted frontend that rewrites `/api/*` to Render is not sufficient on its own. Terminate
  the WebSocket on the same backend origin, or use a proxy that explicitly supports WebSocket
  upgrades.
- **Single host vs split hosts.** Given the cookie and WebSocket constraints, one host that serves
  both the static frontend and the API on the same HTTPS origin (with Neon as the database when a
  durable managed store is wanted) is simpler and safer than Vercel + Render + Neon. The prepared
  `deploy/Caddyfile` implements this single-origin layout; the Vercel + Render + Neon combination
  remains unvalidated and adds cross-origin cookie and WebSocket failure modes.

## Remaining production decisions

- Choose and provision the host, persistent volume, HTTPS domains, and trusted proxy addresses.
- Arrange off-host SQLite backups and test recovery before storing real user account data.
- Email verification and password reset remain unimplemented; accounts currently use local
  email/password credentials and cannot self-serve a forgotten password.
- Automated browser-level authentication tests and visual regression checks are not yet part of
  the frontend test suite.

## Educational disclaimer

Technical indicators describe **past** price behaviour. They can help you frame questions and manage risk, but they cannot guarantee future results. Chatbot answers, structured reports, and all paper-trading activity are educational only; paper trades use virtual funds. Never treat output from this application as financial advice.
