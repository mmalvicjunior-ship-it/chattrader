# Backend

Python/FastAPI service that supplies market data, technical-analysis calculations, a local educational chatbot, structured multi-timeframe reports, plain-language explanations, a virtual paper-trading foundation, and a deterministic automated paper-trading robot.

## Layout

| Path | Responsibility |
| --- | --- |
| `app/main.py` | FastAPI application, CORS, router registration |
| `app/api/` | HTTP endpoints (health, market data, analysis, chat, paper trading, automated bot) |
| `app/indicators/` | Pure Pandas calculations: moving averages, RSI, MACD, volume MA, relative volume, ATR, historical volatility |
| `app/analysis/` | Support/resistance, trend, candlestick patterns, volume/volatility interpretation, explanations |
| `app/data/` | Free market-data access plus clearly labelled demo fallback |
| `app/integrations/` | Future-compatible read-only/demo snapshot adapter boundary; no account, order, or broker methods |
| `app/models/` | Pydantic request/response schemas |
| `app/services/` | Analysis orchestration, local chat engine, evidence/report builders, multi-timeframe aggregation, paper-trading logic, deterministic automated bot (`bot_trading.py`), and SQLite persistence (`paper_storage.py`) |
| `tests/` | Pytest unit and API tests |

## Data policy

- Primary source: a free public Yahoo Finance chart endpoint accessed with Python's standard library — **no API key and no paid plan**.
- Offline fallback: deterministic, clearly labelled **simulated demo data** so the UI and calculations remain testable without network access. Responses always report `source: "live"` or `source: "demo"`.
- The chat engine is entirely local and deterministic: no API key, paid AI service, external model, or network call is required beyond the existing free/demo OHLCV layer.
- Nothing here places orders, opens positions, accesses a live account, or contacts a broker.

## Setup

```powershell
cd backend
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

## Run

```powershell
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

For production, configure the required variables from `.env.example` through
the host's secret/configuration manager, mount persistent storage outside the
application checkout, then run `python run_production.py` from `backend/`.
The launcher binds one Uvicorn worker, disables reload, and trusts forwarded
headers only from `TRUSTED_PROXY_IPS`. Put a TLS-terminating reverse proxy in
front of the backend; do not expose the backend port directly to the internet.
Production startup validates secrets, HTTPS origins, trusted proxy addresses,
and distinct external database paths before importing API modules that create
SQLite-backed services.

**Render deployments:** Render terminates traffic at its own managed proxy
and publishes no fixed inbound proxy IP range, so `TRUSTED_PROXY_IPS` cannot
be listed there (and `*` remains forbidden). Set exactly one proxy mode:

```text
AUTH_RENDER_PROXY_MODE=true        # instead of TRUSTED_PROXY_IPS on Render
```

In this mode Uvicorn keeps `proxy_headers` off (it never rewrites the
connection peer from forwarding headers). For login throttling only, the
application resolves the client IP itself: Render appends the connecting
client's address to `X-Forwarded-For` without clearing caller-supplied
values, so only the **rightmost** entry is used; caller-controlled entries to
its left are ignored. `CF-Connecting-IP` / `True-Client-Ip` (set by the edge
in front of Render) must agree with that entry when present. Missing,
duplicated, malformed, over-long, or disagreeing header values fall back to
the shared connection peer, so rotating spoofed values cannot mint fresh
throttle identities. Enable this mode **only** when the service is reachable
exclusively through Render ingress — never on a directly exposed host, where
a caller could supply the rightmost value itself. Setting `RENDER=true`
(Render-provided) without any proxy mode fails startup with this guidance.

**Temporary staging client-IP audit (measurement only):** before trusting
per-IP throttling in production, verify on a staging Render service that the
rightmost `X-Forwarded-For` entry actually equals `CF-Connecting-IP` there.
Set all three variables **on the staging service only**:

```text
AUTH_RENDER_PROXY_MODE=true
STAGING_CLIENT_IP_AUDIT=1
STAGING_CLIENT_IP_AUDIT_SECRET=<random staging-only secret, at least 16 chars>
```

Login attempts then emit one structured `staging_client_ip_audit` log line
(login path only, no endpoint) containing only booleans, entry counts, enums
(`resolved_source`, `fallback_reason`), and truncated HMAC-SHA256 hashes
(`hash_rightmost`, `hash_cf`, `hash_peer`) keyed by the staging secret — never
raw IP addresses, secrets, credentials, cookies, or tokens. The audit is
inactive unless the flag is exactly `1` **and** the secret is set;
`RENDER=true` alone never activates it. After verification, remove the
instrumentation and unset both staging variables (see the cleanup note in
`app/api/auth.py`). This audit measures header consistency; it does not
change the trusted-IP resolution strategy.

Render's web-service proxy is unrelated to the separate bot worker process
below; the worker coordinates through the database on its own host.
For a static frontend, route `/api` through the HTTPS reverse proxy to the
backend on the same origin; an unmodified `index.html` uses its hosting origin
when the API URL placeholder has not been injected. If frontend and backend
use different origins, inject the HTTPS backend URL into the meta tag at
deployment and list the frontend origin in `CORS_ORIGINS`. The Node static
server rejects an explicitly configured non-HTTPS API origin in production.

## Test

```powershell
python -m pytest -q
```

Tests use deterministic OHLCV fixtures, patch the market-data provider for API checks, and use
temporary SQLite databases for paper trading. They do not call live market APIs and never touch
the real application database. Chat tests also replace paper-account methods with guards that fail
if a chat turn calls buy, sell, reset, or snapshot.

## API endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/health` | Liveness and version |
| GET | `/api/market/data` | OHLCV candles for a symbol/interval/range |
| GET | `/api/analysis` | Indicators, patterns, volume, timeframe-aware volatility, levels, trend, explanations |
| POST | `/api/chat` | Grounded educational answer with structured evidence and optional multi-timeframe report |
| GET | `/api/paper/account` | Virtual account snapshot |
| POST | `/api/paper/trade` | Simulated buy/sell |
| POST | `/api/paper/reset` | Reset virtual account |
| GET | `/api/bot/status` | Bot status, marked session P/L, activity, account snapshot |
| POST | `/api/bot/start` | Start one automated virtual session |
| POST | `/api/bot/stop` | Stop the bot manually |
| GET | `/api/bot/session` | Current or most recent session |
| GET | `/api/bot/history` | Completed in-memory sessions and activity |
| POST | `/api/bot/settings` | Change loss limit and/or stop policy; omitted fields keep their saved values |

Query parameters and response shapes are documented interactively at <http://127.0.0.1:8000/docs>.
Chart data requests use the existing bounded 7.5-second maximum provider budget
(or a lower configured limit), below the frontend's eight-second request timeout.
Deriv retries one transient transport failure inside that same deadline; it does
not retry invalid requests or provider rejections. Freshness is measured from the
newest candle timestamp, not from when the request completed. Market and analysis
responses flag stale history explicitly, and stale snapshots are excluded from
unified comparable-market results and bot decisions.

## Chat and multi-timeframe reports (Phase 4)

`POST /api/chat` accepts a natural-language `message` with optional `symbol`, `interval`, `range`,
and `conversation_id` context. The parser extracts symbols, intervals, and ranges where possible,
disambiguates a timeframe from a history range, asks a follow-up when a symbol is missing, and
refuses out-of-scope requests such as trade placement, broker access, live accounts, guaranteed
predictions, and price targets. Definitions of RSI, MACD, moving averages, candlestick patterns,
volume, volatility, trend, and support/resistance are answered without requiring market data; a
phrase like "What is a trend?" asks for a definition, while "What is the trend?" asks about the
selected chart.

Follow-up questions reuse the most recent chart context for the same `conversation_id`, while a
symbol, interval, or range typed into the current question (or supplied as explicit API context)
always wins. Responses include `resolved_symbol`, `resolved_interval`, `resolved_range`, and
`context_inferred` so the UI can show exactly which context was used, plus `follow_up_questions`
for natural next questions. Analysis failures return a grounded clarification instead of an
internal error or stack trace.

Grounded answers reuse `build_analysis()` and add a structured report containing:

- `evidence`: items categorised as `bullish`, `bearish`, `neutral`, `conflicting`, or `informational`, each with a `source_field` and `interval`.
- `source_label`: an explicit `live` or `demo` provenance statement.
- `uncertainty` (`low`/`moderate`/`high`) and `data_quality` (`complete`/`limited`/`unavailable`) with `data_notes`.
- The shared educational disclaimer; no answer claims certainty or gives a trading instruction.

Single-timeframe requests accept `1m`, `5m`, `15m`, `30m`, `1h`, `4h`, `1d`, `1wk`, and `1mo`.
Multi-timeframe comparisons use the approved set `1h`, `4h`, `1d`, and `1wk`. The `4h` view is
created by aggregating `1h` OHLCV candles locally; no unsupported provider interval is requested.
Every interval keeps its own report and label, and indicator/volatility values from different
intervals are never treated as directly comparable.

Conversation state is capped at 12 messages per conversation and 100 conversations, held only in
process memory, and cleared on restart. `reset_conversations()` exists for tests; no chat text is
written to disk. `app/integrations/trading_app_adapter.py` provides a minimal read-only snapshot
protocol and a local demo implementation for future external-app compatibility; it has no account,
order, position, or broker capability.

Example requests:

```json
{ "message": "What is the trend for AAPL?" }
{ "message": "Explain RSI on the 1h chart", "symbol": "AAPL", "interval": "1h" }
{ "message": "Compare timeframes for MSFT" }
{ "message": "What is a doji candle?" }
```

## Additive analysis fields and methodology

`build_analysis(frame, interval="1d")` retains every Phase 1/2 field and adds:

| Field | Contents |
| --- | --- |
| `patterns` | Newest-first detections (`name`, `time`, `direction`, `explanation`, `strength`, `rule`), `count`, `method`, `disclaimer`; capped at 25 |
| `volume` | `observation`, `volume_ma`, `relative_volume`, `trend`, `price_relation`, `method`, `detail` |
| `volatility` | `interval`, `annualization_periods`, `classification`, `atr`, `atr_percent`, `historical_volatility`, `method`, `detail` |
| `volume_ma`, `relative_volume`, `atr`, `historical_volatility` | JSON series of `{time, value}` points aligned to the OHLCV index |

### Candlestick rules

`body = |close - open|`, `span = high - low`, `upper = high - max(open, close)`, and
`lower = min(open, close) - low`. Doji uses `body <= 10% of span` and needs only one valid
candle. Hammer/shooting star use `body <= 35% of span`, a dominant shadow at least twice the
body, and an opposite shadow no larger than half the body. Engulfing/harami require two valid
candles and stars require three; a morning star's small middle body must lie wholly at or below
the first body's midpoint, and an evening star's at or above it. Invalid, non-finite, or
incomplete candles are skipped. Duplicate timestamps keep the last valid candle, then candles
are sorted chronologically, so a timestamp cannot produce duplicate pattern cards or markers.
Pattern times without an explicit offset are treated as UTC. Strength labels are emitted only
when the documented ratio thresholds are met.

### Volume rules

Volume MA is a simple moving average. `relative_volume = volume / volume MA`. The latest reading
is classified as `unusually_high` (`>=2.0`), `above_average` (`>=1.2`), `normal` (`>=0.8`),
`below_average` (`>0.5`), or `unusually_low` (`<=0.5`). Missing, zero, or non-finite volume
returns `observation: "unavailable"` with `null` metrics; no ratio is inferred.

### Timeframe-aware volatility rules

ATR is standard Wilder-smoothed `max(high-low, |high-prev_close|, |low-prev_close|)`. The first
ATR is the SMA of the first `period` finite true ranges (`period=14` by default); later values
use `(previous ATR x (period-1) + current true range) / period`. A missing or non-finite true
range produces `NaN` and restarts the seed, so a new ATR appears only after another full valid
window. ATR% is `ATR / close x 100` and is classified using percentile ranks from the same interval's ATR%
history: `<=33rd` is low, `<=66th` is moderate, and higher is high. At least 30 valid readings
are required, otherwise the classification is `insufficient`. Historical volatility is the
rolling sample standard deviation of log returns, annualized with the interval's own basis:

| Interval | Approximate bars/year |
| --- | ---: |
| `1m` | 98,280 |
| `5m` | 19,656 |
| `15m` | 6,552 |
| `30m` | 3,276 |
| `1h` | 1,638 |
| `4h` | 409 |
| `1d` | 252 |
| `1wk` | 52 |
| `1mo` | 12 |

These are documentation constants for regular sessions, not live market data. The `4h` basis is
used only for candles aggregated locally from `1h` OHLCV data. Values from different intervals are
never treated as equivalent. All explanations describe past behaviour and are not predictions or
trading instructions.

### Market-data cache

`get_ohlcv()` uses a short-lived in-process cache (`MARKET_DATA_CACHE_SECONDS = 10.0`) keyed by
the normalized symbol, interval, and range. The market and analysis endpoints therefore share
one provider load for identical requests. Concurrent identical callers wait on a single-flight
event instead of duplicating provider traffic. Both live and demo results are cached briefly;
provider errors still fall back to labelled demo data. Every caller receives a deep DataFrame
copy, so one endpoint cannot mutate data used by another. A caller using `allow_demo=False`
never receives a cached demo frame; it rechecks the provider and raises if the provider fails.
No database or external cache service is involved.

## Automated paper trading

`app/services/bot_trading.py` owns one lock-protected session. `start()` validates the symbol,
interval, range, and risk settings, snapshots virtual equity, and launches one daemon thread.
The thread waits on a stop event between evaluations, so request handlers are never blocked by an
endless loop. `stop()` is idempotent: it sets the event, archives the session, and joins the
thread briefly. Concurrent starts are rejected with HTTP 409; only one session can exist.
New sessions stay `Starting` until a fresh, complete provider-backed evaluation succeeds.
Session status then reports `last_evaluated_at` and the latest valid strategy result (`last_signal`,
including its action, score, candle time, and reasons).

Live chart subscriptions keep retrying transient provider or backend disconnects with a capped
backoff while the chart remains active. A recovered validated tick clears the prior stream error;
unsupported market selections still stop explicitly instead of retrying.

Each evaluation calls `get_ohlcv()`, validates at least 30 fresh OHLCV rows, reuses
`build_analysis()` and `build_evidence_items()`, then applies a fixed 9-check strategy. Hard
blockers are a non-uptrend classification, a bearish pattern in the latest three candles, high or
insufficient volatility, or missing indicators. Mixed (conflicting) bullish/bearish evidence is a
score deduction that withholds the agreement confirmation, not an automatic blocker. At least 7
checks must agree (6 of 8 when volume is unavailable) before a long-only simulated buy is
submitted through `PaperTradingAccount.buy()`. Exits use `sell()` when trend/momentum/RSI or
bearish evidence reverses. Each candle is processed once, entries have a 60-second cooldown, and
caps of 2 open positions and 4 entries per session prevent runaway virtual orders. Every entry,
exit, and rejection includes a plain-language explanation in capped in-memory activity.

Temporary market-data failures pause entries without stopping the worker. The worker keeps
retrying through the short market-data cache and resumes only after fresh, complete data from the
selected provider passes validation. Demo fallback data is displayed and logged but can never
trigger a paper trade. Deriv and Kraken keep independent provider selections and failure paths.

Session P/L is marked to market from realized account P/L at session start plus current
unrealized P/L; the latest analysed close is used for the bot symbol. The configurable virtual
loss limit is $1.00-$1.50 (default $1.50). At the limit the bot enters `Risk Limit Reached`,
stops new entries, optionally closes only its own simulated quantity, and requires a manual
restart. The counter is never silently reset. A limit is not a guarantee: gaps and the
no-slippage simulation can change real results.

Session records and activity live only in process memory and clear on restart; a restart never
resumes the bot. Virtual trades and balances remain in the existing SQLite database. No broker,
account login, trading API key, deposit, withdrawal, leverage, or real order path exists.

## Paper-trading storage

Paper-trading state is stored in SQLite at `backend/data/paper_trading.sqlite3` by default (schema version 3 adds request-idempotency records while retaining the account epoch). Set `PAPER_TRADING_DB_PATH` to relocate it; relative paths are resolved from the backend directory, independent of the current working directory. Schema upgrades are additive and preserve existing rows. `POST /api/paper/trade` accepts an optional `idempotency_key`; retries with the same key and payload return the original response, while reusing a key for another payload returns HTTP 409. Trades, idempotency records, and resets are transactionally protected. `GET /api/paper/account?mark_prices=true` uses timestamped public one-minute prices only when their candle timestamps are no more than five minutes old; stale or unavailable marks leave equity and unrealized P/L unavailable rather than substituting a fill or demo price. Marks are read-only and are never written to SQLite. Available balance is cash, equity is cash plus marked open-position value, and total P/L combines realized and unrealized P/L. All fills are simulated. No credentials or API keys are read by the backend.

## Production storage, shutdown, and recovery

Production requires absolute paths outside this checkout for `AUTH_DB_PATH`,
`USER_DATA_ROOT`, `PAPER_TRADING_DB_PATH`, and `DEMO_SIMULATION_DB_PATH`. The
three top-level database files must be distinct and outside `USER_DATA_ROOT`.
Configure all four under a mounted persistent volume. New user Paper and Demo
databases are created separately under `USER_DATA_ROOT/user-<id>/`; the
pre-authentication personal Paper database is never imported. Application startup does not resume a Bot or Demo worker. Graceful shutdown
signals active Bot workers and waits up to 20 seconds for bounded provider
requests to finish, then pauses Demo workers without resetting their separate
account ledgers. A worker that does not stop is reported as an incomplete
shutdown. The process-local workers and locks require exactly one backend
worker and one application replica.

The local account system supports registration, login/logout, scrypt password
hashing, expiring sessions, CSRF protection, and login throttling. Email
verification and password reset are not implemented; no email service is
configured or required.

Back up every database independently: the auth database, the three top-level
files, and all `*.sqlite3` files below `USER_DATA_ROOT`. Use SQLite's online
backup API rather than copying the main file and WAL files separately while
the application is running. Example for one existing database:

```python
from pathlib import Path
import hashlib
import sqlite3

source_path = Path("/var/lib/chattrader/auth.sqlite3")
backup_path = Path("/safe-backups/auth.sqlite3")
backup_path.parent.mkdir(parents=True, exist_ok=True)
backup_path.open("xb").close()
source = sqlite3.connect(source_path.resolve().as_uri() + "?mode=ro", uri=True)
backup = sqlite3.connect(backup_path)
try:
    source.backup(backup)
    if backup.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise RuntimeError("Backup integrity check failed.")
finally:
    backup.close()
    source.close()
digest = hashlib.sha256()
with backup_path.open("rb") as handle:
    for block in iter(lambda: handle.read(1024 * 1024), b""):
        digest.update(block)
print(digest.hexdigest())
```

Store backups outside the application volume and verify each backup's SHA-256
and `PRAGMA integrity_check`. To recover, stop the application, retain the
current database files as a separate backup, restore only a verified file to
its matching configured path, then verify integrity and account state before
restarting. Never restore a Demo database as Paper data or reset an account as
a recovery shortcut.

## Hosting feasibility

Render's official free web-service plan uses an ephemeral filesystem and
cannot attach persistent disks; its free Postgres expires after 30 days. It is
not suitable for this app's SQLite account persistence. Oracle Cloud documents
Always Free compute and block storage, but notes capacity constraints and that
idle instances may be reclaimed; account signup commonly requires a payment
card. It may work for a hobby deployment if resources are available, but is
not a dependable production guarantee. A self-hosted always-on machine with
tested off-host backups is the only no-hosting-fee option in the current
SQLite design. No host has been selected or configured.

## Persistent bot worker (separate process)

The autonomous paper bot can run as its own long-lived process, independent
of the API server and of any browser:

```
# API process (e.g. Vercel): durable intent only, never spawns the bot thread
BOT_EXECUTION_MODE=external

# Worker process (always-on host): owns execution per account
DATABASE_URL=... python run_bot_worker.py            # all active accounts
DATABASE_URL=... python run_bot_worker.py --user-id 23
python run_bot_worker.py --db-path path.sqlite3      # one SQLite account file
```

Coordination is through the durable `bot_state` row (schema v5) beside each
paper ledger — no in-memory coupling between the processes:

* the API writes START/STOP/settings intent with a compare-and-swap on
  `state_version`; explicit STOP is durable (`Stopping`, finalised to
  `Stopped` by the worker) so a restart cannot resurrect a stopped session;
* the worker atomically claims a per-account lease (`owner_id` +
  `lease_expires_at`); exactly one worker owns an account, concurrent
  claimants lose cleanly; graceful shutdown releases the lease, a hard kill
  lets it expire (30s TTL) and the next worker recovers the same session;
* before every simulated order the owning worker re-checks lease, session
  id, durable status, and the processed candle, so STOPs and takeovers
  persisted by other processes prevent duplicate fills. Browser closure and
  API restarts do not interrupt the worker.

Hosting honesty (checked December 2026): no genuinely always-on, free **and**
cardless hosted option was found. Render's free web services (no card) spin
down after ~15 idle minutes; Railway's free credit sleeps and is limited;
Fly.io's lasting $5/month allowance requires a payment card (trial otherwise);
PythonAnywhere's free plan has no always-on tasks; Oracle Cloud Always Free
VMs and the GCP/AWS free tiers are always-on but require a card for signup
verification. A sleeping/suspended free service does **not** provide
continuous autonomous operation — trading pauses until it wakes. The worker
is therefore deployable unchanged on any always-on machine you control (your
own PC/VM, a VPS, or an Oracle Always Free VM if you accept its card check)
without disrupting the current Vercel API. No host has been selected or
configured, and nothing has been deployed.

When `DATABASE_URL` points at PostgreSQL/Neon, local disk persistence is not
required. A single-origin Caddy + FastAPI deployment kit (Caddyfile, systemd
unit, and environment template, with one Uvicorn worker and active health
checks) is prepared under `deploy/`; see the top-level README section
"Single-origin deployment: Caddy + FastAPI + PostgreSQL/Neon". Nothing has been
deployed.
