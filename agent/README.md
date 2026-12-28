# Chattrader local Windows MT5 execution agent

Hosted Render cannot reach a MetaTrader 5 terminal running on your computer. This
agent runs on the same Windows PC as the terminal, keeps your MT5 password out of
Chattrader entirely, and connects outbound over HTTPS to the staging backend.
Without this agent running and configured, the MT5 panel honestly reports
`unavailable` and never claims broker fills or profits.

## Prerequisites (one-time setup, real money stays at your broker)

1. Install MetaTrader 5 from your broker and log in inside the terminal
   (`File > Login to Trade Account`). Start with a **DEMO** account.
2. Install **64-bit Python 3.11-3.13** on Windows (Python 3.12 is verified;
   MetaQuotes' official `MetaTrader5` wheel does not support Python 3.15), then in
   a terminal in this folder run:
   ```bat
   py -3.12 -m pip install -r requirements.txt
   ```
   If the `py` launcher is unavailable, call the 64-bit Python 3.12 executable
   directly: `"%LOCALAPPDATA%\Python\pythoncore-3.12-64\python.exe" -m pip install -r requirements.txt`.
   `start_agent.bat` prefers 64-bit Python 3.12 (then 3.11, then 3.13), verifies
   each candidate exists on disk and imports `MetaTrader5` before selecting it,
   and never installs Python or packages automatically. Run
   `start_agent.bat --select-python` to print the selected interpreter and exit
   without touching MT5.
3. In the private Render dashboard for the staging backend
   (`chattrader-backend-staging-nyim`), add `MT5_AGENT_TOKEN` set to a newly
   generated random secret of at least 24 characters. Optionally add
   `MT5_EXPECTED_LOGIN`, `MT5_EXPECTED_SERVER` and `MT5_MAGIC` to bind orders to
   one exact account. Do **not** put this token in `render.yaml` or commit it.
   If you update environment variables through the Render API instead, always
   GET the full existing list first and PUT the merged list back; replacing the
   list with only the new key deletes `DATABASE_URL`, `AUTH_SECRET` and CORS
   settings.
4. Copy `.env.example` to `.env` in this folder and set `MT5_AGENT_TOKEN` to the
   **exact same** value. `.env` is gitignored. Optionally set
   `MT5_TERMINAL_PATH` (for example `C:\Program Files\MetaTrader 5\terminal64.exe`)
   and `MT5_EXPECTED_LOGIN` / `MT5_EXPECTED_SERVER` / `MT5_MAGIC` to bind to one
   exact terminal and account. `CHATTRADER_API_URL` defaults to the staging Render backend.

## Start / stop

- **Check terminal first:** `py -3.12 mt5_local_agent.py --check` (read-only; prints
  broker login, server, DEMO/LIVE type, balance and equity; sends no orders). Use
  the same 64-bit Python 3.11-3.13 interpreter where you installed the package.
- **Start:** double-click `start_agent.bat` (which selects that interpreter, runs
  `--check` first, then polls). Keep both the MT5 terminal and the agent window
  running.
- **Stop:** press `Ctrl+C` in the agent window, or double-click `stop_agent.bat`.

The agent writes a local `agent.log` (gitignored). It never prints or stores the
token, your MT5 password, PIN or OTP. Transient DNS failures, connection resets,
timeouts, HTTP edge errors and truncated (`IncompleteRead`) response bodies are
discarded and retried with bounded jittered exponential backoff on fresh
connections; 401/403 and `agent_not_configured` are never retried.

## How trading decisions are authorized

* `DEMO` is the default. The backend and the agent both verify the broker account
  trade mode before any order; DEMO mode refuses to trade on a real-money account.
* `LIVE` stays disabled until you explicitly submit the exact broker login and
  server plus `ENABLE LIVE TRADING` in the Chattrader MT5 panel (only possible
  when the terminal is logged in to a real-money account). Live authorization is
  stored per user on the hosted backend, and auto-trading never starts itself.
* Every order uses completed candles, validated symbol contract specs, fresh
  quotes, equity-based fixed-fraction sizing, stop-loss/take-profit and broker
  deal-history confirmation before it is recorded as executed.
* **Emergency stop** in the panel immediately blocks new orders. Closing the agent
  or terminal also stops execution (the backend then reports `unavailable`).

## Separation of balances

MT5 broker balance/equity/P/L, customer deposits, withdrawal requests and
paper-trading cash live in separate tables and are never combined or displayed
as one number. Customer deposits are never treated as owner broker profit, and
unrealized profit is never withdrawable.
