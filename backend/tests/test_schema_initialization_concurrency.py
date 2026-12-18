"""Regression tests for cross-process schema-initialization safety.

Production experienced a PostgreSQL catalog race (``pg_type`` unique
violation) when two serverless instances ran
``CREATE TABLE IF NOT EXISTS provider_connections`` at the same time.
``SchemaInitializer`` now takes a transaction-scoped advisory lock
(``pg_advisory_xact_lock``) before any DDL, which serializes cold starts
across processes. These tests model that server-side lock with a fake
connection layer, and separately prove the SQLite path still initializes
safely under thread contention. The real-PostgreSQL counterpart lives in
``test_postgres_backend.py`` (skipped without ``TEST_DATABASE_URL``).
"""

from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.services.database import SchemaInitializer, schema_create_lock_name
from app.services.provider_connections import (
    ProviderConnectionStore,
    account_key_hash,
    mask_account_identifier,
)

_DDL = (
    "CREATE TABLE IF NOT EXISTS example_table (id INTEGER)",
    "CREATE INDEX IF NOT EXISTS idx_example ON example_table(id)",
)


class _FakeCursor:
    def __init__(self, rows=None):
        self._rows = list(rows or [])

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def __iter__(self):
        return iter(())


class _FakePgServer:
    """Shared fake PostgreSQL advisory-lock registry and DDL counters."""

    def __init__(self) -> None:
        self.mutex = threading.Lock()
        self.counter_lock = threading.Lock()
        self.active_ddl = 0
        self.max_active_ddl = 0
        self.ddl_statements = 0
        self.lock_keys: list[str] = []
        # Tables the fake server has "created"; tests clear this to model
        # a schema context that diverges from a warm in-process cache
        # (recreated schema, lost session search_path, dropped tables).
        self.tables: set[str] = set()
        # Columns added by additive ALTERs. Models information_schema.columns
        # for the schema the fake connection resolves to.
        self.columns: set[tuple[str, str]] = set()


class _FakePgConnection:
    """One fake connection; holds the fake xact lock until commit/rollback."""

    def __init__(
        self,
        server: _FakePgServer,
        *,
        fail_on_ddl: int | None = None,
        fail_on_probe: bool = False,
    ) -> None:
        self._server = server
        self._holds_lock = False
        self._fail_on_ddl = fail_on_ddl
        self._fail_on_probe = fail_on_probe
        self._ddl_seen = 0
        self.statements: list[tuple[str, object]] = []
        self.commits = 0
        self.rollbacks = 0

    def execute(self, sql: str, params=None):
        self.statements.append((sql, params))
        if "pg_advisory_xact_lock" in sql:
            self._server.mutex.acquire()
            self._holds_lock = True
            self._server.lock_keys.append(params[0] if params else "")
            return _FakeCursor()
        if "pg_tables" in sql:
            # SchemaInitializer presence probe: answer from the fake catalog.
            if self._fail_on_probe:
                raise RuntimeError("simulated probe failure")
            wanted = set(params[0]) if params else set()
            with self._server.counter_lock:
                present = sorted(wanted & self._server.tables)
            return _FakeCursor(rows=[{"tablename": name} for name in present])
        if "information_schema.columns" in sql:
            # Additive-column presence probe.
            if self._fail_on_probe:
                raise RuntimeError("simulated probe failure")
            with self._server.counter_lock:
                present = sorted(self._server.columns)
            return _FakeCursor(
                rows=[
                    {"table_name": table, "column_name": column}
                    for table, column in present
                ]
            )
        self._ddl_seen += 1
        if self._fail_on_ddl is not None and self._ddl_seen == self._fail_on_ddl:
            raise RuntimeError("simulated DDL failure")
        with self._server.counter_lock:
            self._server.active_ddl += 1
            self._server.max_active_ddl = max(
                self._server.max_active_ddl, self._server.active_ddl
            )
            self._server.ddl_statements += 1
        time.sleep(0.005)  # widen the race window so overlap would be seen
        match = re.search(
            r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+\"?(\w+)\"?", sql, re.IGNORECASE
        )
        with self._server.counter_lock:
            self._server.active_ddl -= 1
            if match:
                self._server.tables.add(match.group(1).lower())
            alter = re.search(
                r'ALTER\s+TABLE\s+"?(\w+)"?\s+ADD\s+COLUMN\s+'
                r'(?:IF\s+NOT\s+EXISTS\s+)?"?(\w+)"?',
                sql,
                re.IGNORECASE,
            )
            if alter:
                self._server.columns.add(
                    (alter.group(1).lower(), alter.group(2).lower())
                )
        return _FakeCursor()

    def _release(self) -> None:
        if self._holds_lock:
            self._holds_lock = False
            self._server.mutex.release()

    def commit(self) -> None:
        self.commits += 1
        self._release()

    def rollback(self) -> None:
        self.rollbacks += 1
        self._release()


def test_ensure_takes_advisory_lock_before_any_ddl(monkeypatch):
    monkeypatch.delenv("DATABASE_SCHEMA", raising=False)
    server = _FakePgServer()
    initializer = SchemaInitializer("provider-connections")
    connection = _FakePgConnection(server)

    initializer.ensure(_DDL, connection)

    sql_order = [sql for sql, _params in connection.statements]
    assert "pg_advisory_xact_lock" in sql_order[0]
    assert "hashtext" in sql_order[0]
    assert sql_order[1:] == list(_DDL)
    assert connection.commits == 1
    lock_key = connection.statements[0][1][0]
    assert lock_key.startswith("chattrader:schema-init:provider-connections:")
    # Lock keys must never carry connection details.
    assert "://" not in lock_key
    assert "@" not in lock_key

    # Cached per process: a second ensure on this initializer verifies the
    # tables in the current schema (one probe) but runs no DDL...
    initializer.ensure(_DDL, connection)
    assert len(connection.statements) == 1 + len(_DDL) + 1
    assert "pg_tables" in connection.statements[-1][0]
    assert connection.commits == 1

    # ...until reset (used when a schema is dropped and recreated), which
    # forces the advisory-locked DDL path again.
    initializer.reset()
    initializer.ensure(_DDL, connection)
    assert len(connection.statements) == 2 * (1 + len(_DDL)) + 1
    assert connection.commits == 2


def test_ensure_failure_rolls_back_releases_lock_and_can_retry():
    server = _FakePgServer()
    initializer = SchemaInitializer("provider-connections")
    failing = _FakePgConnection(server, fail_on_ddl=2)

    with pytest.raises(RuntimeError, match="simulated DDL failure"):
        initializer.ensure(_DDL, failing)

    assert failing.rollbacks == 1
    assert failing.commits == 0
    # The transaction-scoped lock was released by the rollback.
    assert server.mutex.acquire(blocking=False)
    server.mutex.release()

    # The failure was not cached: a healthy connection can initialize.
    healthy = _FakePgConnection(_FakePgServer())
    initializer.ensure(_DDL, healthy)
    assert healthy.commits == 1
    assert [sql for sql, _ in healthy.statements][1:] == list(_DDL)


def test_ensure_heals_tables_missing_after_cache_warm():
    """Regression for the production bot ``UndefinedTable`` failure.

    The old cache trusted the environment-derived key alone: once warm,
    ``ensure()`` skipped the DDL even when the tables were missing from
    the schema the connection resolved to (schema recreated empty,
    session ``search_path`` lost across pooled backends, or a table
    added to the DDL after the database was created), and the next
    query failed with ``UndefinedTable``. The probe must detect the
    missing table on the querying connection and rerun the idempotent
    DDL instead of skipping it.
    """
    server = _FakePgServer()
    initializer = SchemaInitializer("paper")
    connection = _FakePgConnection(server)

    initializer.ensure(_DDL, connection)
    assert server.tables == {"example_table"}
    ddl_after_cold = server.ddl_statements

    # Warm ensure with tables present: probe only, no DDL.
    initializer.ensure(_DDL, connection)
    assert server.ddl_statements == ddl_after_cold

    # Production divergence: tables gone while this process stays warm.
    server.tables.clear()
    initializer.ensure(_DDL, connection)
    assert server.tables == {"example_table"}  # healed in place
    assert server.ddl_statements == ddl_after_cold + len(_DDL)


def test_ensure_falls_back_to_ddl_when_probe_fails():
    """A probe error heals via DDL instead of masking or being cached."""
    server = _FakePgServer()
    initializer = SchemaInitializer("paper")
    healthy = _FakePgConnection(server)
    initializer.ensure(_DDL, healthy)
    assert server.tables == {"example_table"}

    flaky = _FakePgConnection(server, fail_on_probe=True)
    initializer.ensure(_DDL, flaky)  # must not raise
    assert flaky.rollbacks == 1  # failed probe transaction rolled back
    assert any("CREATE TABLE" in sql for sql, _ in flaky.statements)


def test_concurrent_initializers_never_overlap_ddl():
    """Separate initializer instances model separate serverless processes."""
    server = _FakePgServer()
    barrier = threading.Barrier(8)

    def worker(_index: int) -> None:
        initializer = SchemaInitializer("provider-connections")
        connection = _FakePgConnection(server)
        barrier.wait(timeout=10)
        initializer.ensure(_DDL, connection)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(8)))

    assert server.max_active_ddl == 1
    assert server.ddl_statements == 8 * len(_DDL)
    # Every process contended on the same advisory-lock key.
    assert len(set(server.lock_keys)) == 1


def test_store_lock_names_are_distinct_and_secret_free():
    from app.services import auth_storage, paper_storage, provider_connections

    names = {
        auth_storage._auth_schema._lock_name,
        paper_storage._paper_schema._lock_name,
        provider_connections._pg_schema._lock_name,
    }
    assert len(names) == 3
    create_key = schema_create_lock_name("chattrader")
    assert create_key.startswith("chattrader:schema-create:")
    assert "://" not in create_key and "@" not in create_key


def test_sqlite_provider_store_concurrent_initialize_and_upsert(tmp_path, monkeypatch):
    """SQLite behaviour is preserved: threads racing initialize()/upsert()
    on independent store instances (independent connections) must not error
    and must keep per-user isolation."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_SCHEMA", raising=False)
    db_path = tmp_path / "auth.sqlite3"
    barrier = threading.Barrier(8)

    def worker(index: int) -> None:
        store = ProviderConnectionStore(db_path)
        barrier.wait(timeout=10)
        store.initialize()
        identifier = f"DRV{100000 + index}"
        store.upsert(
            1000 + index,
            provider_id="deriv",
            key_hash=account_key_hash("deriv", identifier),
            masked_identifier=mask_account_identifier(identifier),
            display_name="QA account",
            account_type="demo",
            currency="USD",
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(8)))

    store = ProviderConnectionStore(db_path)
    for index in range(8):
        rows = store.list_for_user(1000 + index)
        assert len(rows) == 1
        assert rows[0]["masked_identifier"] == mask_account_identifier(
            f"DRV{100000 + index}"
        )
    assert store.list_for_user(9999) == []


_DDL_WITH_COLUMN = (
    "CREATE TABLE IF NOT EXISTS bot_state (payload TEXT NOT NULL)",
    "ALTER TABLE bot_state ADD COLUMN IF NOT EXISTS state_version INTEGER NOT NULL DEFAULT 0",
)


def test_ensure_heals_missing_additive_column_after_cache_warm():
    """Regression: a pre-upgrade table with a missing column must be healed.

    A table-only probe reports the schema as initialized and lets a warm cache
    skip the additive ALTER. For ``bot_state`` that left the lease/version
    columns absent, and the bot hit a database error instead of starting. The
    readiness probe must notice the missing column and rerun the idempotent
    DDL without touching existing rows.
    """
    server = _FakePgServer()
    initializer = SchemaInitializer("paper")
    connection = _FakePgConnection(server)

    initializer.ensure(_DDL_WITH_COLUMN, connection)
    assert server.tables == {"bot_state"}
    assert server.columns == {("bot_state", "state_version")}
    ddl_after_cold = server.ddl_statements

    # Production shape: the older table survives but the new column is gone.
    server.columns.clear()
    initializer.ensure(_DDL_WITH_COLUMN, connection)
    assert ("bot_state", "state_version") in server.columns
    assert server.ddl_statements > ddl_after_cold


def test_paper_schema_probe_detects_dropped_bot_state_and_missing_columns():
    """The real paper DDL is checked table-by-table and column-by-column."""
    from app.services.paper_storage import _PG_SCHEMA_SQL

    server = _FakePgServer()
    initializer = SchemaInitializer("paper")
    connection = _FakePgConnection(server)

    initializer.ensure(_PG_SCHEMA_SQL, connection)
    assert "bot_state" in server.tables
    expected = initializer._expected_columns(_PG_SCHEMA_SQL)
    assert ("bot_state", "owner_id") in expected
    assert expected <= server.columns

    # Simulate the production failure: the table vanishes while the process
    # cache is warm, and the ledger tables remain untouched.
    server.tables.discard("bot_state")
    server.columns = {
        pair for pair in server.columns if pair[0] != "bot_state"
    }
    initializer.ensure(_PG_SCHEMA_SQL, connection)
    assert "bot_state" in server.tables
    assert expected <= server.columns
    assert {"accounts", "positions", "trades"} <= server.tables
