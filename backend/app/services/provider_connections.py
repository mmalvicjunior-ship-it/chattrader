"""Per-user existing-account connection registry (masked recognition only).

Every row belongs to exactly one authenticated Chattrader user. The store
keeps only a keyed hash of the provider account identifier plus a safely
masked display string — provider passwords, API tokens and API secrets are
never written here (they are verified once in memory by the integration
layer and then discarded), and balances are never stored or returned.

The table is additive: ``CREATE TABLE IF NOT EXISTS`` on the same auth
database used by :mod:`app.services.auth_storage` (SQLite by default,
PostgreSQL in the configured schema when ``DATABASE_URL`` is set). Existing
Neon/SQLite data is preserved; nothing is dropped or altered.
"""

from __future__ import annotations

import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.services.auth_storage import hash_token, resolve_auth_db_path
from app.services.database import (
    SchemaInitializer,
    connect_postgres,
    database_key,
    using_postgres,
)

_SQLITE_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS provider_connections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        provider_id TEXT NOT NULL,
        account_key_hash TEXT NOT NULL,
        masked_identifier TEXT NOT NULL,
        display_name TEXT NOT NULL,
        account_type TEXT NOT NULL DEFAULT 'unknown',
        currency TEXT,
        is_active INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        last_verified_at TEXT NOT NULL,
        UNIQUE (user_id, provider_id, account_key_hash)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_provider_connections_user "
    "ON provider_connections(user_id)",
)

_PG_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS provider_connections (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        provider_id TEXT NOT NULL,
        account_key_hash TEXT NOT NULL,
        masked_identifier TEXT NOT NULL,
        display_name TEXT NOT NULL,
        account_type TEXT NOT NULL DEFAULT 'unknown',
        currency TEXT,
        is_active INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        last_verified_at TEXT NOT NULL,
        UNIQUE (user_id, provider_id, account_key_hash)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_provider_connections_user "
    "ON provider_connections(user_id)",
)

_pg_schema = SchemaInitializer("provider-connections")
_LEADING_ALPHA = re.compile(r"^[A-Za-z]{1,6}")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def account_key_hash(provider_id: str, raw_identifier: str) -> str:
    """Keyed hash of a raw provider identifier; the raw value is never stored."""
    return hash_token(f"provider-connection:{provider_id}:{raw_identifier}")


def mask_account_identifier(raw_identifier: str) -> str:
    """Mask an account identifier, keeping only a type prefix and last 4."""
    text = str(raw_identifier or "").strip()
    if len(text) <= 4:
        return "••••"
    match = _LEADING_ALPHA.match(text)
    prefix = match.group(0) if match and len(text) > 8 else ""
    return f"{prefix}••••{text[-4:]}"


def _row_to_dict(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    if isinstance(row, dict):
        data = dict(row)
    else:
        data = {key: row[key] for key in row.keys()}
    data["id"] = int(data["id"])
    data["user_id"] = int(data["user_id"])
    data["is_active"] = bool(int(data["is_active"]))
    return data


class ProviderConnectionStore:
    """SQLite- or PostgreSQL-backed masked account connections."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._postgres = using_postgres()
        self.db_path = None if self._postgres else resolve_auth_db_path(db_path)
        self._write_lock = threading.RLock()

    @contextmanager
    def _connection(self) -> Iterator[Any]:
        if self._postgres:
            connection = connect_postgres()
            try:
                _pg_schema.ensure(_PG_SCHEMA_SQL, connection)
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()
            return
        assert self.db_path is not None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                for statement in _SQLITE_SCHEMA_SQL:
                    connection.execute(statement)
            try:
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        finally:
            connection.close()

    def initialize(self) -> None:
        """Create the additive table if needed; never touches existing data."""
        with self._connection():
            pass

    def list_for_user(self, user_id: int) -> list[dict[str, Any]]:
        with self._write_lock:
            with self._connection() as connection:
                rows = connection.execute(
                    "SELECT id, user_id, provider_id, account_key_hash, "
                    "masked_identifier, display_name, account_type, currency, "
                    "is_active, created_at, updated_at, last_verified_at "
                    "FROM provider_connections WHERE user_id = ? "
                    "ORDER BY provider_id, is_active DESC, created_at, id",
                    (int(user_id),),
                ).fetchall()
        return [d for d in (_row_to_dict(r) for r in rows) if d is not None]

    def get_for_user(self, user_id: int, connection_id: int) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT id, user_id, provider_id, account_key_hash, "
                "masked_identifier, display_name, account_type, currency, "
                "is_active, created_at, updated_at, last_verified_at "
                "FROM provider_connections WHERE user_id = ? AND id = ?",
                (int(user_id), int(connection_id)),
            ).fetchone()
        return _row_to_dict(row)

    def upsert(
        self,
        user_id: int,
        *,
        provider_id: str,
        key_hash: str,
        masked_identifier: str,
        display_name: str,
        account_type: str,
        currency: str | None,
    ) -> dict[str, Any]:
        """Insert or refresh one owned connection and make it the active one."""
        now = _utc_now_iso()
        with self._write_lock:
            with self._connection() as connection:
                connection.execute(
                    "INSERT INTO provider_connections "
                    "(user_id, provider_id, account_key_hash, masked_identifier, "
                    "display_name, account_type, currency, is_active, created_at, "
                    "updated_at, last_verified_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?) "
                    "ON CONFLICT(user_id, provider_id, account_key_hash) DO UPDATE SET "
                    "masked_identifier = excluded.masked_identifier, "
                    "display_name = excluded.display_name, "
                    "account_type = excluded.account_type, "
                    "currency = excluded.currency, "
                    "is_active = 1, "
                    "updated_at = excluded.updated_at, "
                    "last_verified_at = excluded.last_verified_at",
                    (
                        int(user_id),
                        provider_id,
                        key_hash,
                        masked_identifier,
                        display_name,
                        account_type,
                        currency,
                        now,
                        now,
                        now,
                    ),
                )
                row = connection.execute(
                    "SELECT id FROM provider_connections WHERE user_id = ? "
                    "AND provider_id = ? AND account_key_hash = ?",
                    (int(user_id), provider_id, key_hash),
                ).fetchone()
                connection_id = int(row["id"])
                connection.execute(
                    "UPDATE provider_connections SET is_active = 0 "
                    "WHERE user_id = ? AND provider_id = ? AND id != ?",
                    (int(user_id), provider_id, connection_id),
                )
                connection.execute(
                    "UPDATE provider_connections SET updated_at = ? "
                    "WHERE user_id = ? AND provider_id = ? AND id != ?",
                    (now, int(user_id), provider_id, connection_id),
                )
        result = self.get_for_user(user_id, connection_id)
        assert result is not None
        return result

    def activate(self, user_id: int, connection_id: int) -> dict[str, Any] | None:
        """Make one of the caller's own connections active for its provider."""
        existing = self.get_for_user(user_id, connection_id)
        if existing is None:
            return None
        now = _utc_now_iso()
        with self._write_lock:
            with self._connection() as connection:
                connection.execute(
                    "UPDATE provider_connections SET is_active = 0, updated_at = ? "
                    "WHERE user_id = ? AND provider_id = ?",
                    (now, int(user_id), existing["provider_id"]),
                )
                connection.execute(
                    "UPDATE provider_connections SET is_active = 1, updated_at = ? "
                    "WHERE user_id = ? AND id = ?",
                    (now, int(user_id), int(connection_id)),
                )
        return self.get_for_user(user_id, connection_id)

    def disconnect(self, user_id: int, connection_id: int) -> bool:
        """Delete one of the caller's own connections. True when removed."""
        with self._write_lock:
            with self._connection() as connection:
                cursor = connection.execute(
                    "DELETE FROM provider_connections "
                    "WHERE user_id = ? AND id = ?",
                    (int(user_id), int(connection_id)),
                )
                return int(getattr(cursor, "rowcount", 0) or 0) > 0


_store_lock = threading.RLock()
_store: ProviderConnectionStore | None = None
_store_key: Any = None


def get_provider_connection_store() -> ProviderConnectionStore:
    """Return a store for the current AUTH_DB_PATH or DATABASE_URL target."""
    global _store, _store_key
    key: Any = database_key() if using_postgres() else str(resolve_auth_db_path())
    with _store_lock:
        if _store is None or _store_key != key:
            _store = ProviderConnectionStore()
            _store_key = key
        return _store


def reset_provider_connection_state() -> None:
    """Test helper: forget the cached store so env changes take effect."""
    global _store, _store_key
    with _store_lock:
        _store = None
        _store_key = None
    _pg_schema.reset()
