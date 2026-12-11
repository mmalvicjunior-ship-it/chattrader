"""Persistence for the educational paper-trading simulator.

SQLite is the default and needs no configuration. When DATABASE_URL is set the
same tables are created in PostgreSQL, scoped by ``(user_id, namespace)``.
No database details are exposed through the HTTP API.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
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

SCHEMA_VERSION = 3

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
_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: _SCHEMA_SQL,
    2: (_ACCOUNT_EPOCH_MIGRATION,),
    3: _IDEMPOTENCY_MIGRATION,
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
)

_paper_schema = SchemaInitializer("paper")


def reset_paper_schema_cache() -> None:
    """Test helper: allow re-running DDL after a schema is dropped and recreated."""
    _paper_schema.reset()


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
                if (
                    statement == _ACCOUNT_EPOCH_MIGRATION
                    and "account_epoch" in _account_state_columns(connection)
                ):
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
