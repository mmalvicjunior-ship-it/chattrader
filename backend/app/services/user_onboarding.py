"""Per-user Connect Your Market Platform onboarding state (additive).

One row per authenticated Chattrader user records only the onboarding
choice: which platform was selected, which platform (if any) completed a
genuinely verified read-only connection, and whether the user skipped the
setup. The store keeps no provider credential, account identifier or
balance of any kind — connection verification itself lives in the provider
registry / account-connection layer, and this table only remembers the
resulting choice so it survives normal sign-outs and sign-ins.

The table is additive: ``CREATE TABLE IF NOT EXISTS`` on the same auth
database used by :mod:`app.services.auth_storage` (SQLite by default,
PostgreSQL in the configured schema when ``DATABASE_URL`` is set). Existing
users, sessions, balances, paper trades and provider connections are
preserved; nothing is dropped or altered.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.services.auth_storage import resolve_auth_db_path
from app.services.database import (
    SchemaInitializer,
    connect_postgres,
    database_key,
    using_postgres,
)

_SQLITE_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS user_onboarding (
        user_id INTEGER PRIMARY KEY,
        status TEXT NOT NULL DEFAULT 'pending',
        selected_provider_id TEXT,
        connected_provider_id TEXT,
        connected_at TEXT,
        skipped_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
)

_PG_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS user_onboarding (
        user_id BIGINT PRIMARY KEY,
        status TEXT NOT NULL DEFAULT 'pending',
        selected_provider_id TEXT,
        connected_provider_id TEXT,
        connected_at TEXT,
        skipped_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
)

_pg_schema = SchemaInitializer("user-onboarding")

ONBOARDING_STATUSES = ("pending", "skipped", "completed")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_dict(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    if isinstance(row, dict):
        data = dict(row)
    else:
        data = {key: row[key] for key in row.keys()}
    data["user_id"] = int(data["user_id"])
    return data


class UserOnboardingStore:
    """SQLite- or PostgreSQL-backed per-user onboarding choices."""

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

    def get_for_user(self, user_id: int) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT user_id, status, selected_provider_id, "
                "connected_provider_id, connected_at, skipped_at, "
                "created_at, updated_at "
                "FROM user_onboarding WHERE user_id = ?",
                (int(user_id),),
            ).fetchone()
        return _row_to_dict(row)

    def record_selection(self, user_id: int, provider_id: str) -> dict[str, Any]:
        """Remember the chosen platform without changing completion state."""
        now = _utc_now_iso()
        with self._write_lock:
            with self._connection() as connection:
                connection.execute(
                    "INSERT INTO user_onboarding "
                    "(user_id, status, selected_provider_id, connected_provider_id, "
                    "connected_at, skipped_at, created_at, updated_at) "
                    "VALUES (?, 'pending', ?, NULL, NULL, NULL, ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET "
                    "selected_provider_id = excluded.selected_provider_id, "
                    "updated_at = excluded.updated_at",
                    (int(user_id), provider_id, now, now),
                )
        result = self.get_for_user(user_id)
        assert result is not None
        return result

    def record_skip(self, user_id: int) -> dict[str, Any]:
        """Mark onboarding skipped, unless this user already completed it."""
        existing = self.get_for_user(user_id)
        if existing is not None and existing.get("status") == "completed":
            return existing
        if existing is not None and existing.get("status") == "skipped":
            return existing
        now = _utc_now_iso()
        with self._write_lock:
            with self._connection() as connection:
                connection.execute(
                    "INSERT INTO user_onboarding "
                    "(user_id, status, selected_provider_id, connected_provider_id, "
                    "connected_at, skipped_at, created_at, updated_at) "
                    "VALUES (?, 'skipped', NULL, NULL, NULL, ?, ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET "
                    "status = 'skipped', "
                    "skipped_at = excluded.skipped_at, "
                    "updated_at = excluded.updated_at",
                    (int(user_id), now, now, now),
                )
        result = self.get_for_user(user_id)
        assert result is not None
        return result

    def record_disconnect(self, user_id: int) -> dict[str, Any]:
        """Clear a verified connection, returning onboarding to ``pending``.

        The platform selection is preserved so the user can reconnect the
        same platform (or pick another) without re-choosing. Disconnecting
        when nothing is connected is a harmless no-op that still returns
        the current (pending) row.
        """
        now = _utc_now_iso()
        with self._write_lock:
            with self._connection() as connection:
                connection.execute(
                    "INSERT INTO user_onboarding "
                    "(user_id, status, selected_provider_id, connected_provider_id, "
                    "connected_at, skipped_at, created_at, updated_at) "
                    "VALUES (?, 'pending', NULL, NULL, NULL, NULL, ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET "
                    "status = 'pending', "
                    "connected_provider_id = NULL, "
                    "connected_at = NULL, "
                    "updated_at = excluded.updated_at",
                    (int(user_id), now, now),
                )
        result = self.get_for_user(user_id)
        assert result is not None
        return result

    def record_connected(self, user_id: int, provider_id: str) -> dict[str, Any]:
        """Mark onboarding completed after a genuinely verified connection."""
        now = _utc_now_iso()
        with self._write_lock:
            with self._connection() as connection:
                connection.execute(
                    "INSERT INTO user_onboarding "
                    "(user_id, status, selected_provider_id, connected_provider_id, "
                    "connected_at, skipped_at, created_at, updated_at) "
                    "VALUES (?, 'completed', ?, ?, ?, NULL, ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET "
                    "status = 'completed', "
                    "selected_provider_id = excluded.selected_provider_id, "
                    "connected_provider_id = excluded.connected_provider_id, "
                    "connected_at = excluded.connected_at, "
                    "skipped_at = NULL, "
                    "updated_at = excluded.updated_at",
                    (int(user_id), provider_id, provider_id, now, now, now),
                )
        result = self.get_for_user(user_id)
        assert result is not None
        return result


_store_lock = threading.RLock()
_store: UserOnboardingStore | None = None
_store_key: Any = None


def get_user_onboarding_store() -> UserOnboardingStore:
    """Return a store for the current AUTH_DB_PATH or DATABASE_URL target."""
    global _store, _store_key
    key: Any = database_key() if using_postgres() else str(resolve_auth_db_path())
    with _store_lock:
        if _store is None or _store_key != key:
            _store = UserOnboardingStore()
            _store_key = key
        return _store


def reset_user_onboarding_state() -> None:
    """Test helper: forget the cached store so env changes take effect."""
    global _store, _store_key
    with _store_lock:
        _store = None
        _store_key = None
    _pg_schema.reset()
