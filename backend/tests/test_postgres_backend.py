"""PostgreSQL/Neon integration tests.

These tests are skipped unless ``TEST_DATABASE_URL`` points at a disposable
PostgreSQL database. Every test uses a unique schema and drops it afterwards, so
the tests never touch a real account. They are also safe to run against an
isolated Neon branch.

The local development database used while writing this change was PGlite (real
PostgreSQL compiled to WebAssembly). PGlite serialises its query queue, so the
concurrency test proves the ledger invariants but cannot prove that
``FOR UPDATE NOWAIT`` actually blocks a second writer. That contention behaviour
must still be re-verified against a real PostgreSQL/Neon endpoint.

The strict lock-contention tests below model two independent connections and a
real row lock. They are skipped unless both ``TEST_DATABASE_URL`` and
``TEST_DATABASE_STRICT_LOCK=1`` are set, because PGlite would serialise the
second connection instead of returning ``LockNotAvailable`` and could hang.
Run them only against a disposable real PostgreSQL/Neon branch.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

try:  # PostgreSQL is optional; the SQLite suite must import without psycopg.
    import psycopg
    from psycopg import errors as pg_errors
    from psycopg import pq
except Exception:  # pragma: no cover - only when psycopg is not installed
    psycopg = None  # type: ignore[assignment]
    pg_errors = None  # type: ignore[assignment]
    pq = None  # type: ignore[assignment]

from app.auth import csrf_cookie_name, reset_auth_state
from app.main import app
from app.services import database as database_module
from app.services import migration as migration_module
from app.services.auth_storage import (
    DuplicateAccountError,
    get_auth_store,
    validate_auth_configuration,
)
from app.services.database import connect_postgres_with_retries
from app.services.migration import (
    MigrationError,
    drop_schema,
    migrate_paper_account,
    rollback_paper_scope,
    verify_paper_account,
)
from app.services.paper_storage import reset_paper_schema_cache
from app.services.paper_trading import (
    IdempotencyConflictError,
    PaperTradingAccount,
)
from app.services import paper_trading as paper_trading_module
from app.services.user_services import clear_user_services, get_user_services

TEST_DATABASE_URL = (os.getenv("TEST_DATABASE_URL") or "").strip()
STRICT_LOCK_TESTS = (os.getenv("TEST_DATABASE_STRICT_LOCK") or "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
STRONG_SECRET = "postgres-test-secret-0123456789abcdef0123456789abcdef"
PASSWORD = "correct-horse-battery"

pytestmark = [
    pytest.mark.real_auth,
    pytest.mark.skipif(
        not TEST_DATABASE_URL,
        reason="TEST_DATABASE_URL is not set; PostgreSQL tests are opt-in.",
    ),
    pytest.mark.skipif(
        pg_errors is None,
        reason="psycopg is not installed; install backend/requirements-postgres.txt.",
    ),
]

requires_real_postgres_lock = pytest.mark.skipif(
    not (TEST_DATABASE_URL and STRICT_LOCK_TESTS),
    reason=(
        "Set TEST_DATABASE_STRICT_LOCK=1 with TEST_DATABASE_URL pointing at a "
        "disposable real PostgreSQL/Neon branch; PGlite serialises writers and "
        "cannot prove FOR UPDATE NOWAIT contention."
    ),
)


@pytest.fixture
def pg_schema(monkeypatch):
    """Point the application at a fresh isolated schema for one test."""
    dsn = TEST_DATABASE_URL
    schema = "chattrader_test_" + uuid.uuid4().hex[:12]
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setenv("DATABASE_SCHEMA", schema)
    monkeypatch.setenv("AUTH_SECRET", STRONG_SECRET)
    for name in (
        "APP_ENV",
        "ENVIRONMENT",
        "AUTH_DB_PATH",
        "USER_DATA_ROOT",
        "PAPER_TRADING_DB_PATH",
        "DEMO_SIMULATION_DB_PATH",
        "AUTH_MAX_FAILED_ATTEMPTS",
        "AUTH_LOCKOUT_SECONDS",
        "AUTH_FAILURE_WINDOW_SECONDS",
        "AUTH_COOKIE_SECURE",
        "AUTH_COOKIE_SAMESITE",
        "AUTH_SESSION_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)

    reset_auth_state()
    reset_paper_schema_cache()
    clear_user_services()
    try:
        yield dsn, schema
    finally:
        clear_user_services()
        reset_auth_state()
        reset_paper_schema_cache()
        try:
            drop_schema(dsn=dsn, schema=schema)
        except Exception:  # pragma: no cover - cleanup must never mask a failure
            pass


@pytest.fixture
def client(pg_schema):
    with TestClient(app) as test_client:
        yield test_client


def _csrf(client: TestClient) -> dict[str, str]:
    token = client.cookies.get(csrf_cookie_name())
    return {"X-CSRF-Token": token} if token else {}


def _register(client: TestClient, email: str) -> dict:
    response = client.post(
        "/api/auth/register", json={"email": email, "password": PASSWORD}
    )
    assert response.status_code == 201, response.text
    return response.json()


def _buy(client: TestClient, symbol: str, quantity: float, price: float):
    return client.post(
        "/api/paper/trade",
        json={
            "symbol": symbol,
            "side": "buy",
            "quantity": quantity,
            "price": price,
        },
        headers=_csrf(client),
    )


# ---------------------------------------------------------------------------
# Authentication, sessions, CSRF, throttling
# ---------------------------------------------------------------------------
def test_pg_register_login_and_private_account(client):
    body = _register(client, "Alice@Example.com")
    assert body["user"]["email"] == "alice@example.com"
    assert "token" not in body

    account = client.get("/api/paper/account")
    assert account.status_code == 200
    snapshot = account.json()
    assert snapshot["cash"] == 10_000.0
    assert snapshot["trades"] == []
    assert snapshot["positions"] == []

    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/auth/me").status_code == 401

    login = client.post(
        "/api/auth/login",
        json={"email": "ALICE@example.com", "password": PASSWORD},
    )
    assert login.status_code == 200
    assert login.json()["user"]["email"] == "alice@example.com"
    assert client.get("/api/auth/me").status_code == 200


def test_pg_duplicate_and_invalid_registrations(client):
    _register(client, "alice@example.com")
    duplicate = client.post(
        "/api/auth/register",
        json={"email": "ALICE@example.com", "password": PASSWORD},
    )
    assert duplicate.status_code == 409

    assert (
        client.post(
            "/api/auth/register", json={"email": "bad", "password": PASSWORD}
        ).status_code
        == 400
    )
    assert get_auth_store().count_users() == 1


def test_pg_session_expiry_and_csrf(client):
    _register(client, "alice@example.com")
    store = get_auth_store()

    # A live cookie session must present the double-submit CSRF header.
    blocked = client.post(
        "/api/paper/trade",
        json={"symbol": "AAPL", "side": "buy", "quantity": 1, "price": 100.0},
    )
    assert blocked.status_code == 403
    assert "csrf" in blocked.json()["detail"].lower()

    allowed = _buy(client, "AAPL", 1, 100.0)
    assert allowed.status_code == 200

    # Expired sessions are rejected and removed.
    me = client.get("/api/auth/me").json()
    expired = store.create_session(int(me["user"]["id"]), ttl_seconds=0)
    assert store.get_session(expired.token) is None
    assert not store.verify_csrf(
        {"csrf_hash": "not-a-real-hash"}, expired.csrf_token
    )

    # Deleting a session invalidates it immediately.
    live = store.create_session(int(me["user"]["id"]), ttl_seconds=60)
    assert store.get_session(live.token) is not None
    store.delete_session(live.token)
    assert store.get_session(live.token) is None


def test_pg_login_throttling_persists(pg_schema):
    store = get_auth_store()
    scope = "email:throttle@example.com"
    assert store.login_lock_seconds(scope) == 0
    for _ in range(5):
        store.record_login_failure(scope)
    assert store.login_lock_seconds(scope) > 0
    store.clear_login_failures(scope)
    assert store.login_lock_seconds(scope) == 0


def test_pg_concurrent_registration_creates_one_account(pg_schema):
    store = get_auth_store()

    def attempt(_index: int) -> str:
        try:
            store.create_user("race@example.com", PASSWORD)
            return "created"
        except DuplicateAccountError:
            return "duplicate"

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(attempt, range(6)))

    assert results.count("created") == 1
    assert results.count("duplicate") == 5
    assert store.count_users() == 1


def test_pg_concurrent_schema_initialization(pg_schema):
    """Simultaneous cold starts must serialize DDL, not race the catalogs.

    Each worker uses a fresh SchemaInitializer (its own in-process cache),
    modelling a separate serverless process. The transaction-scoped
    advisory lock inside ensure() — plus the same guard around CREATE
    SCHEMA in connect_postgres() — must let all workers succeed without
    the pg_type unique violation seen in production.
    """
    from app.services.database import SchemaInitializer, connect_postgres
    from app.services.provider_connections import _PG_SCHEMA_SQL

    barrier = threading.Barrier(6)

    def worker(_index: int) -> None:
        initializer = SchemaInitializer("provider-connections")
        connection = connect_postgres()
        try:
            barrier.wait(timeout=10)
            initializer.ensure(_PG_SCHEMA_SQL, connection)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, range(6)))

    connection = connect_postgres()
    try:
        row = connection.execute(
            "SELECT COUNT(*) AS row_count FROM provider_connections"
        ).fetchone()
        assert row["row_count"] == 0
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Two-user isolation
# ---------------------------------------------------------------------------
@pytest.fixture
def two_users(pg_schema):
    with contextlib.ExitStack() as stack:
        alice = stack.enter_context(TestClient(app))
        bob = stack.enter_context(TestClient(app))
        alice_body = _register(alice, "alice@example.com")
        bob_body = _register(bob, "bob@example.com")
        yield (
            alice,
            bob,
            int(alice_body["user"]["id"]),
            int(bob_body["user"]["id"]),
        )


def test_pg_two_user_isolation(two_users):
    alice, bob, alice_id, bob_id = two_users
    assert alice_id != bob_id

    assert _buy(alice, "AAPL", 1, 100.0).status_code == 200
    bob_account = bob.get("/api/paper/account").json()
    assert bob_account["cash"] == 10_000.0
    assert bob_account["trades"] == []

    assert _buy(bob, "MSFT", 2, 50.0).status_code == 200
    alice_account = alice.get("/api/paper/account").json()
    assert alice_account["cash"] == 9_900.0
    assert [p["symbol"] for p in alice_account["positions"]] == ["AAPL"]
    assert [t["symbol"] for t in alice_account["trades"]] == ["AAPL"]

    # The session identity always wins; injected ids are ignored.
    injected = alice.get(f"/api/paper/account?user_id={bob_id}").json()
    assert injected["cash"] == 9_900.0

    services = get_user_services(alice_id)
    assert services.paper_account.user_id == alice_id
    assert services.paper_account.namespace == "paper"
    assert services.demo_simulation._account.namespace == "demo"
    assert services.paper_account.db_path is None


def test_pg_reset_only_affects_calling_user(two_users):
    alice, bob, _alice_id, _bob_id = two_users
    assert _buy(alice, "AAPL", 1, 100.0).status_code == 200
    assert _buy(bob, "MSFT", 2, 50.0).status_code == 200

    reset = alice.post("/api/paper/reset", headers=_csrf(alice))
    assert reset.status_code == 200
    assert reset.json()["cash"] == 10_000.0
    assert reset.json()["trades"] == []

    bob_account = bob.get("/api/paper/account").json()
    assert bob_account["cash"] == 9_900.0
    assert [p["symbol"] for p in bob_account["positions"]] == ["MSFT"]


def test_pg_demo_lifecycle_is_isolated(two_users):
    alice, bob, _alice_id, _bob_id = two_users

    started = alice.post("/api/demo/start", headers=_csrf(alice))
    assert started.status_code == 200
    assert started.json()["status"] == "Running"
    assert started.json()["starting_balance"] == 10_000.0

    assert bob.get("/api/demo/status").json()["status"] == "Stopped"

    reset = alice.post("/api/demo/reset", headers=_csrf(alice))
    assert reset.status_code == 200
    assert reset.json()["status"] == "Stopped"
    assert bob.get("/api/demo/status").json()["status"] == "Stopped"


# ---------------------------------------------------------------------------
# Account integrity and concurrency
# ---------------------------------------------------------------------------
def test_pg_paper_trading_and_history(pg_schema):
    account = PaperTradingAccount(user_id=11, namespace="paper")
    account.buy("AAPL", 2, price=100.0)
    account.sell("AAPL", 1, price=120.0)

    snapshot = account.snapshot()
    assert snapshot["starting_balance"] == 10_000.0
    assert snapshot["cash"] == pytest.approx(9_920.0)
    assert snapshot["total_realized_pnl"] == pytest.approx(20.0)
    assert [p["quantity"] for p in snapshot["positions"]] == [pytest.approx(1.0)]
    assert [t["side"] for t in snapshot["trades"]] == ["buy", "sell"]
    assert [t["id"] for t in snapshot["trades"]] == [1, 2]
    assert snapshot["account_epoch"] == 1


def test_pg_idempotency_and_conflict(pg_schema):
    account = PaperTradingAccount(user_id=12)
    first = account.execute_trade("buy", "MSFT", 3, 25.0, "pg-key")
    again = account.execute_trade("buy", "MSFT", 3, 25.0, "pg-key")
    assert first == again
    assert len(account.snapshot()["trades"]) == 1

    with pytest.raises(IdempotencyConflictError):
        account.execute_trade("buy", "MSFT", 4, 25.0, "pg-key")
    assert len(account.snapshot()["trades"]) == 1


def test_pg_concurrent_balance_mutation_preserves_invariants(pg_schema):
    seed = PaperTradingAccount(user_id=13)
    seed.snapshot()  # create the account row

    def submit(_index: int) -> None:
        worker = PaperTradingAccount(user_id=13)
        worker.buy("CONC", 1, price=100.0)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(submit, range(8)))

    snapshot = PaperTradingAccount(user_id=13).snapshot()
    quantity = sum(float(position["quantity"]) for position in snapshot["positions"])
    # Eight successful $100 fills from $10,000 leave $9,200 and eight shares.
    # No fill may be lost and the balance may never go negative.
    assert snapshot["cash"] == pytest.approx(9_200.0)
    assert quantity == pytest.approx(8.0)
    assert len(snapshot["trades"]) == 8
    assert sorted(t["id"] for t in snapshot["trades"]) == list(range(1, 9))


def test_pg_concurrent_duplicate_idempotency_creates_one_fill(pg_schema):
    seed = PaperTradingAccount(user_id=14)
    seed.snapshot()

    def submit(_index: int) -> dict:
        worker = PaperTradingAccount(user_id=14)
        return worker.execute_trade("buy", "DUP", 1, 10.0, "same-key")

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(submit, range(6)))

    assert all(response == responses[0] for response in responses)
    snapshot = PaperTradingAccount(user_id=14).snapshot()
    assert len(snapshot["trades"]) == 1
    assert snapshot["cash"] == pytest.approx(9_990.0)


# ---------------------------------------------------------------------------
# Real PostgreSQL row-lock contention (opt-in; not PGlite)
# ---------------------------------------------------------------------------
def _raw_pg_connection(dsn: str, schema: str):
    """Open an independent psycopg connection scoped to the test schema."""
    connection = connect_postgres_with_retries(dsn)
    connection.execute(f'SET search_path TO "{schema}"')
    connection.commit()
    return connection


def test_pg_lock_retry_is_bounded_and_recovers(pg_schema, monkeypatch):
    """The retry helper catches real lock errors, backs off, and gives up."""
    account = PaperTradingAccount(user_id=15)
    sleeps: list[float] = []
    attempts = {"count": 0}

    def flaky() -> str:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise pg_errors.LockNotAvailable("row is locked")
        return "committed"

    monkeypatch.setattr(
        paper_trading_module, "time", SimpleNamespace(sleep=sleeps.append)
    )
    assert account._retry_on_lock(flaky) == "committed"
    assert attempts["count"] == 3
    assert sleeps == pytest.approx([0.05, 0.1])

    failing = {"count": 0}

    def always_locked() -> str:
        failing["count"] += 1
        raise pg_errors.LockNotAvailable("row is locked")

    with pytest.raises(pg_errors.LockNotAvailable):
        account._retry_on_lock(always_locked)
    assert failing["count"] == PaperTradingAccount._LOCK_ATTEMPTS

    # Remote PostgreSQL contention (e.g. 8 concurrent workers) requires more
    # than 6 attempts; verify recovery after 8 consecutive lock failures.
    contended = {"count": 0}

    def eight_way_contention() -> str:
        contended["count"] += 1
        if contended["count"] <= 8:
            raise pg_errors.LockNotAvailable("row is locked")
        return "committed"

    assert account._retry_on_lock(eight_way_contention) == "committed"
    assert contended["count"] == 9


@requires_real_postgres_lock
def test_pg_real_lock_contention_rolls_back_and_retries(pg_schema, monkeypatch):
    """Two independent transactions: lock, expected error, rollback, retry, commit."""
    dsn, schema = pg_schema
    account = PaperTradingAccount(user_id=101, namespace="paper")
    account.snapshot()  # create the schema and the committed account row

    holder = _raw_pg_connection(dsn, schema)
    contender = _raw_pg_connection(dsn, schema)
    lock_sql = (
        "SELECT user_id FROM accounts "
        "WHERE user_id = %s AND namespace = %s FOR UPDATE NOWAIT"
    )
    try:
        # 1. The first transaction holds the account row lock.
        assert holder.execute(lock_sql, (101, "paper")).fetchone()["user_id"] == 101

        # 2. The second independent transaction gets the expected lock error.
        with pytest.raises(pg_errors.LockNotAvailable):
            contender.execute(lock_sql, (101, "paper"))
        assert contender.info.transaction_status == pq.TransactionStatus.INERROR

        # 3. The failed transaction rolls back cleanly and is reusable.
        contender.rollback()
        assert contender.info.transaction_status == pq.TransactionStatus.IDLE
        assert contender.execute("SELECT 1 AS value").fetchone()["value"] == 1

        # 4. The application catches the real lock error, retries on a fresh
        #    transaction, and commits once the holder releases the row.
        released = {"count": 0}

        def release_lock_then_sleep(_seconds: float) -> None:
            if released["count"] == 0:
                released["count"] = 1
                holder.rollback()

        monkeypatch.setattr(
            paper_trading_module,
            "time",
            SimpleNamespace(sleep=release_lock_then_sleep),
        )
        response = account.execute_trade("buy", "AAPL", 1, 100.0, "real-lock-key")
        assert released["count"] == 1
        assert response["cash"] == pytest.approx(9_900.0)

        # 5. Exactly one fill and one idempotency record survive: the aborted
        #    attempt left nothing behind and the retry did not duplicate it.
        snapshot = account.snapshot()
        assert snapshot["cash"] == pytest.approx(9_900.0)
        assert len(snapshot["trades"]) == 1
        assert [position["quantity"] for position in snapshot["positions"]] == [
            pytest.approx(1.0)
        ]
        request_count = contender.execute(
            "SELECT COUNT(*) AS request_count FROM paper_requests "
            "WHERE user_id = %s AND namespace = %s",
            (101, "paper"),
        ).fetchone()["request_count"]
        assert request_count == 1
    finally:
        holder.close()
        contender.close()


@requires_real_postgres_lock
def test_pg_real_lock_is_scoped_to_one_user_row(pg_schema):
    """Locking Alice's row neither blocks nor mutates Bob's account."""
    dsn, schema = pg_schema
    alice = PaperTradingAccount(user_id=201, namespace="paper")
    bob = PaperTradingAccount(user_id=202, namespace="paper")
    alice.snapshot()
    bob.snapshot()

    holder = _raw_pg_connection(dsn, schema)
    probe = _raw_pg_connection(dsn, schema)
    lock_sql = (
        "SELECT user_id FROM accounts "
        "WHERE user_id = %s AND namespace = %s FOR UPDATE NOWAIT"
    )
    try:
        holder.execute(lock_sql, (201, "paper")).fetchone()

        # Bob's row is independent, so his fill succeeds while Alice is locked.
        response = bob.execute_trade("buy", "MSFT", 1, 50.0, "bob-key")
        assert response["cash"] == pytest.approx(9_950.0)

        # Alice's row remains locked to any other transaction.
        with pytest.raises(pg_errors.LockNotAvailable):
            probe.execute(lock_sql, (201, "paper"))
        probe.rollback()

        alice_snapshot = alice.snapshot()
        assert alice_snapshot["cash"] == pytest.approx(10_000.0)
        assert alice_snapshot["trades"] == []
        bob_snapshot = bob.snapshot()
        assert bob_snapshot["cash"] == pytest.approx(9_950.0)
        assert [trade["symbol"] for trade in bob_snapshot["trades"]] == ["MSFT"]
    finally:
        holder.close()
        probe.close()


# ---------------------------------------------------------------------------
# Migration, verification, and rollback (temporary data only)
# ---------------------------------------------------------------------------
def _make_sqlite_source(monkeypatch, tmp_path):
    """Create a SQLite account while the PostgreSQL backend is disabled."""
    dsn = os.environ["DATABASE_URL"]
    schema = os.environ["DATABASE_SCHEMA"]
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_SCHEMA", raising=False)
    source_path = tmp_path / "source.sqlite3"
    source = PaperTradingAccount(db_path=source_path)
    source.buy("AAPL", 2, price=100.0)
    source.sell("AAPL", 1, price=120.0)
    source.execute_trade("buy", "MSFT", 3, 25.0, "migration-key")
    snapshot = source.snapshot()
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setenv("DATABASE_SCHEMA", schema)
    reset_paper_schema_cache()
    return source_path, snapshot


def test_pg_migration_round_trip_and_rollback(pg_schema, tmp_path, monkeypatch):
    dsn, schema = pg_schema
    source_path, source_snapshot = _make_sqlite_source(monkeypatch, tmp_path)

    report = migrate_paper_account(
        source_path, user_id=901, dsn=dsn, schema=schema
    )
    assert report.user_id == 901
    assert report.positions == 2
    assert report.trades == 3
    assert report.requests == 1
    assert report.cash == pytest.approx(9_845.0)

    # The migrated account is usable through the normal application path.
    migrated = PaperTradingAccount(user_id=901).snapshot()
    assert migrated["starting_balance"] == source_snapshot["starting_balance"]
    assert migrated["cash"] == source_snapshot["cash"]
    assert migrated["account_epoch"] == source_snapshot["account_epoch"]
    assert migrated["positions"] == source_snapshot["positions"]
    assert migrated["trades"] == source_snapshot["trades"]

    # Re-verification reads both stores independently.
    verify_paper_account(source_path, user_id=901, dsn=dsn, schema=schema)

    # Refuse to overwrite without an explicit replace.
    with pytest.raises(MigrationError):
        migrate_paper_account(source_path, user_id=901, dsn=dsn, schema=schema)

    # Recovery after a simulated interruption: the source is untouched and a
    # second migration can replace the target explicitly.
    replaced = migrate_paper_account(
        source_path, user_id=901, dsn=dsn, schema=schema, replace=True
    )
    assert replaced.trades == report.trades

    # Rollback removes only this scope; the account then starts fresh.
    rollback_paper_scope(user_id=901, dsn=dsn, schema=schema)
    fresh = PaperTradingAccount(user_id=901).snapshot()
    assert fresh["cash"] == 10_000.0
    assert fresh["trades"] == []
    assert fresh["positions"] == []

    # Other scopes are untouched by the rollback.
    other = PaperTradingAccount(user_id=902)
    other.buy("TSLA", 1, price=50.0)
    rollback_paper_scope(user_id=901, dsn=dsn, schema=schema)
    assert len(other.snapshot()["trades"]) == 1


def test_pg_migration_never_modifies_the_source(pg_schema, tmp_path, monkeypatch):
    dsn, schema = pg_schema
    source_path, _snapshot = _make_sqlite_source(monkeypatch, tmp_path)
    before = sqlite3.connect(source_path)
    before_rows = before.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
    before.close()

    migrate_paper_account(source_path, user_id=903, dsn=dsn, schema=schema)

    after = sqlite3.connect(source_path)
    after_rows = after.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
    after.close()
    assert before_rows == after_rows == 3


def test_pg_migration_connect_retries_transient_connection_failures(monkeypatch):
    """A transient connection failure is retried before surfacing to callers.

    The retry lives in the shared PostgreSQL connection helper and only covers
    connection establishment, never a transaction that may have committed.
    """
    sleeps: list[float] = []
    attempts = {"count": 0}
    failures = {"remaining": 1}

    def flaky_connect(_dsn: str, **_kwargs: object) -> object:
        attempts["count"] += 1
        if failures["remaining"] > 0:
            failures["remaining"] -= 1
            raise pg_errors.OperationalError("Network is unreachable")
        return object()

    monkeypatch.setattr(database_module.psycopg, "connect", flaky_connect)
    monkeypatch.setattr(database_module, "time", SimpleNamespace(sleep=sleeps.append))
    assert (
        migration_module._connect("postgresql://user:pass@example.invalid/db", None)
        is not None
    )
    assert attempts["count"] == 2
    assert sleeps == pytest.approx([0.5])

    failures["remaining"] = 3
    with pytest.raises(pg_errors.OperationalError):
        migration_module._connect("postgresql://user:pass@example.invalid/db", None)
    assert attempts["count"] == 5


# ---------------------------------------------------------------------------
# Production configuration validation is not weakened
# ---------------------------------------------------------------------------
def _set_production(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AUTH_SECRET", STRONG_SECRET)
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "true")
    monkeypatch.setenv("CORS_ORIGINS", "https://app.example.com")
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.1")
    for name in ("AUTH_COOKIE_DOMAIN", "AUTH_DB_PATH", "USER_DATA_ROOT"):
        monkeypatch.delenv(name, raising=False)


def test_pg_production_requires_tls_for_remote_database(monkeypatch):
    _set_production(monkeypatch)
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://user:pass@db.example.com:5432/app"
    )
    with pytest.raises(RuntimeError, match="sslmode=require"):
        validate_auth_configuration()


def test_pg_production_accepts_tls_remote_and_loopback(monkeypatch):
    _set_production(monkeypatch)
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://user:pass@db.example.com:5432/app?sslmode=require",
    )
    validate_auth_configuration()

    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://postgres@127.0.0.1:55432/postgres"
    )
    validate_auth_configuration()


def test_pg_production_still_requires_secure_cookies(monkeypatch):
    _set_production(monkeypatch)
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    monkeypatch.setenv("DATABASE_URL", "postgresql://postgres@127.0.0.1:55432/postgres")
    with pytest.raises(RuntimeError, match="AUTH_COOKIE_SECURE"):
        validate_auth_configuration()


# ---------------------------------------------------------------------------
# Bot worker coordination: schema v5 lease, CAS, scoping, single owner
# (disposable PostgreSQL only, via TEST_DATABASE_URL)
# ---------------------------------------------------------------------------
def test_pg_bot_state_lease_cas_and_account_scoping(pg_schema):
    import time as _time
    from concurrent.futures import ThreadPoolExecutor as _Pool

    from app.services.paper_storage import (
        acquire_bot_lease,
        load_bot_state_record,
        release_bot_lease,
        renew_bot_lease,
        save_bot_state,
    )

    # Schema creation + payload scoped by (user_id, namespace).
    assert save_bot_state(
        {"status": "Running"}, postgres=True, user_id=7101,
        namespace="paper", expected_version=0,
    ) is True
    assert save_bot_state(
        {"status": "Stopped"}, postgres=True, user_id=7102,
        namespace="paper", expected_version=0,
    ) is True
    rec1 = load_bot_state_record(postgres=True, user_id=7101, namespace="paper")
    rec2 = load_bot_state_record(postgres=True, user_id=7102, namespace="paper")
    rec_demo = load_bot_state_record(postgres=True, user_id=7101, namespace="demo")
    assert rec1["payload"]["status"] == "Running" and rec1["state_version"] == 1
    assert rec2["payload"]["status"] == "Stopped"
    assert rec_demo is None

    # CAS: stale writer cannot overwrite a newer durable STOP intent.
    assert save_bot_state(
        {"status": "Stopping"}, postgres=True, user_id=7101,
        namespace="paper", expected_version=1,
    ) is True
    assert save_bot_state(
        {"status": "Running"}, postgres=True, user_id=7101,
        namespace="paper", expected_version=1,
    ) is False
    rec1 = load_bot_state_record(postgres=True, user_id=7101, namespace="paper")
    assert rec1["payload"]["status"] == "Stopping" and rec1["state_version"] == 2

    # Concurrent lease claims from separate connections: exactly one winner.
    with _Pool(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda i: acquire_bot_lease(
                    postgres=True, user_id=7101, namespace="paper",
                    owner_id=f"pg-owner-{i}", ttl_seconds=30,
                ),
                range(8),
            )
        )
    assert results.count(True) == 1, results
    winner = f"pg-owner-{results.index(True)}"
    assert renew_bot_lease(
        postgres=True, user_id=7101, namespace="paper",
        owner_id="pg-intruder", ttl_seconds=30,
    ) is False
    assert renew_bot_lease(
        postgres=True, user_id=7101, namespace="paper",
        owner_id=winner, ttl_seconds=30,
    ) is True
    release_bot_lease(postgres=True, user_id=7101, namespace="paper", owner_id="pg-intruder")
    assert load_bot_state_record(
        postgres=True, user_id=7101, namespace="paper"
    )["owner_id"] == winner
    release_bot_lease(postgres=True, user_id=7101, namespace="paper", owner_id=winner)
    assert load_bot_state_record(
        postgres=True, user_id=7101, namespace="paper"
    )["owner_id"] is None
    # Other account scope was never leased or touched.
    assert load_bot_state_record(
        postgres=True, user_id=7102, namespace="paper"
    )["owner_id"] is None
    _time.sleep(0.01)


def test_pg_bot_state_upgrades_pre_v5_table(pg_schema):
    """An existing v4-shaped bot_state gains lease/version columns in place."""
    from app.services.paper_storage import load_bot_state_record

    dsn, schema = pg_schema
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute("DROP TABLE IF EXISTS bot_state")
            cur.execute(
                "CREATE TABLE bot_state (user_id INTEGER NOT NULL, "
                "namespace TEXT NOT NULL, payload TEXT NOT NULL, "
                "updated_at TEXT NOT NULL, PRIMARY KEY (user_id, namespace))"
            )
            cur.execute(
                "INSERT INTO bot_state VALUES (7201, 'paper', "
                "'{\"status\": \"Running\"}', '2026-01-01T00:00:00+00:00')"
            )
        conn.commit()

    record = load_bot_state_record(postgres=True, user_id=7201, namespace="paper")
    assert record["payload"]["status"] == "Running"  # existing row preserved
    assert record["owner_id"] is None
    assert record["state_version"] == 0


def test_pg_bot_worker_single_owner_no_duplicate_trades(pg_schema, monkeypatch):
    import time as _time

    import pandas as pd

    import app.services.bot_trading as bot_service_module
    from app.data import MarketData, generate_demo_data
    from app.services.bot_trading import AutomatedPaperTradingService
    from app.services.bot_worker import BotAccountScope, BotWorkerSupervisor

    frame = generate_demo_data("AAPL", "1d", "6mo", count=60)
    frame.index = frame.index - pd.Timedelta(days=2)
    close = float(frame["close"].iloc[-1])
    monkeypatch.setattr(
        bot_service_module, "get_ohlcv",
        lambda symbol, interval, range_, *, allow_demo=True, provider="deriv": MarketData(
            frame=frame.copy(deep=True), source="live", symbol=symbol,
            provider_symbol=symbol, provider_status="ok", completeness_known=True,
        ),
    )
    monkeypatch.setattr(
        bot_service_module, "build_analysis",
        lambda _f, _i: {
            "trend": {"direction": "uptrend"},
            "moving_averages": {
                "SMA short": [{"value": close * 0.98}],
                "SMA long": [{"value": close * 0.96}],
            },
            "rsi": [{"value": 55.0}],
            "macd": {"macd": [{"value": 1.0}], "signal": [{"value": 0.5}], "histogram": [{"value": 0.5}]},
            "volume": {
                "observation": "above_average", "relative_volume": 1.4,
                "price_relation": "Price rose with above-average volume.",
            },
            "volatility": {"classification": "moderate"},
            "patterns": {"patterns": [{"name": "Bullish engulfing", "direction": "bullish"}]},
        },
    )
    monkeypatch.setattr(
        bot_service_module, "build_evidence_items",
        lambda _a, _i: [{"category": "bullish"}, {"category": "bullish"}],
    )

    def _account():
        return PaperTradingAccount(user_id=7301, namespace="paper")

    def _wait(predicate, timeout=15.0):
        end = _time.monotonic() + timeout
        while _time.monotonic() < end:
            if predicate():
                return True
            _time.sleep(0.05)
        return predicate()

    scope = BotAccountScope(user_id=7301, namespace="paper")
    api = AutomatedPaperTradingService(_account(), manage_worker_thread=False, poll_seconds=0.01)
    started = api.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert started.status == "Starting"

    def _supervisor(worker_id):
        return BotWorkerSupervisor(
            worker_id=worker_id, poll_seconds=0.01, scan_seconds=0.05,
            account_factory=lambda _s: _account(),
            scopes_provider=lambda: [scope],
        )

    first, second = _supervisor("pg-worker-one"), _supervisor("pg-worker-two")
    try:
        assert first.run_once() == 1
        assert _wait(lambda: len([t for t in _account().snapshot()["trades"] if t["side"] == "buy"]) == 1)
        assert second.run_once() == 0  # lease held by first worker
        _time.sleep(0.4)
        buys = [t for t in _account().snapshot()["trades"] if t["side"] == "buy"]
        assert len(buys) == 1

        stopped = api.stop()
        assert stopped.status == "Stopping"
        assert _wait(lambda: api.status().status == "Stopped")
        trades = _account().snapshot()["trades"]
        _time.sleep(0.4)
        assert _account().snapshot()["trades"] == trades
    finally:
        first.shutdown()
        second.shutdown()


def test_pg_bot_heals_missing_bot_state_and_preserves_ledger(pg_schema, monkeypatch):
    """Regression: bot startup when ``bot_state`` is missing from the schema.

    Reproduces the production ``UndefinedTable`` shape against a
    disposable schema: every paper table exists and this process's
    schema cache is warm, but ``bot_state`` (added to the PostgreSQL
    DDL after the production database was created) is absent from the
    schema the connections resolve to. Bot-state reads/writes, bot
    start/stop, a simulated entry/exit and ledger reconciliation must
    heal the table additively without touching existing account rows.
    """
    import time as _time

    import pandas as pd

    import app.services.bot_trading as bot_service_module
    from app.data import MarketData, generate_demo_data
    from app.services.bot_trading import AutomatedPaperTradingService
    from app.services.bot_worker import BotAccountScope, BotWorkerSupervisor
    from app.services.paper_storage import load_bot_state_record, save_bot_state

    dsn, schema = pg_schema

    def _account():
        return PaperTradingAccount(user_id=7401, namespace="paper")

    account = _account()
    assert account.snapshot()["cash"] == 10_000.0  # tables created, cache warm
    account.buy("AAPL", 2, price=100.0)  # pre-existing ledger row to preserve
    assert save_bot_state(
        {"status": "Idle"}, postgres=True, user_id=7401, namespace="paper"
    )
    assert load_bot_state_record(
        postgres=True, user_id=7401, namespace="paper"
    )["payload"] == {"status": "Idle"}

    # Production shape in this disposable schema only: bot_state missing,
    # the account ledger intact, this process's schema cache still warm.
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute("DROP TABLE bot_state")
        conn.commit()

    # Healing reads/writes: no UndefinedTable, existing ledger preserved.
    assert (
        load_bot_state_record(postgres=True, user_id=7401, namespace="paper") is None
    )
    healed = _account().snapshot()
    assert healed["cash"] == pytest.approx(9_800.0)
    assert [p["symbol"] for p in healed["positions"]] == ["AAPL"]
    # Close the preserved seed position (its ledger rows remain) so the
    # symbol is flat: the bot never enters over an existing position.
    _account().sell("AAPL", 2, 110.0)
    assert _account().snapshot()["positions"] == []
    assert save_bot_state(
        {"status": "Idle"}, postgres=True, user_id=7401, namespace="paper"
    )

    frame = generate_demo_data("AAPL", "1d", "6mo", count=60)
    frame.index = frame.index - pd.Timedelta(days=2)
    close = float(frame["close"].iloc[-1])
    monkeypatch.setattr(
        bot_service_module, "get_ohlcv",
        lambda symbol, interval, range_, *, allow_demo=True, provider="deriv": MarketData(
            frame=frame.copy(deep=True), source="live", symbol=symbol,
            provider_symbol=symbol, provider_status="ok", completeness_known=True,
        ),
    )
    monkeypatch.setattr(
        bot_service_module, "build_analysis",
        lambda _f, _i: {
            "trend": {"direction": "uptrend"},
            "moving_averages": {
                "SMA short": [{"value": close * 0.98}],
                "SMA long": [{"value": close * 0.96}],
            },
            "rsi": [{"value": 55.0}],
            "macd": {"macd": [{"value": 1.0}], "signal": [{"value": 0.5}], "histogram": [{"value": 0.5}]},
            "volume": {
                "observation": "above_average", "relative_volume": 1.4,
                "price_relation": "Price rose with above-average volume.",
            },
            "volatility": {"classification": "moderate"},
            "patterns": {"patterns": [{"name": "Bullish engulfing", "direction": "bullish"}]},
        },
    )
    monkeypatch.setattr(
        bot_service_module, "build_evidence_items",
        lambda _a, _i: [{"category": "bullish"}, {"category": "bullish"}],
    )

    def _wait(predicate, timeout=15.0):
        end = _time.monotonic() + timeout
        while _time.monotonic() < end:
            if predicate():
                return True
            _time.sleep(0.5)
        return predicate()

    scope = BotAccountScope(user_id=7401, namespace="paper")
    api = AutomatedPaperTradingService(
        _account(), manage_worker_thread=False, poll_seconds=0.01
    )
    started = api.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert started.status == "Starting"  # strict durable persist healed

    # Remote PostgreSQL: avoid SQLite-speed polling, which would churn
    # connections and starve the worker's first evaluation cycle.
    worker = BotWorkerSupervisor(
        worker_id="pg-heal-worker", poll_seconds=1.0, scan_seconds=1.0,
        account_factory=lambda _s: _account(),
        scopes_provider=lambda: [scope],
    )
    try:
        assert worker.run_once() == 1
        # Seed buy + simulated bot entry.
        assert _wait(
            lambda: len([t for t in _account().snapshot()["trades"] if t["side"] == "buy"]) == 2,
            timeout=120.0,
        ), f"bot did not enter; status={api.status().status}"
        stopped = api.stop()
        assert stopped.status == "Stopping"
        assert _wait(lambda: api.status().status == "Stopped")

        # Simulated exit of the full position at an explicit price, then
        # ledger reconciliation: cash and realized P/L must exactly match
        # the persisted fills (seed buy preserved, bot buy, exit sell).
        before = _account().snapshot()
        quantity = float(before["positions"][0]["quantity"])
        _account().sell("AAPL", quantity, 210.0)
        after = _account().snapshot()
        assert after["positions"] == []
        expected_cash = 10_000.0
        expected_realized = 0.0
        for trade in after["trades"]:
            amount = float(trade["quantity"]) * float(trade["price"])
            expected_cash += amount if trade["side"] == "sell" else -amount
            if trade["realized_pnl"] is not None:
                expected_realized += float(trade["realized_pnl"])
        assert after["cash"] == pytest.approx(expected_cash)
        assert after["total_realized_pnl"] == pytest.approx(expected_realized)
        assert expected_realized > 0  # exit above both entry prices
    finally:
        worker.shutdown()
