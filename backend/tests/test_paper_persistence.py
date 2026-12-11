"""Persistence, integrity, migration, and restart tests for paper trading.

Every database in this module is a temporary file. The real application database is
never created, read, written, or reset by these tests.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api import paper as paper_api
from app.main import app
from app.services.paper_storage import (
    SCHEMA_VERSION,
    initialize_database,
    load_bot_state,
    resolve_db_path,
    save_bot_state,
)
from app.services.paper_trading import PaperTradingAccount, PaperTradingError

BACKEND_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "paper.sqlite3"


@pytest.fixture
def account(db_path):
    return PaperTradingAccount(db_path=db_path)


def open_db(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    return connection


def test_default_path_is_independent_of_working_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("PAPER_TRADING_DB_PATH", raising=False)
    monkeypatch.chdir(tmp_path)
    resolved = resolve_db_path()
    assert resolved.is_absolute()
    assert resolved == (BACKEND_DIR / "data" / "paper_trading.sqlite3").resolve()


def test_database_path_environment_override(tmp_path, monkeypatch):
    absolute = tmp_path / "custom.sqlite3"
    monkeypatch.setenv("PAPER_TRADING_DB_PATH", str(absolute))
    assert resolve_db_path() == absolute.resolve()

    monkeypatch.setenv("PAPER_TRADING_DB_PATH", "relative/paper.sqlite3")
    assert resolve_db_path() == (BACKEND_DIR / "relative" / "paper.sqlite3").resolve()


def test_connect_postgres_closes_connection_when_schema_setup_fails(monkeypatch):
    """A failed search_path setup must not leak the open psycopg connection."""
    psycopg = pytest.importorskip("psycopg")
    from app.services import database

    closed: list[bool] = []

    class FailingCursor:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def execute(self, sql, _params=None):
            # The advisory-lock statement now runs first during schema
            # setup; fail at the CREATE SCHEMA step so this test keeps
            # exercising the exact half-configured-connection path.
            if "CREATE SCHEMA" in sql:
                raise RuntimeError("schema setup failed")

    class FakeConnection:
        def cursor(self):
            return FailingCursor()

        def commit(self):  # pragma: no cover - must not run after a failure
            raise AssertionError("connection must not commit after schema failure")

        def close(self):
            closed.append(True)

    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://user:pass@db.example.invalid/app"
    )
    monkeypatch.setenv("DATABASE_SCHEMA", "chattrader_test")
    monkeypatch.setattr(psycopg, "connect", lambda *_args, **_kwargs: FakeConnection())

    with pytest.raises(RuntimeError, match="schema setup failed"):
        database.connect_postgres()
    assert closed == [True]


def test_initialize_creates_schema_and_version(db_path):
    connection = open_db(db_path)
    initialize_database(connection)
    initialize_database(connection)  # idempotent

    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert {"schema_meta", "account_state", "positions", "trades", "bot_state"} <= tables
    version = connection.execute(
        "SELECT value FROM schema_meta WHERE key = 'schema_version'"
    ).fetchone()[0]
    assert int(version) == SCHEMA_VERSION
    connection.close()


def test_bot_state_round_trip_is_scoped_to_one_database_file(tmp_path):
    first_db = tmp_path / "first.sqlite3"
    second_db = tmp_path / "second.sqlite3"
    assert load_bot_state(first_db) is None

    save_bot_state({"status": "Running", "session": {"id": "bot-session-1"}}, first_db)
    assert load_bot_state(first_db) == {"status": "Running", "session": {"id": "bot-session-1"}}
    # Another account's file never sees the first account's bot state.
    assert load_bot_state(second_db) is None

    save_bot_state({"status": "Stopped", "session": {"id": "bot-session-1"}}, first_db)
    assert load_bot_state(first_db)["status"] == "Stopped"
    assert load_bot_state(second_db) is None


def test_initialize_refuses_newer_schema(db_path):
    connection = open_db(db_path)
    initialize_database(connection)
    connection.execute(
        "INSERT INTO schema_meta (key, value) VALUES ('schema_version', '99') "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
    )
    connection.commit()
    with pytest.raises(RuntimeError, match="newer version"):
        initialize_database(connection)
    connection.close()


def test_schema_upgrade_preserves_existing_data(db_path):
    account = PaperTradingAccount(db_path=db_path)
    account.buy("AAPL", 2, price=100.0)
    before = account.snapshot()

    connection = open_db(db_path)
    connection.execute("UPDATE schema_meta SET value = '0' WHERE key = 'schema_version'")
    connection.commit()
    connection.close()

    connection = open_db(db_path)
    initialize_database(connection)
    version = connection.execute(
        "SELECT value FROM schema_meta WHERE key = 'schema_version'"
    ).fetchone()[0]
    assert int(version) == SCHEMA_VERSION
    connection.close()

    after = PaperTradingAccount(db_path=db_path).snapshot()
    assert after["cash"] == before["cash"]
    assert after["positions"] == before["positions"]
    assert after["trades"] == before["trades"]


def test_persistence_after_service_recreation(db_path):
    first = PaperTradingAccount(db_path=db_path)
    first.buy("AAPL", 2, price=100.0)
    first.buy("MSFT", 1, price=200.0)
    expected = first.snapshot()

    recreated = PaperTradingAccount(db_path=db_path)  # same arguments as a fresh process
    actual = recreated.snapshot()
    assert actual["cash"] == pytest.approx(9_600.0)
    assert actual["positions"] == expected["positions"]
    assert actual["trades"] == expected["trades"]
    assert actual["total_equity"] == expected["total_equity"]


def test_persistence_after_application_restart_simulation(db_path, tmp_path):
    account = PaperTradingAccount(db_path=db_path)
    account.buy("AAPL", 3, price=100.0)
    account.sell("AAPL", 1, price=125.0)
    expected = account.snapshot()

    code = """
import json
from app.services.paper_trading import PaperTradingAccount
print(json.dumps(PaperTradingAccount().snapshot()))
"""
    environment = os.environ.copy()
    environment["PAPER_TRADING_DB_PATH"] = str(db_path)
    environment["PYTHONPATH"] = str(BACKEND_DIR)

    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    actual = json.loads(completed.stdout.strip().splitlines()[-1])

    for key in (
        "starting_balance",
        "cash",
        "positions",
        "trades",
        "total_equity",
        "total_realized_pnl",
        "last_price_source",
    ):
        assert actual[key] == expected[key]


def test_persisted_starting_balance_wins_over_constructor_default(tmp_path):
    db_path = tmp_path / "custom-balance.sqlite3"
    first = PaperTradingAccount(db_path=db_path, starting_balance=5_000.0)
    first.buy("AAPL", 1, price=100.0)

    restarted = PaperTradingAccount(db_path=db_path, starting_balance=99_999.0)
    snapshot = restarted.snapshot()
    assert snapshot["starting_balance"] == pytest.approx(5_000.0)
    assert snapshot["cash"] == pytest.approx(4_900.0)

    restarted.reset()
    assert restarted.snapshot()["cash"] == pytest.approx(5_000.0)


def test_multiple_consecutive_transactions_keep_calculations_correct(account):
    account.buy("AAPL", 10, price=100.0)
    account.buy("AAPL", 10, price=120.0)
    account.sell("AAPL", 5, price=150.0)

    snapshot = account.snapshot()
    position = snapshot["positions"][0]
    assert position["quantity"] == pytest.approx(15.0)
    assert position["average_entry_price"] == pytest.approx(110.0)
    assert position["unrealized_pnl"] == pytest.approx(600.0)
    assert snapshot["cash"] == pytest.approx(8_550.0)
    assert snapshot["total_realized_pnl"] == pytest.approx(200.0)
    assert snapshot["total_equity"] == pytest.approx(10_800.0)
    assert [trade["id"] for trade in snapshot["trades"]] == [1, 2, 3]


def test_insufficient_balance_leaves_state_unchanged(account):
    before = account.snapshot()
    with pytest.raises(PaperTradingError, match="Insufficient virtual cash"):
        account.buy("AAPL", 1_000, price=100.0)
    assert account.snapshot() == before

    connection = open_db(account.db_path)
    cash = connection.execute("SELECT cash FROM account_state WHERE id = 1").fetchone()[0]
    assert cash == pytest.approx(10_000.0)
    connection.close()


@pytest.mark.parametrize("quantity", [0, -1, 1_000_001])
def test_invalid_quantities_are_rejected(account, quantity):
    before = account.snapshot()
    with pytest.raises(PaperTradingError, match="Quantity must be between"):
        account.buy("AAPL", quantity, price=100.0)
    with pytest.raises(PaperTradingError, match="Quantity must be between"):
        account.sell("AAPL", quantity, price=100.0)
    assert account.snapshot() == before


@pytest.mark.parametrize("price", [0, -5])
def test_invalid_prices_are_rejected(account, price):
    before = account.snapshot()
    with pytest.raises(PaperTradingError, match="Price must be positive"):
        account.buy("AAPL", 1, price=price)
    assert account.snapshot() == before


def test_reset_restores_balance_and_clears_history(account):
    account.buy("AAPL", 1, price=100.0)
    account.reset()
    snapshot = account.snapshot()
    assert snapshot["cash"] == pytest.approx(10_000.0)
    assert snapshot["positions"] == []
    assert snapshot["trades"] == []
    assert snapshot["total_realized_pnl"] == pytest.approx(0.0)

    connection = open_db(account.db_path)
    next_id = connection.execute(
        "SELECT next_trade_id FROM account_state WHERE id = 1"
    ).fetchone()[0]
    assert next_id == 1
    connection.close()

    account.buy("MSFT", 1, price=50.0)
    assert account.snapshot()["trades"][0]["id"] == 1


def test_transaction_rolls_back_on_injected_failure(account, monkeypatch):
    account.buy("AAPL", 1, price=100.0)
    before = account.snapshot()

    def fail(*_args, **_kwargs):
        raise RuntimeError("injected storage failure")

    monkeypatch.setattr(PaperTradingAccount, "_insert_trade", fail)
    with pytest.raises(RuntimeError, match="injected storage failure"):
        account.buy("AAPL", 1, price=100.0)

    assert account.snapshot() == before

    connection = open_db(account.db_path)
    assert connection.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
    connection.close()


def test_api_account_restored_after_service_recreation(db_path, monkeypatch):
    first = PaperTradingAccount(db_path=db_path)
    monkeypatch.setattr(paper_api, "paper_account", first)
    client = TestClient(app)

    response = client.post(
        "/api/paper/trade",
        json={"symbol": "AAPL", "side": "buy", "quantity": 2, "price": 100.0},
    )
    assert response.status_code == 200
    before = client.get("/api/paper/account").json()

    restarted = PaperTradingAccount(db_path=db_path)
    monkeypatch.setattr(paper_api, "paper_account", restarted)
    after = client.get("/api/paper/account").json()

    assert after["cash"] == before["cash"]
    assert after["positions"] == before["positions"]
    assert after["trades"] == before["trades"]

    next_trade = client.post(
        "/api/paper/trade",
        json={"symbol": "AAPL", "side": "sell", "quantity": 1, "price": 110.0},
    )
    assert next_trade.status_code == 200
    assert next_trade.json()["trades"][-1]["id"] == 2


def test_api_hides_storage_error_details(db_path, monkeypatch):
    account = PaperTradingAccount(db_path=db_path)
    monkeypatch.setattr(paper_api, "paper_account", account)

    def fail():
        raise sqlite3.Error("secret/path/paper.sqlite3: storage detail")

    monkeypatch.setattr(account, "snapshot", fail)
    response = TestClient(app).get("/api/paper/account")

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "secret" not in detail
    assert "sqlite3" not in detail
    assert detail == "Paper-trading storage is temporarily unavailable."
