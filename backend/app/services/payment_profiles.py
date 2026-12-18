"""Additive owner payment profile and customer payment summary storage.

The owner profile is deliberately tiny and separate from every customer
account: one row per authorised owner, keyed by the authenticated user id,
holding only a normalised EcoCash phone number. The full number is never
returned by an API; responses expose a masked suffix only. The store keeps no
PIN, OTP, password, card number, expiry, CVV, gateway credential, balance or
trade state.

Card network readiness is *not* stored here. It is derived each request from
the existing payment capability registry's environment-derived booleans, so
the UI can show configuration/sandbox/availability honestly without exposing
any operator value. The customer summary reads only the signed-in user's own
payment-ledger rows; it never queries by another identity.

The table is additive: ``CREATE TABLE IF NOT EXISTS`` on the same auth database
used by :mod:`app.services.auth_storage` (SQLite by default, PostgreSQL in the
configured schema when ``DATABASE_URL`` is set). Existing users, sessions,
balances, paper trades and payment records are preserved.
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.auth import AuthUser
from app.services.auth_storage import (
    get_auth_store,
    normalize_email,
    resolve_auth_db_path,
)
from app.services.database import (
    SchemaInitializer,
    connect_postgres,
    database_key,
    using_postgres,
)

OWNER_EMAIL_ENV = "CHATTRADER_OWNER_EMAIL"
# The repository owner's account. It is a public identity, not a credential;
# operators can override it with CHATTRADER_OWNER_EMAIL without a code change.
DEFAULT_OWNER_EMAIL = "mmalvicjunior@gmail.com"

_SQLITE_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS owner_payment_profiles (
        user_id INTEGER PRIMARY KEY,
        ecocash_number TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
)

_PG_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS owner_payment_profiles (
        user_id BIGINT PRIMARY KEY,
        ecocash_number TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
)

_pg_schema = SchemaInitializer("payment-profiles")

_PHONE_ALLOWED = re.compile(r"^[+()\-\s0-9]+$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def configured_owner_email() -> str:
    """Return the single authorised owner email, normalised for comparison."""
    return normalize_email(os.getenv(OWNER_EMAIL_ENV) or DEFAULT_OWNER_EMAIL)


def is_owner(user: AuthUser) -> bool:
    """True only for the configured owner account, never for customers."""
    owner = configured_owner_email()
    return bool(owner) and normalize_email(user.email) == owner


def resolve_owner_user_id() -> int | None:
    """Return the authorised owner's user id when that account exists.

    Payment rows record this id at initiation so a customer transaction is
    tied to the exact merchant profile selected by server configuration.
    Customers cannot influence the value, and an owner who has not registered
    yet leaves it unset (payments still stay unavailable until sandbox mode).
    """
    account = get_auth_store().find_user_by_email(configured_owner_email())
    return int(account["id"]) if account else None


def normalize_ecocash_number(value: Any) -> str | None:
    """Validate and normalise an owner-supplied EcoCash number.

    Only phone characters are accepted. This deliberately rejects anything
    resembling a PIN, OTP, password or card detail without naming those values
    in storage. Passing ``None`` or an empty string clears the saved number.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if not _PHONE_ALLOWED.fullmatch(text):
        raise ValueError("Enter a phone number using digits and phone formatting only.")
    digits = re.sub(r"\D", "", text)
    if len(digits) < 9 or len(digits) > 15:
        raise ValueError("Enter a valid EcoCash phone number (9 to 15 digits).")
    return digits


def mask_ecocash_number(number: str | None) -> str | None:
    """Return the display-safe masked form; the full number never leaves here."""
    if not number:
        return None
    digits = re.sub(r"\D", "", str(number))
    if len(digits) < 4:
        return "****"
    return f"****{digits[-4:]}"


class OwnerPaymentProfileStore:
    """SQLite- or PostgreSQL-backed owner-only merchant profile."""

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

    def get_for_user(self, user_id: int) -> dict[str, Any]:
        """Return only the masked profile for this owner id."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT ecocash_number, created_at, updated_at "
                "FROM owner_payment_profiles WHERE user_id = ?",
                (int(user_id),),
            ).fetchone()
        number = None
        created_at = None
        updated_at = None
        if row is not None:
            number = row["ecocash_number"] if isinstance(row, sqlite3.Row) else row[0]
            created_at = row["created_at"] if isinstance(row, sqlite3.Row) else row[1]
            updated_at = row["updated_at"] if isinstance(row, sqlite3.Row) else row[2]
        return {
            "ecocash_number_masked": mask_ecocash_number(number),
            "has_ecocash_number": bool(number),
            "created_at": created_at,
            "updated_at": updated_at,
        }

    def save_for_user(self, user_id: int, value: Any) -> dict[str, Any]:
        """Validate, store or clear this owner's EcoCash number."""
        normalized = normalize_ecocash_number(value)
        now = _utc_now_iso()
        with self._write_lock:
            with self._connection() as connection:
                connection.execute(
                    "INSERT INTO owner_payment_profiles "
                    "(user_id, ecocash_number, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET "
                    "ecocash_number = excluded.ecocash_number, "
                    "updated_at = excluded.updated_at",
                    (int(user_id), normalized, now, now),
                )
        return self.get_for_user(user_id)


_store_lock = threading.RLock()
_store: OwnerPaymentProfileStore | None = None
_store_key: Any = None


def get_owner_payment_profile_store() -> OwnerPaymentProfileStore:
    """Return a store for the current AUTH_DB_PATH or DATABASE_URL target."""
    global _store, _store_key
    key: Any = database_key() if using_postgres() else str(resolve_auth_db_path())
    with _store_lock:
        if _store is None or _store_key != key:
            _store = OwnerPaymentProfileStore()
            _store_key = key
        return _store


def reset_payment_profile_state() -> None:
    """Test helper: forget the cached store so env changes take effect."""
    global _store, _store_key
    with _store_lock:
        _store = None
        _store_key = None
    _pg_schema.reset()
