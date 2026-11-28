"""Tests for the virtual paper-trading foundation.

Every account in this module uses a temporary SQLite database. Tests never read,
write, or reset the user's real application database.
"""

import pytest
from fastapi.testclient import TestClient

from app.api import paper as paper_api
from app.main import app
from app.services.paper_trading import PaperTradingAccount, PaperTradingError


@pytest.fixture
def account(tmp_path):
    return PaperTradingAccount(db_path=tmp_path / "paper.sqlite3")


@pytest.fixture
def client(tmp_path, monkeypatch):
    virtual_account = PaperTradingAccount(db_path=tmp_path / "paper-api.sqlite3")
    monkeypatch.setattr(paper_api, "paper_account", virtual_account)
    return TestClient(app)


def test_buy_updates_cash_and_position(account):
    account.buy("AAPL", 10, price=100.0)
    snapshot = account.snapshot()
    assert snapshot["cash"] == pytest.approx(9_000.0)
    assert snapshot["positions"][0]["symbol"] == "AAPL"
    assert snapshot["positions"][0]["average_entry_price"] == 100.0
    assert snapshot["total_equity"] == pytest.approx(10_000.0)
    assert snapshot["trades"][0]["side"] == "buy"


def test_sell_realizes_profit_and_clears_position(account):
    account.buy("MSFT", 5, price=200.0)
    account.sell("MSFT", 5, price=220.0)
    snapshot = account.snapshot()
    assert snapshot["cash"] == pytest.approx(10_100.0)
    assert snapshot["positions"] == []
    assert snapshot["total_realized_pnl"] == pytest.approx(100.0)
    assert snapshot["trades"][1]["realized_pnl"] == pytest.approx(100.0)


def test_average_entry_price_after_multiple_buys(account):
    account.buy("TSLA", 10, price=100.0)
    account.buy("TSLA", 10, price=120.0)
    assert account.snapshot()["positions"][0]["average_entry_price"] == pytest.approx(110.0)


def test_unrealized_pnl_uses_latest_recorded_price(account):
    account.buy("AAPL", 2, price=100.0)
    account.buy("AAPL", 1, price=130.0)  # updates last price on the position
    position = account.snapshot()["positions"][0]
    assert position["average_entry_price"] == pytest.approx(110.0)
    assert position["unrealized_pnl"] == pytest.approx(60.0)


def test_insufficient_cash_and_oversell_are_rejected(account):
    with pytest.raises(PaperTradingError, match="Insufficient virtual cash"):
        account.buy("AAPL", 1_000, price=100.0)
    with pytest.raises(PaperTradingError, match="No virtual position"):
        account.sell("AAPL", 1, price=100.0)
    account.buy("AAPL", 1, price=100.0)
    with pytest.raises(PaperTradingError, match="Cannot sell"):
        account.sell("AAPL", 2, price=100.0)


def test_reset_restores_starting_balance(account):
    account.buy("AAPL", 1, price=100.0)
    account.reset()
    snapshot = account.snapshot()
    assert snapshot["cash"] == pytest.approx(10_000.0)
    assert snapshot["positions"] == []
    assert snapshot["trades"] == []
    assert "virtual funds only" in snapshot["disclaimer"]


def test_paper_api_trade_and_reset_flow(client):
    client.post("/api/paper/reset")
    response = client.post(
        "/api/paper/trade",
        json={"symbol": "AAPL", "side": "buy", "quantity": 2, "price": 100.0},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["cash"] == pytest.approx(9_800.0)
    assert body["positions"][0]["quantity"] == 2

    response = client.post(
        "/api/paper/trade",
        json={"symbol": "AAPL", "side": "sell", "quantity": 2, "price": 110.0},
    )
    assert response.status_code == 200
    assert response.json()["total_realized_pnl"] == pytest.approx(20.0)

    reset = client.post("/api/paper/reset")
    assert reset.json()["cash"] == pytest.approx(10_000.0)


def test_paper_api_rejects_bad_orders(client):
    client.post("/api/paper/reset")
    huge = client.post(
        "/api/paper/trade",
        json={"symbol": "AAPL", "side": "buy", "quantity": 10_000, "price": 100.0},
    )
    assert huge.status_code == 400
    invalid_side = client.post(
        "/api/paper/trade",
        json={"symbol": "AAPL", "side": "short", "quantity": 1, "price": 100.0},
    )
    assert invalid_side.status_code == 422
