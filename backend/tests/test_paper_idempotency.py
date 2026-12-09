"""Request retry tests using isolated SQLite accounts."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.api import paper as paper_api
from app.main import app
from app.services.paper_trading import (
    IdempotencyConflictError,
    PaperTradingAccount,
)


@pytest.fixture
def account(tmp_path):
    return PaperTradingAccount(db_path=tmp_path / "idempotency.sqlite3")


@pytest.fixture
def api_account(tmp_path, monkeypatch):
    virtual_account = PaperTradingAccount(db_path=tmp_path / "idempotency-api.sqlite3")
    monkeypatch.setattr(paper_api, "paper_account", virtual_account)
    return TestClient(app), virtual_account


def test_repeated_buy_key_returns_original_result_without_another_fill(account):
    first = account.execute_trade("buy", "AAPL", 2, 100.0, "buy-request-1")
    retried = account.execute_trade("buy", "AAPL", 2, 100.0, "buy-request-1")

    assert retried == first
    snapshot = account.snapshot()
    assert len(snapshot["trades"]) == 1
    assert snapshot["positions"][0]["quantity"] == pytest.approx(2)
    assert snapshot["cash"] == pytest.approx(9_800)
    assert snapshot["starting_balance"] == pytest.approx(10_000)


def test_repeated_sell_key_realizes_only_once(account):
    account.buy("AAPL", 2, price=100.0)
    first = account.execute_trade("sell", "AAPL", 1, 120.0, "sell-request-1")
    retried = account.execute_trade("sell", "AAPL", 1, 120.0, "sell-request-1")

    assert retried == first
    snapshot = account.snapshot()
    assert len(snapshot["trades"]) == 2
    assert snapshot["positions"][0]["quantity"] == pytest.approx(1)
    assert snapshot["total_realized_pnl"] == pytest.approx(20)


def test_same_key_with_different_payload_is_rejected(account):
    account.execute_trade("buy", "AAPL", 1, 100.0, "reused-key")

    with pytest.raises(IdempotencyConflictError, match="different transaction"):
        account.execute_trade("buy", "AAPL", 2, 100.0, "reused-key")

    assert len(account.snapshot()["trades"]) == 1


def test_concurrent_duplicate_requests_create_one_fill(account):
    # Separate service instances share the SQLite file but not the in-memory
    # lock, so this exercises the database uniqueness constraint as well.
    def submit():
        worker = PaperTradingAccount(db_path=account.db_path)
        return worker.execute_trade("buy", "MSFT", 3, 25.0, "concurrent-key")

    with ThreadPoolExecutor(max_workers=8) as executor:
        responses = list(executor.map(lambda _index: submit(), range(8)))

    assert all(response == responses[0] for response in responses)
    snapshot = account.snapshot()
    assert len(snapshot["trades"]) == 1
    assert snapshot["positions"][0]["quantity"] == pytest.approx(3)


def test_trade_api_returns_stored_snapshot_for_retries_and_conflicts(api_account):
    client, virtual_account = api_account
    payload = {
        "symbol": "AAPL",
        "side": "buy",
        "quantity": 1,
        "price": 100,
        "idempotency_key": "api-buy-key",
    }

    first = client.post("/api/paper/trade", json=payload)
    retry = client.post("/api/paper/trade", json=payload)
    assert first.status_code == retry.status_code == 200
    assert retry.json() == first.json()
    assert len(virtual_account.snapshot()["trades"]) == 1

    conflict = client.post(
        "/api/paper/trade",
        json={**payload, "quantity": 2},
    )
    assert conflict.status_code == 409
    assert len(virtual_account.snapshot()["trades"]) == 1


def test_trade_api_accepts_idempotency_key_header(api_account):
    client, virtual_account = api_account
    payload = {"symbol": "NFLX", "side": "buy", "quantity": 1, "price": 50.0}
    headers = {"Idempotency-Key": "header-key-1"}

    first = client.post("/api/paper/trade", json=payload, headers=headers)
    retry = client.post("/api/paper/trade", json=payload, headers=headers)

    assert first.status_code == retry.status_code == 200
    assert retry.json() == first.json()
    assert retry.headers["idempotency-key"] == "header-key-1"
    assert len(virtual_account.snapshot()["trades"]) == 1

    mismatch = client.post(
        "/api/paper/trade",
        json={**payload, "idempotency_key": "body-key-2"},
        headers=headers,
    )
    assert mismatch.status_code == 400
    assert len(virtual_account.snapshot()["trades"]) == 1
