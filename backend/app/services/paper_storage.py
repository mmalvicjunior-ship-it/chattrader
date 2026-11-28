"""SQLite persistence for the educational paper-trading simulator.

Only the Python standard library is used. The database lives in a dedicated
runtime data directory by default and can be relocated with PAPER_TRADING_DB_PATH.
No database details are exposed through the HTTP API.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

# backend/app/services/paper_storage.py -> parents[2] is the backend directory.
_BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = _BACKEND_DIR / "data" / "paper_trading.sqlite3"

SCHEMA_VERSION = 2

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
)

# Each key is the version produced by its statements. Migrations are additive and
# must never drop or rewrite existing user data.
_ACCOUNT_EPOCH_MIGRATION = (
    "ALTER TABLE account_state ADD COLUMN account_epoch INTEGER NOT NULL DEFAULT 1"
)
_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: _SCHEMA_SQL,
    2: (_ACCOUNT_EPOCH_MIGRATION,),
}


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


def ensure_account_row(connection: sqlite3.Connection, starting_balance: float) -> None:
    """Insert the one account-state row on first use; never overwrite saved data."""
    with connection:
        row = connection.execute("SELECT id FROM account_state WHERE id = 1").fetchone()
        if row is None:
            connection.execute(
                "INSERT INTO account_state "
                "(id, starting_balance, cash, realized_pnl, last_price_source, "
                " next_trade_id, account_epoch, updated_at) "
                "VALUES (1, ?, ?, 0, 'demo', 1, 1, ?)",
                (float(starting_balance), float(starting_balance), utc_now()),
            )


@contextmanager
def connect(db_path: str | os.PathLike[str] | None = None) -> Iterator[sqlite3.Connection]:
    """Yield an initialized connection. Caller controls its business transaction."""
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
