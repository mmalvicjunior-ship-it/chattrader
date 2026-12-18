"""Backend-neutral database access.

SQLite remains the default and needs no configuration. When ``DATABASE_URL`` is
set to a PostgreSQL DSN the existing business logic runs against PostgreSQL
instead. This module deliberately owns only connection plumbing, dialect
translation, transaction semantics, and configuration validation; the storage
modules keep owning their own schemas and queries.

Nothing here is used unless a PostgreSQL DSN is configured, so a fresh clone
continues to work with the zero-configuration SQLite default.
"""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Any, Iterator
from urllib.parse import urlsplit

_SQL_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

try:  # PostgreSQL is optional; SQLite needs nothing beyond the stdlib.
    import psycopg
    from psycopg import errors as pg_errors
    from psycopg.rows import dict_row

    PSYCOPG_AVAILABLE = True
    PostgresError: type[BaseException] = pg_errors.Error
    PostgresIntegrityError: tuple[type[BaseException], ...] = (
        pg_errors.IntegrityError,
    )
    PostgresLockNotAvailable: type[BaseException] | None = pg_errors.LockNotAvailable
    # Row-lock contention is expected under concurrency and is safe to retry.
    LOCK_ERRORS: tuple[type[BaseException], ...] = (
        pg_errors.LockNotAvailable,
        pg_errors.DeadlockDetected,
    )
except Exception:  # pragma: no cover - exercised only when psycopg is absent
    psycopg = None  # type: ignore[assignment]
    pg_errors = None  # type: ignore[assignment]
    dict_row = None  # type: ignore[assignment]
    PSYCOPG_AVAILABLE = False
    PostgresError = RuntimeError  # type: ignore[assignment,misc]
    PostgresIntegrityError = (RuntimeError,)
    PostgresLockNotAvailable = None
    LOCK_ERRORS = ()

# A psycopg connection-level failure should be treated like a storage error.
STORAGE_ERRORS: tuple[type[BaseException], ...] = (PostgresError,)

# Transient PostgreSQL connection-establishment failures (for example Neon
# reporting "Network is unreachable" or dropping the socket during handshake)
# are safe to retry: a connection that failed never opened a transaction, so a
# bounded retry cannot duplicate or half-commit work. Transaction-level retry
# policy (row locks) remains owned by the storage layer.
CONNECT_RETRY_ATTEMPTS = 3
CONNECT_RETRY_BACKOFF_SECONDS = 0.5


def connect_postgres_with_retries(url: str) -> Any:
    """Open a PostgreSQL connection, retrying bounded transient failures."""
    last_error: BaseException | None = None
    for attempt in range(1, CONNECT_RETRY_ATTEMPTS + 1):
        try:
            return psycopg.connect(url, row_factory=dict_row)
        except pg_errors.OperationalError as error:  # connection-level failure
            last_error = error
            if attempt < CONNECT_RETRY_ATTEMPTS:
                time.sleep(CONNECT_RETRY_BACKOFF_SECONDS * attempt)
    raise last_error  # type: ignore[misc]


def database_url() -> str | None:
    """Return the configured PostgreSQL DSN, or None for the SQLite default."""
    raw = (os.getenv("DATABASE_URL") or "").strip()
    return raw or None


def using_postgres() -> bool:
    return database_url() is not None


def database_schema() -> str | None:
    """Optional schema used to isolate tests or tenants.

    Only a plain SQL identifier is accepted, because it is interpolated into
    ``SET search_path``. Anything else is rejected rather than escaped.
    """
    raw = (os.getenv("DATABASE_SCHEMA") or "").strip()
    return raw or None


def database_key() -> tuple[Any, ...]:
    """Cache key that changes when the target database or schema changes."""
    if using_postgres():
        return ("postgres", database_url(), database_schema())
    return ("sqlite",)


def _require_psycopg() -> None:
    if not PSYCOPG_AVAILABLE:
        raise RuntimeError(
            "DATABASE_URL is set but psycopg is not installed. Install "
            "backend/requirements-postgres.txt before using PostgreSQL."
        )


def validate_database_url(url: str | None = None, *, production: bool = False) -> str:
    """Validate a PostgreSQL DSN before any connection is attempted.

    Remote production databases must opt into TLS. Local loopback databases may
    omit it so a disposable test server works without certificates.
    """
    raw = (url if url is not None else database_url() or "").strip()
    if not raw:
        raise RuntimeError("DATABASE_URL must not be empty when PostgreSQL is enabled.")
    parsed = urlsplit(raw)
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise RuntimeError("DATABASE_URL must be a postgres:// or postgresql:// URL.")
    if not parsed.hostname:
        raise RuntimeError("DATABASE_URL must include a database host.")
    schema = database_schema()
    if schema is not None and not _SQL_IDENTIFIER.fullmatch(schema):
        raise RuntimeError("DATABASE_SCHEMA must be a plain SQL identifier.")
    if production and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        query = parsed.query.lower()
        tls = any(
            part in query
            for part in (
                "sslmode=require",
                "sslmode=verify-ca",
                "sslmode=verify-full",
            )
        )
        if not tls:
            raise RuntimeError(
                "DATABASE_URL must use sslmode=require (or stronger) for a remote "
                "production database."
            )
    return raw


class PgCursor:
    """Small cursor shim so storage code can stay backend-agnostic."""

    def __init__(self, cursor: Any, *, rowcount: int = -1) -> None:
        self._cursor = cursor
        self.rowcount = rowcount
        self.lastrowid = None

    def fetchone(self) -> Any:
        if self._cursor is None:
            return None
        return self._cursor.fetchone()

    def fetchall(self) -> list[Any]:
        if self._cursor is None:
            return []
        return self._cursor.fetchall()

    def __iter__(self) -> Iterator[Any]:
        if self._cursor is None:
            return iter(())
        return iter(self._cursor)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


class PgConnection:
    """Connection shim that mimics the sqlite3 context-manager semantics.

    * ``execute`` accepts the same ``?`` placeholders used by the SQLite code.
    * ``PRAGMA`` and ``BEGIN IMMEDIATE`` are no-ops (PostgreSQL already opens a
      transaction implicitly and has no PRAGMA).
    * ``with connection:`` commits once the outermost block exits, so nested
      ``with`` blocks cannot accidentally commit a half-finished fill.
    """

    def __init__(self, connection: Any) -> None:
        self._raw = connection
        self._depth = 0

    def execute(self, sql: str, params: Any = None) -> PgCursor:
        stripped = sql.strip()
        if not stripped:
            return PgCursor(None)
        upper = stripped.upper()
        if upper.startswith("PRAGMA") or upper == "BEGIN IMMEDIATE":
            return PgCursor(None)
        cursor = self._raw.cursor()
        cursor.execute(stripped.replace("?", "%s"), params)
        return PgCursor(cursor, rowcount=cursor.rowcount)

    def cursor(self) -> Any:
        return self._raw.cursor()

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def close(self) -> None:
        self._raw.close()

    def __enter__(self) -> "PgConnection":
        self._depth += 1
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self._depth -= 1
        if self._depth <= 0:
            self._depth = 0
            if exc_type is None:
                self._raw.commit()
            else:
                self._raw.rollback()
        return False


def schema_create_lock_name(schema: str) -> str:
    """Advisory-lock key for schema creation (never contains connection data)."""
    return f"chattrader:schema-create:{schema}"


def connect_postgres() -> PgConnection:
    """Open one PostgreSQL connection with the optional search_path applied."""
    _require_psycopg()
    url = validate_database_url()
    connection = connect_postgres_with_retries(url)
    schema = database_schema()
    if schema:
        try:
            if not _SQL_IDENTIFIER.fullmatch(schema):
                raise RuntimeError("DATABASE_SCHEMA must be a plain SQL identifier.")
            with connection.cursor() as cursor:
                # Serialize schema creation across processes (e.g. simultaneous
                # serverless cold starts) with a transaction-scoped advisory
                # lock; the commit below releases it. Without it, concurrent
                # CREATE SCHEMA IF NOT EXISTS can race on the pg_type catalog.
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (schema_create_lock_name(schema),),
                )
                # The schema is a validated identifier, so quoting is sufficient.
                cursor.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
                cursor.execute(f'SET search_path TO "{schema}"')
            connection.commit()
        except Exception:
            # Never leak a half-configured connection if schema setup fails.
            connection.close()
            raise
    return PgConnection(connection)


_CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+\"?(?P<table>[A-Za-z_][A-Za-z0-9_]*)\"?",
    re.IGNORECASE,
)

# Additive column migrations must be part of the readiness check too. A table
# created by an older deployment can already exist while a later-added column
# (the bot-state lease/version columns are the production example) is absent.
# Checking only table names let a warm cache skip the ALTER statements, so the
# bot later failed against a schema that looked initialized but was not.
_ADD_COLUMN_RE = re.compile(
    r"ALTER\s+TABLE\s+\"?(?P<table>[A-Za-z_][A-Za-z0-9_]*)\"?\s+"
    r"ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?\"?(?P<column>[A-Za-z_][A-Za-z0-9_]*)\"?",
    re.IGNORECASE,
)


class SchemaInitializer:
    """Run idempotent DDL once per process/database/schema.

    The in-process lock only serializes threads of one process. Serverless
    cold starts run in separate processes, so the DDL is additionally
    serialized database-wide with a transaction-scoped advisory lock
    (``pg_advisory_xact_lock``) taken as the first statement of the
    initialization transaction and released by its commit. Concurrent
    ``CREATE TABLE IF NOT EXISTS`` catalog races (previously observed as a
    ``pg_type`` unique violation) therefore cannot overlap, and the lock is
    always released on commit, rollback, or connection close — including
    when a process dies mid-initialization.

    The in-process cache alone is not trusted: it is keyed by the
    environment-derived ``database_key()``, while queries resolve tables
    through each connection's own ``search_path``. When those diverge —
    a schema created empty by ``connect_postgres`` while the real tables
    live under a different context, a session-level ``search_path`` lost
    across pooled backends, or a schema dropped/recreated under a
    long-lived worker — a cache hit must not skip the DDL or queries
    fail with ``UndefinedTable``. A cache hit therefore re-verifies, on
    the very connection about to serve queries, that every table the DDL
    creates — and every column its additive ALTERs add — exists in the
    schema that connection resolves to (``current_schema()``); if any is
    missing, the idempotent DDL runs again and heals the schema in place.
    This also heals a pre-upgrade ``bot_state`` (table present, lease or
    version column absent) that a table-only probe would have skipped.
    Existing rows are never touched: every statement is
    ``CREATE ... IF NOT EXISTS`` or an additive
    ``ALTER ... ADD COLUMN IF NOT EXISTS``.
    """

    def __init__(self, lock_name: str = "shared") -> None:
        self._lock_name = lock_name
        self._lock = threading.Lock()
        self._done: set[tuple[Any, ...]] = set()

    def _advisory_lock_key(self) -> str:
        # The schema segment allows independent schemas to initialize in
        # parallel; it never includes hosts, credentials, or the DSN.
        return f"chattrader:schema-init:{self._lock_name}:{database_schema() or 'default'}"

    @staticmethod
    def _expected_tables(statements: tuple[str, ...]) -> set[str]:
        """Table names the DDL statements create (lowercase, unquoted)."""
        tables: set[str] = set()
        for statement in statements:
            for match in _CREATE_TABLE_RE.finditer(statement):
                tables.add(match.group("table").lower())
        return tables

    @staticmethod
    def _expected_columns(
        statements: tuple[str, ...],
    ) -> set[tuple[str, str]]:
        """``(table, column)`` pairs added by additive ALTER statements."""
        pairs: set[tuple[str, str]] = set()
        for statement in statements:
            for match in _ADD_COLUMN_RE.finditer(statement):
                pairs.add(
                    (match.group("table").lower(), match.group("column").lower())
                )
        return pairs

    @staticmethod
    def _column(value: Any, key: str) -> Any:
        """Read a column from a dict or tuple row without assuming a row type."""
        if isinstance(value, dict):
            return value.get(key)
        try:
            return value[key]
        except Exception:
            try:
                return value[0]
            except Exception:
                return None

    def _tables_present(
        self, statements: tuple[str, ...], connection: PgConnection
    ) -> bool:
        """True when every DDL-created table exists in the current schema.

        Runs on the caller's connection before it serves any query, so it
        verifies the schema that connection actually resolves to. Any
        probe failure returns False: the caller then takes the healing
        DDL path, where genuine connection/DDL errors surface honestly
        instead of being masked or converted into query-time
        ``UndefinedTable`` failures.
        """
        expected = self._expected_tables(statements)
        if not expected:
            return True
        try:
            rows = connection.execute(
                "SELECT tablename FROM pg_catalog.pg_tables "
                "WHERE schemaname = current_schema() AND tablename = ANY(?)",
                (sorted(expected),),
            ).fetchall()
        except Exception:
            try:
                connection.rollback()
            except Exception:
                pass
            return False
        found: set[str] = set()
        for row in rows or []:
            value = self._column(row, "tablename")
            if value:
                found.add(str(value).lower())
        return expected <= found

    def _columns_present(
        self, statements: tuple[str, ...], connection: PgConnection
    ) -> bool:
        """True when columns added by additive ALTERs exist in this schema.

        Complements :meth:`_tables_present`: a pre-upgrade ``bot_state`` table
        can exist while its lease/version columns do not. A warm cache must
        still rerun the idempotent ALTERs in that case instead of letting the
        bot fail later with an undefined-column/table error.
        """
        expected = self._expected_columns(statements)
        if not expected:
            return True
        try:
            # Read the schema's columns and compare in Python: passing a list
            # of (table, column) tuples to a SQL IN clause is not portable
            # across psycopg adaptations, and the catalog is small.
            rows = connection.execute(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema()"
            ).fetchall()
        except Exception:
            try:
                connection.rollback()
            except Exception:
                pass
            return False
        found: set[tuple[str, str]] = set()
        for row in rows or []:
            table = self._column(row, "table_name")
            column = self._column(row, "column_name")
            if table and column:
                found.add((str(table).lower(), str(column).lower()))
        return expected <= found

    def _schema_satisfies(
        self, statements: tuple[str, ...], connection: PgConnection
    ) -> bool:
        return self._tables_present(statements, connection) and self._columns_present(
            statements, connection
        )

    def ensure(self, statements: tuple[str, ...], connection: PgConnection) -> None:
        key = database_key()
        with self._lock:
            if key in self._done and self._schema_satisfies(statements, connection):
                return
            try:
                connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(?))",
                    (self._advisory_lock_key(),),
                )
                for statement in statements:
                    connection.execute(statement)
                connection.commit()
            except Exception:
                # Roll the aborted initialization back so the connection is
                # reusable and the lock is released; the failure is not
                # cached, so a later retry can succeed. The original error
                # propagates unchanged (no connection details are added).
                try:
                    connection.rollback()
                except Exception:
                    pass
                raise
            self._done.add(key)

    def reset(self) -> None:
        with self._lock:
            self._done.clear()
