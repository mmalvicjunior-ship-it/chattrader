"""Persistence for the educational paper-trading simulator.

SQLite is the default and needs no configuration. When DATABASE_URL is set the
same tables are created in PostgreSQL, scoped by ``(user_id, namespace)``.
No database details are exposed through the HTTP API.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from app.services.database import (
    SchemaInitializer,
    connect_postgres,
    using_postgres,
)

# backend/app/services/paper_storage.py -> parents[2] is the backend directory.
_BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = _BACKEND_DIR / "data" / "paper_trading.sqlite3"

SCHEMA_VERSION = 12

_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS account_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        starting_balance REAL NOT NULL CHECK (starting_balance >= 0),
        cash REAL NOT NULL CHECK (cash >= 0),
        realized_pnl REAL NOT NULL DEFAULT 0,
        last_price_source TEXT NOT NULL DEFAULT 'demo',
        next_trade_id INTEGER NOT NULL DEFAULT 1,
        account_epoch INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS positions (
        symbol TEXT PRIMARY KEY,
        quantity REAL NOT NULL CHECK (quantity > 0),
        average_entry_price REAL NOT NULL CHECK (average_entry_price > 0),
        last_price REAL NOT NULL CHECK (last_price > 0),
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trades (
        id INTEGER PRIMARY KEY,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
        quantity REAL NOT NULL CHECK (quantity > 0),
        price REAL NOT NULL CHECK (price > 0),
        realized_pnl REAL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_trades_created_at ON trades(created_at)",
    """
    CREATE TABLE IF NOT EXISTS paper_requests (
        idempotency_key TEXT NOT NULL,
        account_epoch INTEGER NOT NULL,
        payload_hash TEXT NOT NULL,
        response_json TEXT NOT NULL,
        trade_id INTEGER,
        created_at TEXT NOT NULL,
        PRIMARY KEY (idempotency_key, account_epoch)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bot_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        owner_id TEXT,
        lease_expires_at TEXT,
        state_version INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS payment_transactions (
        provider TEXT NOT NULL,
        payment_method TEXT NOT NULL DEFAULT 'ecocash' CHECK (payment_method IN ('ecocash', 'card')),
        reference TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('deposit', 'withdrawal')),
        amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
        currency TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL CHECK (status IN ('pending', 'successful', 'failed', 'cancelled')),
        mode TEXT NOT NULL CHECK (mode IN ('sandbox', 'live')),
        client_reference TEXT,
        provider_event_id TEXT UNIQUE,
        failure_code TEXT,
        refund_status TEXT NOT NULL DEFAULT 'none' CHECK (refund_status IN ('none', 'pending', 'successful', 'failed')),
        merchant_owner_user_id INTEGER,
        provider_payment_id TEXT,
        browser_url TEXT,
        poll_url TEXT,
        initiation_status TEXT NOT NULL DEFAULT 'not_initiated' CHECK (initiation_status IN ('not_initiated', 'initiated', 'failed', 'checked')),
        last_provider_status TEXT,
        last_status_check_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (provider, reference),
        UNIQUE (user_id, client_reference)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS payment_events (
        id INTEGER PRIMARY KEY,
        provider TEXT NOT NULL,
        reference TEXT NOT NULL,
        event_type TEXT NOT NULL,
        from_status TEXT,
        to_status TEXT,
        actor TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
)

# Each key is the version produced by its statements. Migrations are additive and
# must never drop or rewrite existing user data.
_ACCOUNT_EPOCH_MIGRATION = (
    "ALTER TABLE account_state ADD COLUMN account_epoch INTEGER NOT NULL DEFAULT 1"
)
_IDEMPOTENCY_MIGRATION = (
    """
    CREATE TABLE IF NOT EXISTS paper_requests (
        idempotency_key TEXT NOT NULL,
        account_epoch INTEGER NOT NULL,
        payload_hash TEXT NOT NULL,
        response_json TEXT NOT NULL,
        trade_id INTEGER,
        created_at TEXT NOT NULL,
        PRIMARY KEY (idempotency_key, account_epoch)
    )
    """,
)
_BOT_STATE_MIGRATION = (
    """
    CREATE TABLE IF NOT EXISTS bot_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
)
_BOT_LEASE_MIGRATION = (
    "ALTER TABLE bot_state ADD COLUMN owner_id TEXT",
    "ALTER TABLE bot_state ADD COLUMN lease_expires_at TEXT",
    "ALTER TABLE bot_state ADD COLUMN state_version INTEGER NOT NULL DEFAULT 0",
)
_PAYMENTS_MIGRATION = (
    """
    CREATE TABLE IF NOT EXISTS payment_transactions (
        provider TEXT NOT NULL,
        reference TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('deposit', 'withdrawal')),
        amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
        currency TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL CHECK (status IN ('pending', 'successful', 'failed', 'cancelled')),
        mode TEXT NOT NULL CHECK (mode IN ('sandbox', 'live')),
        client_reference TEXT,
        provider_event_id TEXT UNIQUE,
        failure_code TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (provider, reference),
        UNIQUE (user_id, client_reference)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS payment_events (
        id INTEGER PRIMARY KEY,
        provider TEXT NOT NULL,
        reference TEXT NOT NULL,
        event_type TEXT NOT NULL,
        from_status TEXT,
        to_status TEXT,
        actor TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
)
_PAYMENT_METHODS_MIGRATION = (
    "ALTER TABLE payment_transactions ADD COLUMN payment_method TEXT NOT NULL DEFAULT 'ecocash' CHECK (payment_method IN ('ecocash', 'card'))",
    "ALTER TABLE payment_transactions ADD COLUMN refund_status TEXT NOT NULL DEFAULT 'none' CHECK (refund_status IN ('none', 'pending', 'successful', 'failed'))",
)
# Additive provider-sandbox fields: no existing payment row is rewritten and no
# paper balance, trade or history row is touched.
_PAYMENT_PROVIDER_MIGRATION = (
    "ALTER TABLE payment_transactions ADD COLUMN merchant_owner_user_id INTEGER",
    "ALTER TABLE payment_transactions ADD COLUMN provider_payment_id TEXT",
    "ALTER TABLE payment_transactions ADD COLUMN browser_url TEXT",
    "ALTER TABLE payment_transactions ADD COLUMN poll_url TEXT",
    "ALTER TABLE payment_transactions ADD COLUMN initiation_status TEXT NOT NULL DEFAULT 'not_initiated'",
    "ALTER TABLE payment_transactions ADD COLUMN last_provider_status TEXT",
    "ALTER TABLE payment_transactions ADD COLUMN last_status_check_at TEXT",
)
# Verified MetaTrader 5 automation records live in their own additive tables.
# They never share balances, positions, trades or cash with paper accounts.
_MT5_TRADING_MIGRATION = (
    "CREATE TABLE IF NOT EXISTS mt5_trading_state ("
    "user_id INTEGER PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS mt5_signals ("
    "signal_key TEXT PRIMARY KEY, user_id INTEGER NOT NULL, symbol TEXT NOT NULL, "
    "timeframe TEXT NOT NULL, direction TEXT NOT NULL, candle_time TEXT NOT NULL, "
    "reason TEXT NOT NULL, indicators_json TEXT NOT NULL, mode TEXT NOT NULL, "
    "created_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS mt5_executions ("
    "client_order_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, mode TEXT NOT NULL, "
    "symbol TEXT NOT NULL, side TEXT NOT NULL, volume REAL NOT NULL, price REAL NOT NULL, "
    "sl REAL NOT NULL, tp REAL NOT NULL, order_ticket INTEGER NOT NULL, "
    "deal_ticket INTEGER NOT NULL, position_ticket INTEGER, broker_login INTEGER NOT NULL, "
    "broker_server TEXT NOT NULL, signal_key TEXT NOT NULL, status TEXT NOT NULL, "
    "created_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_mt5_signals_user ON mt5_signals(user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_mt5_executions_user ON mt5_executions(user_id, created_at)",
)
# Additive payment settlement reporting and withdrawal-management ledger.
# Withdrawal rows are separate from both broker balances and paper accounts.
_WITHDRAWALS_MIGRATION = (
    "ALTER TABLE payment_transactions ADD COLUMN selected_method TEXT",
    "ALTER TABLE payment_transactions ADD COLUMN settlement_status TEXT NOT NULL DEFAULT 'unsettled'",
    "ALTER TABLE payment_transactions ADD COLUMN customer_email TEXT",
    "CREATE TABLE IF NOT EXISTS withdrawal_destinations ("
    "user_id INTEGER NOT NULL, method TEXT NOT NULL, destination_masked TEXT NOT NULL, "
    "verified INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, "
    "PRIMARY KEY (user_id, method))",
    "CREATE TABLE IF NOT EXISTS withdrawal_requests ("
    "request_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, client_request_id TEXT NOT NULL, "
    "method TEXT NOT NULL, destination_masked TEXT NOT NULL, amount_cents INTEGER NOT NULL, "
    "currency TEXT NOT NULL, status TEXT NOT NULL, broker_login INTEGER, "
    "broker_server TEXT, verified_balance_cents INTEGER, provider_reference TEXT, "
    "failure_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
    "UNIQUE (user_id, client_request_id))",
    "CREATE TABLE IF NOT EXISTS withdrawal_events ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL, "
    "from_status TEXT, to_status TEXT NOT NULL, actor TEXT NOT NULL, "
    "note TEXT NOT NULL, provider_event_id TEXT, created_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_withdrawal_requests_user ON withdrawal_requests(user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_withdrawal_events_request ON withdrawal_events(request_id, id)",
)
# Additive queue for the operator-controlled local Windows MT5 execution agent.
# The hosted backend never holds MT5 credentials or simulates fills; it dispatches
# signed jobs to an agent that talks to the real terminal on the operator's PC.
_MT5_AGENT_MIGRATION = (
    "CREATE TABLE IF NOT EXISTS mt5_agent_heartbeats ("
    "agent_id TEXT PRIMARY KEY, last_seen_at TEXT NOT NULL, "
    "jobs_completed INTEGER NOT NULL DEFAULT 0, last_error TEXT)",
    "CREATE TABLE IF NOT EXISTS mt5_agent_jobs ("
    "job_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, kind TEXT NOT NULL, "
    "payload TEXT NOT NULL, status TEXT NOT NULL, result TEXT, "
    "error_code TEXT, error_message TEXT, created_at TEXT NOT NULL, "
    "claimed_at TEXT, completed_at TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_mt5_agent_jobs_status ON mt5_agent_jobs(status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_mt5_agent_jobs_user ON mt5_agent_jobs(user_id, created_at)",
)
# Additive, broker-verified DEMO order preview/confirmation intents.
# Persisting an intent never places an order: only an explicit authenticated,
# CSRF-verified confirmation that atomically claims status='previewed' can do so.
# SQLite INTEGER is a signed 64-bit integer (broker logins exceed 32-bit int).
_MT5_ORDER_INTENTS_MIGRATION = (
    "CREATE TABLE IF NOT EXISTS mt5_order_intents ("
    "intent_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, "
    "client_order_id TEXT NOT NULL, preview_hash TEXT NOT NULL, "
    "confirmation_token_hash TEXT, mode TEXT NOT NULL, symbol TEXT NOT NULL, "
    "side TEXT NOT NULL, timeframe TEXT NOT NULL, volume REAL NOT NULL, "
    "entry_type TEXT NOT NULL, entry_price REAL NOT NULL, bid REAL NOT NULL, "
    "ask REAL NOT NULL, stop_loss REAL NOT NULL, take_profit REAL NOT NULL, "
    "risk_amount REAL NOT NULL, target_risk_budget REAL NOT NULL, "
    "risk_currency TEXT NOT NULL, magic INTEGER NOT NULL, atr REAL, "
    "margin_estimate REAL, reason TEXT NOT NULL, signal_key TEXT NOT NULL, "
    "candle_time TEXT NOT NULL, indicators_json TEXT NOT NULL, "
    "broker_login INTEGER NOT NULL, broker_server TEXT NOT NULL, "
    "account_trade_mode TEXT NOT NULL, account_trade_mode_code INTEGER NOT NULL, "
    "algo_trading_enabled INTEGER, preview_json TEXT NOT NULL, status TEXT NOT NULL, "
    "preview_job_id TEXT, execution_job_id TEXT, order_ticket INTEGER, "
    "deal_ticket INTEGER, position_ticket INTEGER, filled_volume REAL, "
    "actual_price REAL, sl_tp_verified INTEGER, position_snapshot_json TEXT, "
    "result_json TEXT, error_code TEXT, error_message TEXT, created_at TEXT NOT NULL, "
    "expires_at TEXT NOT NULL, confirmed_at TEXT, updated_at TEXT NOT NULL, "
    "completed_at TEXT)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_mt5_order_intents_client_order "
    "ON mt5_order_intents(client_order_id)",
    "CREATE INDEX IF NOT EXISTS idx_mt5_order_intents_user "
    "ON mt5_order_intents(user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_mt5_order_intents_status "
    "ON mt5_order_intents(status, expires_at)",
)
_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: _SCHEMA_SQL,
    2: (_ACCOUNT_EPOCH_MIGRATION,),
    3: _IDEMPOTENCY_MIGRATION,
    4: _BOT_STATE_MIGRATION,
    5: _BOT_LEASE_MIGRATION,
    6: _PAYMENTS_MIGRATION,
    7: _PAYMENT_METHODS_MIGRATION,
    8: _PAYMENT_PROVIDER_MIGRATION,
    9: _MT5_TRADING_MIGRATION,
    10: _WITHDRAWALS_MIGRATION,
    11: _MT5_AGENT_MIGRATION,
    12: _MT5_ORDER_INTENTS_MIGRATION,
}

# PostgreSQL schema. A single account row per (user_id, namespace); the SQLite
# backend keeps its historical single-row file layout. DOUBLE PRECISION
# preserves the existing float arithmetic exactly.
_PG_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS accounts (
        user_id INTEGER NOT NULL,
        namespace TEXT NOT NULL,
        starting_balance DOUBLE PRECISION NOT NULL CHECK (starting_balance >= 0),
        cash DOUBLE PRECISION NOT NULL CHECK (cash >= 0),
        realized_pnl DOUBLE PRECISION NOT NULL DEFAULT 0,
        last_price_source TEXT NOT NULL DEFAULT 'demo',
        next_trade_id INTEGER NOT NULL DEFAULT 1,
        account_epoch INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (user_id, namespace)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS positions (
        user_id INTEGER NOT NULL,
        namespace TEXT NOT NULL,
        symbol TEXT NOT NULL,
        quantity DOUBLE PRECISION NOT NULL CHECK (quantity > 0),
        average_entry_price DOUBLE PRECISION NOT NULL CHECK (average_entry_price > 0),
        last_price DOUBLE PRECISION NOT NULL CHECK (last_price > 0),
        updated_at TEXT NOT NULL,
        PRIMARY KEY (user_id, namespace, symbol)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trades (
        user_id INTEGER NOT NULL,
        namespace TEXT NOT NULL,
        id INTEGER NOT NULL,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
        quantity DOUBLE PRECISION NOT NULL CHECK (quantity > 0),
        price DOUBLE PRECISION NOT NULL CHECK (price > 0),
        realized_pnl DOUBLE PRECISION,
        created_at TEXT NOT NULL,
        PRIMARY KEY (user_id, namespace, id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_trades_created_at ON trades(created_at)",
    """
    CREATE TABLE IF NOT EXISTS paper_requests (
        user_id INTEGER NOT NULL,
        namespace TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        account_epoch INTEGER NOT NULL,
        payload_hash TEXT NOT NULL,
        response_json TEXT NOT NULL,
        trade_id INTEGER,
        created_at TEXT NOT NULL,
        PRIMARY KEY (user_id, namespace, idempotency_key, account_epoch)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bot_state (
        user_id INTEGER NOT NULL,
        namespace TEXT NOT NULL,
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        owner_id TEXT,
        lease_expires_at TEXT,
        state_version INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, namespace)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS payment_transactions (
        provider TEXT NOT NULL,
        payment_method TEXT NOT NULL DEFAULT 'ecocash' CHECK (payment_method IN ('ecocash', 'card')),
        reference TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('deposit', 'withdrawal')),
        amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
        currency TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL CHECK (status IN ('pending', 'successful', 'failed', 'cancelled')),
        mode TEXT NOT NULL CHECK (mode IN ('sandbox', 'live')),
        client_reference TEXT,
        provider_event_id TEXT,
        failure_code TEXT,
        refund_status TEXT NOT NULL DEFAULT 'none' CHECK (refund_status IN ('none', 'pending', 'successful', 'failed')),
        merchant_owner_user_id INTEGER,
        provider_payment_id TEXT,
        browser_url TEXT,
        poll_url TEXT,
        initiation_status TEXT NOT NULL DEFAULT 'not_initiated',
        last_provider_status TEXT,
        last_status_check_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (provider, reference),
        UNIQUE (user_id, client_reference)
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_payment_provider_event ON payment_transactions(provider_event_id) WHERE provider_event_id IS NOT NULL",
    "ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS payment_method TEXT NOT NULL DEFAULT 'ecocash'",
    "ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS refund_status TEXT NOT NULL DEFAULT 'none'",
    "ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS merchant_owner_user_id INTEGER",
    "ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS provider_payment_id TEXT",
    "ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS browser_url TEXT",
    "ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS poll_url TEXT",
    "ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS initiation_status TEXT NOT NULL DEFAULT 'not_initiated'",
    "ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS last_provider_status TEXT",
    "ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS last_status_check_at TEXT",
    """
    CREATE TABLE IF NOT EXISTS payment_events (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        provider TEXT NOT NULL,
        reference TEXT NOT NULL,
        event_type TEXT NOT NULL,
        from_status TEXT,
        to_status TEXT,
        actor TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    # Existing PostgreSQL tables gain the lease/version columns additively.
    "ALTER TABLE bot_state ADD COLUMN IF NOT EXISTS owner_id TEXT",
    "ALTER TABLE bot_state ADD COLUMN IF NOT EXISTS lease_expires_at TEXT",
    "ALTER TABLE bot_state ADD COLUMN IF NOT EXISTS state_version INTEGER NOT NULL DEFAULT 0",
    # Verified MT5 trading state, signals and executions; separate from paper.
    """
    CREATE TABLE IF NOT EXISTS mt5_trading_state (
        user_id INTEGER PRIMARY KEY,
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mt5_signals (
        signal_key TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        symbol TEXT NOT NULL,
        timeframe TEXT NOT NULL,
        direction TEXT NOT NULL,
        candle_time TEXT NOT NULL,
        reason TEXT NOT NULL,
        indicators_json TEXT NOT NULL,
        mode TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mt5_executions (
        client_order_id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        mode TEXT NOT NULL,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL,
        volume DOUBLE PRECISION NOT NULL,
        price DOUBLE PRECISION NOT NULL,
        sl DOUBLE PRECISION NOT NULL,
        tp DOUBLE PRECISION NOT NULL,
        order_ticket BIGINT NOT NULL,
        deal_ticket BIGINT NOT NULL,
        position_ticket BIGINT,
        broker_login BIGINT NOT NULL,
        broker_server TEXT NOT NULL,
        signal_key TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mt5_signals_user ON mt5_signals(user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_mt5_executions_user ON mt5_executions(user_id, created_at)",
    # Additive settlement reporting columns and withdrawal ledger (Postgres).
    "ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS selected_method TEXT",
    "ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS settlement_status TEXT NOT NULL DEFAULT 'unsettled'",
    "ALTER TABLE payment_transactions ADD COLUMN IF NOT EXISTS customer_email TEXT",
    """
    CREATE TABLE IF NOT EXISTS withdrawal_destinations (
        user_id INTEGER NOT NULL,
        method TEXT NOT NULL,
        destination_masked TEXT NOT NULL,
        verified INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        PRIMARY KEY (user_id, method)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS withdrawal_requests (
        request_id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        client_request_id TEXT NOT NULL,
        method TEXT NOT NULL,
        destination_masked TEXT NOT NULL,
        amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
        currency TEXT NOT NULL,
        status TEXT NOT NULL,
        broker_login INTEGER,
        broker_server TEXT,
        verified_balance_cents INTEGER,
        provider_reference TEXT,
        failure_code TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (user_id, client_request_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS withdrawal_events (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        request_id TEXT NOT NULL,
        from_status TEXT,
        to_status TEXT NOT NULL,
        actor TEXT NOT NULL,
        note TEXT NOT NULL,
        provider_event_id TEXT,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_withdrawal_requests_user ON withdrawal_requests(user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_withdrawal_events_request ON withdrawal_events(request_id, id)",
    # Additive local MT5 execution agent job queue (Postgres).
    """
    CREATE TABLE IF NOT EXISTS mt5_agent_heartbeats (
        agent_id TEXT PRIMARY KEY,
        last_seen_at TEXT NOT NULL,
        jobs_completed INTEGER NOT NULL DEFAULT 0,
        last_error TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mt5_agent_jobs (
        job_id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        kind TEXT NOT NULL,
        payload TEXT NOT NULL,
        status TEXT NOT NULL,
        result TEXT,
        error_code TEXT,
        error_message TEXT,
        created_at TEXT NOT NULL,
        claimed_at TEXT,
        completed_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mt5_agent_jobs_status ON mt5_agent_jobs(status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_mt5_agent_jobs_user ON mt5_agent_jobs(user_id, created_at)",
    # Additive DEMO order previews and confirmation intents (Postgres).
    """
    CREATE TABLE IF NOT EXISTS mt5_order_intents (
        intent_id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        client_order_id TEXT NOT NULL,
        preview_hash TEXT NOT NULL,
        confirmation_token_hash TEXT,
        mode TEXT NOT NULL,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL,
        timeframe TEXT NOT NULL,
        volume DOUBLE PRECISION NOT NULL,
        entry_type TEXT NOT NULL,
        entry_price DOUBLE PRECISION NOT NULL,
        bid DOUBLE PRECISION NOT NULL,
        ask DOUBLE PRECISION NOT NULL,
        stop_loss DOUBLE PRECISION NOT NULL,
        take_profit DOUBLE PRECISION NOT NULL,
        risk_amount DOUBLE PRECISION NOT NULL,
        target_risk_budget DOUBLE PRECISION NOT NULL,
        risk_currency TEXT NOT NULL,
        magic INTEGER NOT NULL,
        atr DOUBLE PRECISION,
        margin_estimate DOUBLE PRECISION,
        reason TEXT NOT NULL,
        signal_key TEXT NOT NULL,
        candle_time TEXT NOT NULL,
        indicators_json TEXT NOT NULL,
        broker_login BIGINT NOT NULL,
        broker_server TEXT NOT NULL,
        account_trade_mode TEXT NOT NULL,
        account_trade_mode_code INTEGER NOT NULL,
        algo_trading_enabled INTEGER,
        preview_json TEXT NOT NULL,
        status TEXT NOT NULL,
        preview_job_id TEXT,
        execution_job_id TEXT,
        order_ticket BIGINT,
        deal_ticket BIGINT,
        position_ticket BIGINT,
        filled_volume DOUBLE PRECISION,
        actual_price DOUBLE PRECISION,
        sl_tp_verified INTEGER,
        position_snapshot_json TEXT,
        result_json TEXT,
        error_code TEXT,
        error_message TEXT,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        confirmed_at TEXT,
        updated_at TEXT NOT NULL,
        completed_at TEXT
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_mt5_order_intents_client_order ON mt5_order_intents(client_order_id)",
    "CREATE INDEX IF NOT EXISTS idx_mt5_order_intents_user ON mt5_order_intents(user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_mt5_order_intents_status ON mt5_order_intents(status, expires_at)",
    # Broker logins exceed 32-bit INTEGER on MetaQuotes-Demo (e.g. 5060880221).
    # Widen only when still narrower; never drop data or reset the table.
    """
    DO $$
    BEGIN
        IF EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'mt5_executions'
              AND column_name = 'broker_login'
              AND data_type <> 'bigint'
        ) THEN
            ALTER TABLE mt5_executions ALTER COLUMN broker_login TYPE BIGINT;
        END IF;
    END $$
    """,
)

_paper_schema = SchemaInitializer("paper")


def reset_paper_schema_cache() -> None:
    """Test helper: allow re-running DDL after a schema is dropped and recreated."""
    _paper_schema.reset()


def ensure_schema_initialized() -> None:
    """Make the active database/schema ready for paper/bot access.

    Every ``connect()`` call already runs the idempotent, advisory-locked DDL
    before it yields a connection, so this is a deliberate startup barrier:
    long-lived bot workers call it once before they discover accounts or claim
    a lease, and the API calls it during lifespan. It never resets or drops
    anything — it only runs ``CREATE ... IF NOT EXISTS`` and additive
    ``ALTER ... ADD COLUMN IF NOT EXISTS`` statements. With the SQLite default
    each per-user file is initialized when it is first opened, so there is
    nothing to prepare globally here.
    """
    if not using_postgres():
        return
    with connect() as _connection:
        # Entering connect() is the initialization: it calls
        # _paper_schema.ensure(_PG_SCHEMA_SQL, connection) before yielding.
        return None


def utc_now() -> str:
    """Consistent UTC ISO-8601 timestamp used by every persisted record."""
    return datetime.now(timezone.utc).isoformat()


def resolve_db_path(db_path: str | os.PathLike[str] | None = None) -> Path:
    """Resolve a database path independently of the process working directory.

    Absolute paths are used as-is. Relative overrides are anchored to the backend
    directory, so running uvicorn from a different folder still finds the same DB.
    """
    if db_path is None:
        configured = os.getenv("PAPER_TRADING_DB_PATH")
        candidate = Path(configured) if configured else DEFAULT_DB_PATH
    else:
        candidate = Path(db_path)

    candidate = candidate.expanduser()
    if not candidate.is_absolute():
        candidate = _BACKEND_DIR / candidate
    return candidate.resolve()


def _account_state_columns(connection: sqlite3.Connection) -> set[str]:
    return {str(row[1]) for row in connection.execute("PRAGMA table_info(account_state)")}


def initialize_database(connection: sqlite3.Connection) -> None:
    """Create or migrate the schema in place, preserving any existing rows."""
    with connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_meta ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        row = connection.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        current_version = int(row[0]) if row else 0

        if current_version > SCHEMA_VERSION:
            raise RuntimeError(
                "Paper-trading database was created by a newer version of this application."
            )

        for version in range(current_version + 1, SCHEMA_VERSION + 1):
            for statement in _MIGRATIONS[version]:
                # A version-0 database may already have the newest columns; all
                # migration statements remain additive and idempotent.
                upper = statement.upper()
                if "ADD COLUMN" in upper:
                    table_match = re.search(r"ALTER TABLE\s+(\w+)", upper)
                    column_match = re.search(r"ADD COLUMN\s+(\w+)", upper)
                    if table_match and column_match:
                        table = table_match.group(1).lower()
                        column = column_match.group(1).lower()
                        existing = {
                            str(row[1]).lower()
                            for row in connection.execute(f"PRAGMA table_info({table})")
                        }
                        if column in existing:
                            continue
                connection.execute(statement)
            connection.execute(
                "INSERT INTO schema_meta (key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(version),),
            )


def ensure_account_row(
    connection: Any,
    starting_balance: float,
    *,
    postgres: bool = False,
    user_id: int = 0,
    namespace: str = "paper",
) -> None:
    """Insert the account row on first use; never overwrite saved data."""
    with connection:
        if postgres:
            connection.execute(
                "INSERT INTO accounts "
                "(user_id, namespace, starting_balance, cash, realized_pnl, "
                " last_price_source, next_trade_id, account_epoch, updated_at) "
                "VALUES (?, ?, ?, ?, 0, 'demo', 1, 1, ?) "
                "ON CONFLICT (user_id, namespace) DO NOTHING",
                (
                    int(user_id),
                    namespace,
                    float(starting_balance),
                    float(starting_balance),
                    utc_now(),
                ),
            )
            return
        row = connection.execute("SELECT id FROM account_state WHERE id = 1").fetchone()
        if row is None:
            # Concurrent first-use connections may race here. The CHECK/PRIMARY
            # KEY constraint keeps a single row; ignoring the loser preserves
            # whichever balance was committed first.
            connection.execute(
                "INSERT OR IGNORE INTO account_state "
                "(id, starting_balance, cash, realized_pnl, last_price_source, "
                " next_trade_id, account_epoch, updated_at) "
                "VALUES (1, ?, ?, 0, 'demo', 1, 1, ?)",
                (float(starting_balance), float(starting_balance), utc_now()),
            )


@contextmanager
def connect(
    db_path: str | os.PathLike[str] | None = None,
    *,
    postgres: bool | None = None,
) -> Iterator[Any]:
    """Yield an initialized connection. Caller controls its business transaction.

    ``postgres`` lets a long-lived account pin the backend it was created with.
    Without it, a process that changed ``DATABASE_URL`` at runtime could open a
    PostgreSQL connection for a SQLite account (or vice versa).
    """
    use_postgres = using_postgres() if postgres is None else bool(postgres)
    if use_postgres:
        connection = connect_postgres()
        try:
            _paper_schema.ensure(_PG_SCHEMA_SQL, connection)
            yield connection
        finally:
            connection.close()
        return

    path = resolve_db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        initialize_database(connection)
        yield connection
    finally:
        connection.close()


def _lease_expiry(ttl_seconds: float) -> tuple[str, str]:
    now = datetime.now(timezone.utc)
    expires = now + timedelta(seconds=max(1.0, float(ttl_seconds)))
    return now.isoformat(), expires.isoformat()


def load_bot_state_record(
    db_path: str | os.PathLike[str] | None = None,
    *,
    postgres: bool = False,
    user_id: int = 0,
    namespace: str = "paper",
) -> dict[str, Any] | None:
    """Return payload + lease + optimistic-concurrency version for one account.

    ``state_version`` starts at 0 for a missing row and is incremented by every
    save. Coordination writers save with ``expected_version`` so a stale writer
    (for example a worker whose session was just stopped via the API) fails
    its compare-and-swap instead of overwriting newer durable intent.
    """
    with connect(db_path, postgres=postgres) as connection:
        if postgres:
            row = connection.execute(
                "SELECT payload, owner_id, lease_expires_at, state_version, updated_at "
                "FROM bot_state WHERE user_id = ? AND namespace = ?",
                (int(user_id), str(namespace)),
            ).fetchone()
        else:
            row = connection.execute(
                "SELECT payload, owner_id, lease_expires_at, state_version, updated_at "
                "FROM bot_state WHERE id = 1"
            ).fetchone()
    if row is None:
        return None
    data = dict(row)
    payload: Any = None
    try:
        parsed = json.loads(data.get("payload") or "")
        payload = parsed if isinstance(parsed, dict) else None
    except (TypeError, ValueError):
        payload = None
    return {
        "payload": payload,
        "owner_id": data.get("owner_id"),
        "lease_expires_at": data.get("lease_expires_at"),
        "state_version": int(data.get("state_version") or 0),
        "updated_at": data.get("updated_at"),
    }


def load_bot_state(
    db_path: str | os.PathLike[str] | None = None,
    *,
    postgres: bool = False,
    user_id: int = 0,
    namespace: str = "paper",
) -> dict[str, Any] | None:
    """Return the persisted bot-state payload for one paper account, if any.

    The payload is the bot service's own JSON snapshot (settings, current and
    archived sessions, activity, counters). It is stored beside the paper
    ledger it belongs to: one row in the SQLite file, or one
    ``(user_id, namespace)`` row in PostgreSQL, so accounts never share state.
    A missing or malformed payload is treated as "no saved bot state".
    """
    record = load_bot_state_record(
        db_path, postgres=postgres, user_id=user_id, namespace=namespace
    )
    return None if record is None else record["payload"]


def save_bot_state(
    payload: dict[str, Any],
    db_path: str | os.PathLike[str] | None = None,
    *,
    postgres: bool = False,
    user_id: int = 0,
    namespace: str = "paper",
    expected_version: int | None = None,
) -> bool:
    """Persist one bot-state payload, replacing only that account's own row.

    With ``expected_version`` the save is a compare-and-swap: it succeeds only
    when the stored version still matches, increments the version, and returns
    False (writing nothing) when another writer moved first. Without it (the
    historical single-process path) the save is unconditional. Both forms
    return True on success.
    """
    encoded = json.dumps(payload, separators=(",", ":"), default=str)
    updated_at = utc_now()
    with connect(db_path, postgres=postgres) as connection:
        with connection:
            if postgres:
                if expected_version is None:
                    connection.execute(
                        "INSERT INTO bot_state "
                        "(user_id, namespace, payload, updated_at, state_version) "
                        "VALUES (?, ?, ?, ?, 1) "
                        "ON CONFLICT (user_id, namespace) DO UPDATE SET "
                        "payload = excluded.payload, updated_at = excluded.updated_at, "
                        "state_version = bot_state.state_version + 1",
                        (int(user_id), str(namespace), encoded, updated_at),
                    )
                    return True
                cursor = connection.execute(
                    "UPDATE bot_state SET payload = ?, updated_at = ?, "
                    "state_version = state_version + 1 "
                    "WHERE user_id = ? AND namespace = ? AND state_version = ?",
                    (encoded, updated_at, int(user_id), str(namespace), int(expected_version)),
                )
                if cursor.rowcount == 1:
                    return True
                if int(expected_version) != 0:
                    return False
                cursor = connection.execute(
                    "INSERT INTO bot_state "
                    "(user_id, namespace, payload, updated_at, state_version) "
                    "VALUES (?, ?, ?, ?, 1) ON CONFLICT (user_id, namespace) DO NOTHING",
                    (int(user_id), str(namespace), encoded, updated_at),
                )
                return cursor.rowcount == 1
            if expected_version is None:
                connection.execute(
                    "INSERT INTO bot_state (id, payload, updated_at, state_version) "
                    "VALUES (1, ?, ?, 1) "
                    "ON CONFLICT(id) DO UPDATE SET "
                    "payload = excluded.payload, updated_at = excluded.updated_at, "
                    "state_version = bot_state.state_version + 1",
                    (encoded, updated_at),
                )
                return True
            cursor = connection.execute(
                "UPDATE bot_state SET payload = ?, updated_at = ?, "
                "state_version = state_version + 1 WHERE id = 1 AND state_version = ?",
                (encoded, updated_at, int(expected_version)),
            )
            if cursor.rowcount == 1:
                return True
            if int(expected_version) != 0:
                return False
            cursor = connection.execute(
                "INSERT OR IGNORE INTO bot_state (id, payload, updated_at, state_version) "
                "VALUES (1, ?, ?, 1)",
                (encoded, updated_at),
            )
            return cursor.rowcount == 1


def acquire_bot_lease(
    db_path: str | os.PathLike[str] | None = None,
    *,
    owner_id: str,
    ttl_seconds: float = 30.0,
    postgres: bool = False,
    user_id: int = 0,
    namespace: str = "paper",
) -> bool:
    """Atomically claim the bot lease for one account when it is free/expired.

    Exactly one caller wins: the conditional update only applies when there is
    no owner, the caller already owns it, or the stored lease has expired
    (ISO-8601 UTC timestamps compare lexicographically). Returns True for the
    single winner; every concurrent loser returns False and writes nothing.
    """
    now_iso, expires_iso = _lease_expiry(ttl_seconds)
    with connect(db_path, postgres=postgres) as connection:
        with connection:
            if postgres:
                cursor = connection.execute(
                    "INSERT INTO bot_state "
                    "(user_id, namespace, payload, updated_at, owner_id, "
                    " lease_expires_at, state_version) "
                    "VALUES (?, ?, '', ?, ?, ?, 0) "
                    "ON CONFLICT (user_id, namespace) DO UPDATE SET "
                    "owner_id = EXCLUDED.owner_id, "
                    "lease_expires_at = EXCLUDED.lease_expires_at "
                    "WHERE bot_state.owner_id IS NULL "
                    "OR bot_state.owner_id = EXCLUDED.owner_id "
                    "OR bot_state.lease_expires_at IS NULL "
                    "OR bot_state.lease_expires_at < ?",
                    (
                        int(user_id),
                        str(namespace),
                        now_iso,
                        str(owner_id),
                        expires_iso,
                        now_iso,
                    ),
                )
                return cursor.rowcount == 1
            connection.execute(
                "INSERT OR IGNORE INTO bot_state "
                "(id, payload, updated_at, owner_id, lease_expires_at, state_version) "
                "VALUES (1, '', ?, NULL, NULL, 0)",
                (now_iso,),
            )
            cursor = connection.execute(
                "UPDATE bot_state SET owner_id = ?, lease_expires_at = ? "
                "WHERE id = 1 AND (owner_id IS NULL OR owner_id = ? "
                "OR lease_expires_at IS NULL OR lease_expires_at < ?)",
                (str(owner_id), expires_iso, str(owner_id), now_iso),
            )
            return cursor.rowcount == 1


def renew_bot_lease(
    db_path: str | os.PathLike[str] | None = None,
    *,
    owner_id: str,
    ttl_seconds: float = 30.0,
    postgres: bool = False,
    user_id: int = 0,
    namespace: str = "paper",
) -> bool:
    """Extend the lease only while this caller is still the recorded owner."""
    _now_iso, expires_iso = _lease_expiry(ttl_seconds)
    with connect(db_path, postgres=postgres) as connection:
        with connection:
            if postgres:
                cursor = connection.execute(
                    "UPDATE bot_state SET lease_expires_at = ? "
                    "WHERE user_id = ? AND namespace = ? AND owner_id = ?",
                    (expires_iso, int(user_id), str(namespace), str(owner_id)),
                )
            else:
                cursor = connection.execute(
                    "UPDATE bot_state SET lease_expires_at = ? "
                    "WHERE id = 1 AND owner_id = ?",
                    (expires_iso, str(owner_id)),
                )
            return cursor.rowcount == 1


def release_bot_lease(
    db_path: str | os.PathLike[str] | None = None,
    *,
    owner_id: str,
    postgres: bool = False,
    user_id: int = 0,
    namespace: str = "paper",
) -> None:
    """Release the lease only when this caller still owns it (no-op otherwise)."""
    with connect(db_path, postgres=postgres) as connection:
        with connection:
            if postgres:
                connection.execute(
                    "UPDATE bot_state SET owner_id = NULL, lease_expires_at = NULL "
                    "WHERE user_id = ? AND namespace = ? AND owner_id = ?",
                    (int(user_id), str(namespace), str(owner_id)),
                )
            else:
                connection.execute(
                    "UPDATE bot_state SET owner_id = NULL, lease_expires_at = NULL "
                    "WHERE id = 1 AND owner_id = ?",
                    (str(owner_id),),
                )


def list_bot_state_scopes(
    db_path: str | os.PathLike[str] | None = None,
    *,
    postgres: bool = False,
) -> list[tuple[int, str]]:
    """List (user_id, namespace) scopes that have a bot_state row (PostgreSQL)."""
    if not postgres:
        return [(0, "paper")]
    with connect(db_path, postgres=True) as connection:
        rows = connection.execute(
            "SELECT user_id, namespace FROM bot_state ORDER BY user_id, namespace"
        ).fetchall()
    return [(int(row["user_id"]), str(row["namespace"])) for row in rows]
