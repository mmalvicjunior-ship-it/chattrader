"""Focused tests for the workspace account, P&L, and analytics API.

All accounts use temporary SQLite databases. The user's paper-trading database is
never read, written, or reset by these tests.
"""

import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.data import LatestClose, market_data
from app.api import paper as paper_api
from app.main import app
from app.services import paper_trading
from app.services.paper_storage import SCHEMA_VERSION
from app.services.paper_trading import PaperTradingAccount, PaperTradingError


@pytest.fixture
def account(tmp_path):
    return PaperTradingAccount(db_path=tmp_path / "workspace.sqlite3")


@pytest.fixture
def client(tmp_path, monkeypatch):
    virtual_account = PaperTradingAccount(db_path=tmp_path / "workspace-api.sqlite3")
    monkeypatch.setattr(paper_api, "paper_account", virtual_account)
    return TestClient(app), virtual_account


def db_bytes(path):
    return path.read_bytes()


def integrity_ok(path):
    connection = sqlite3.connect(path)
    try:
        return connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()


def market_mark(price, *, source="live", age_seconds=10, provider="Test public feed"):
    timestamp = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    return LatestClose(
        price,
        source,
        provider=provider,
        price_timestamp_iso=timestamp.isoformat().replace("+00:00", "Z"),
        price_age_seconds=age_seconds,
    )


def test_empty_snapshot_has_honest_zero_analytics(account):
    snapshot = account.snapshot(mark_prices=True, price_lookup=lambda symbol: (999.0, "live"))

    assert snapshot["available_balance"] == pytest.approx(10_000.0)
    assert snapshot["total_equity"] == pytest.approx(10_000.0)
    assert snapshot["total_realized_pnl"] == pytest.approx(0.0)
    assert snapshot["total_unrealized_pnl"] == pytest.approx(0.0)
    assert snapshot["total_pnl"] == pytest.approx(0.0)
    assert snapshot["open_position_count"] == 0
    assert snapshot["closed_trade_count"] == 0
    assert snapshot["account_epoch"] >= 1
    assert snapshot["valuation_source"] == "last_fill"
    assert snapshot["performance"]["equity_curve"] == []
    assert snapshot["performance"]["realized_pnl_history"] == []
    assert snapshot["performance"]["has_history"] is False
    assert snapshot["performance"]["has_closed_trades"] is False
    assert snapshot["performance"]["win_rate"] is None
    assert snapshot["performance"]["largest_gain"] is None
    assert snapshot["performance"]["largest_loss"] is None


def test_marked_snapshot_matches_cash_positions_and_realised_pnl(account):
    account.buy("AAPL", 2, price=100.0)
    account.sell("AAPL", 1, price=120.0)

    snapshot = account.snapshot(
        mark_prices=True,
        price_lookup=lambda symbol: market_mark(130.0),
    )

    position = snapshot["positions"][0]
    assert position["status"] == "open"
    assert position["direction"] == "long"
    assert position["current_price"] == pytest.approx(130.0)
    assert position["current_price_source"] == "live"
    assert position["valuation_status"] == "fresh"
    assert position["valuation_timestamp"]
    assert snapshot["valuation_status"] == "fresh"
    assert snapshot["valuation_available"] is True
    assert snapshot["valuation_timestamp"]
    assert position["market_value"] == pytest.approx(130.0)
    assert position["unrealized_pnl"] == pytest.approx(30.0)
    assert position["opened_at"]

    # 10,000 - 2*100 + 1*120 = 9,920 cash; one remaining share marked at 130.
    assert snapshot["cash"] == pytest.approx(9_920.0)
    assert snapshot["available_balance"] == pytest.approx(9_920.0)
    assert snapshot["total_equity"] == pytest.approx(10_050.0)
    assert snapshot["total_realized_pnl"] == pytest.approx(20.0)
    assert snapshot["total_unrealized_pnl"] == pytest.approx(30.0)
    assert snapshot["total_pnl"] == pytest.approx(50.0)
    assert snapshot["closed_trade_count"] == 1
    assert snapshot["valuation_source"] == "live"
    assert integrity_ok(account.db_path)


def test_unrealized_pnl_tracks_successive_fresh_public_marks_without_persisting_them(account):
    account.buy("AAPL", 1, price=100.0)
    before = db_bytes(account.db_path)

    first = account.snapshot(
        mark_prices=True,
        price_lookup=lambda symbol: market_mark(110.0),
    )
    second = account.snapshot(
        mark_prices=True,
        price_lookup=lambda symbol: market_mark(115.0),
    )

    assert first["total_unrealized_pnl"] == pytest.approx(10.0)
    assert second["total_unrealized_pnl"] == pytest.approx(15.0)
    assert second["total_equity"] == pytest.approx(10_015.0)
    assert db_bytes(account.db_path) == before


def test_unavailable_mark_is_not_presented_as_a_current_price(account):
    account.buy("MSFT", 1, price=200.0)

    def unavailable(symbol):
        raise RuntimeError("provider unavailable")

    snapshot = account.snapshot(mark_prices=True, price_lookup=unavailable)
    position = snapshot["positions"][0]

    assert position["current_price"] is None
    assert position["current_price_source"] == "unavailable"
    assert position["valuation_status"] == "unavailable"
    assert "unavailable" in position["price_note"]
    assert position["last_price"] == pytest.approx(200.0)
    assert snapshot["available_balance"] == pytest.approx(9_800.0)
    assert snapshot["total_equity"] is None
    assert snapshot["total_unrealized_pnl"] is None
    assert snapshot["total_pnl"] is None
    assert snapshot["valuation_status"] == "unavailable"
    assert snapshot["valuation_available"] is False


def test_history_and_analytics_use_only_recorded_fills(account):
    account.buy("TSLA", 2, price=100.0)
    account.buy("TSLA", 2, price=120.0)  # average entry becomes 110
    account.sell("TSLA", 2, price=130.0)  # realised 40 on a 2-share exit
    account.sell("TSLA", 1, price=90.0)  # realised -20 on a partial exit

    snapshot = account.snapshot(
        mark_prices=True,
        price_lookup=lambda symbol: market_mark(95.0),
    )
    trades = snapshot["trades"]
    performance = snapshot["performance"]

    assert [trade["side"] for trade in trades] == ["buy", "buy", "sell", "sell"]
    assert trades[0]["entry_price"] == pytest.approx(100.0)
    assert trades[0]["exit_price"] is None
    assert trades[2]["entry_price"] == pytest.approx(110.0)
    assert trades[2]["exit_price"] == pytest.approx(130.0)
    assert trades[3]["realized_pnl"] == pytest.approx(-20.0)
    assert trades[0]["cash_after"] == pytest.approx(9_800.0)
    assert trades[0]["equity_after"] == pytest.approx(10_000.0)
    assert trades[2]["cash_after"] == pytest.approx(9_820.0)
    assert trades[2]["equity_after"] == pytest.approx(10_080.0)

    assert performance["closed_trade_count"] == 2
    assert performance["winning_trade_count"] == 1
    assert performance["losing_trade_count"] == 1
    assert performance["win_rate"] == pytest.approx(50.0)
    assert performance["largest_gain"] == pytest.approx(40.0)
    assert performance["largest_loss"] == pytest.approx(-20.0)
    assert len(performance["equity_curve"]) == 6  # start + four fills + current mark
    assert performance["equity_curve"][0]["label"] == "start"
    assert performance["equity_curve"][-1]["label"] == "current"
    assert len(performance["realized_pnl_history"]) == 2
    assert performance["realized_pnl_history"][-1]["cumulative_realized_pnl"] == pytest.approx(20.0)


def test_marked_api_endpoint_forwards_query_without_writing_database(client, monkeypatch):
    api_client, virtual_account = client
    virtual_account.buy("AAPL", 1, price=100.0)
    monkeypatch.setattr(
        paper_trading, "get_latest_market_mark", lambda symbol: market_mark(112.0)
    )
    before = db_bytes(virtual_account.db_path)

    response = api_client.get("/api/paper/account", params={"mark_prices": "true"})

    assert response.status_code == 200
    body = response.json()
    assert body["positions"][0]["current_price"] == pytest.approx(112.0)
    assert body["total_equity"] == pytest.approx(10_012.0)
    assert body["account_epoch"] >= 1
    assert body["performance"]["has_history"] is True
    assert db_bytes(virtual_account.db_path) == before
    assert integrity_ok(virtual_account.db_path)


def test_stale_mark_is_reported_unavailable_without_using_fill_as_current(account):
    account.buy("MSFT", 1, price=200.0)

    snapshot = account.snapshot(
        mark_prices=True,
        price_lookup=lambda symbol: market_mark(240.0, age_seconds=MAX_TEST_MARK_AGE_SECONDS),
    )

    position = snapshot["positions"][0]
    assert position["valuation_status"] == "stale"
    assert position["current_price"] is None
    assert position["valuation_timestamp"]
    assert snapshot["valuation_timestamp"]
    assert "stale" in position["price_note"]
    assert snapshot["total_equity"] is None
    assert snapshot["total_pnl"] is None


MAX_TEST_MARK_AGE_SECONDS = 301


def test_demo_mark_is_not_used_for_live_position_valuation(account):
    account.buy("AAPL", 1, price=100.0)

    snapshot = account.snapshot(
        mark_prices=True,
        price_lookup=lambda symbol: market_mark(150.0, source="demo"),
    )

    assert snapshot["positions"][0]["current_price"] is None
    assert snapshot["positions"][0]["valuation_status"] == "unavailable"
    assert snapshot["total_equity"] is None
    assert snapshot["total_unrealized_pnl"] is None


def test_multiple_open_positions_require_fresh_marks_for_total_equity(account):
    account.buy("AAPL", 2, price=100.0)
    account.buy("MSFT", 1, price=200.0)
    marks = {"AAPL": market_mark(110.0), "MSFT": market_mark(190.0)}

    snapshot = account.snapshot(
        mark_prices=True,
        price_lookup=lambda symbol: marks[symbol],
    )

    assert snapshot["valuation_status"] == "fresh"
    assert snapshot["total_equity"] == pytest.approx(10_010.0)
    assert snapshot["total_unrealized_pnl"] == pytest.approx(10.0)
    assert snapshot["total_pnl"] == pytest.approx(10.0)
    assert [position["current_price"] for position in snapshot["positions"]] == [110.0, 190.0]


def test_one_unavailable_position_makes_aggregate_equity_unavailable(account):
    account.buy("AAPL", 1, price=100.0)
    account.buy("MSFT", 1, price=200.0)
    marks = {"AAPL": market_mark(110.0), "MSFT": None}

    def lookup(symbol):
        if marks[symbol] is None:
            raise RuntimeError("market unavailable")
        return marks[symbol]

    snapshot = account.snapshot(mark_prices=True, price_lookup=lookup)

    assert snapshot["positions"][0]["valuation_status"] == "fresh"
    assert snapshot["positions"][1]["valuation_status"] == "unavailable"
    assert snapshot["unavailable_position_count"] == 1
    assert snapshot["available_balance"] == pytest.approx(9_700.0)
    assert snapshot["total_equity"] is None
    assert snapshot["total_pnl"] is None


def test_non_finite_values_are_rejected_without_touching_database(account):
    account.snapshot()  # create and initialise the temporary database first
    before = db_bytes(account.db_path)

    with pytest.raises(PaperTradingError, match="positive number"):
        account.buy("AAPL", float("nan"), price=100.0)
    with pytest.raises(PaperTradingError, match="Price must be positive"):
        account.buy("AAPL", 1, price=float("inf"))

    assert db_bytes(account.db_path) == before
    assert integrity_ok(account.db_path)


def test_market_marks_pass_provider_ids_not_display_labels(monkeypatch):
    """Regression: display labels are not valid get_ohlcv provider arguments."""
    calls = []

    def fake_get_ohlcv(symbol, interval, range_, *, allow_demo, provider):
        calls.append(
            {
                "symbol": symbol,
                "interval": interval,
                "range": range_,
                "allow_demo": allow_demo,
                "provider": provider,
            }
        )
        return SimpleNamespace(
            source="live",
            frame=SimpleNamespace(empty=False),
            latest_close=123.45,
            provider=(
                market_data.KRAKEN_PROVIDER
                if provider == market_data.KRAKEN_PROVIDER_ID
                else market_data.DERIV_PROVIDER
            ),
            symbol=symbol,
            provider_symbol="X",
            fetched_at_iso="2026-12-02T00:00:00+00:00",
            freshness_seconds=1.0,
            latest_candle_at_iso="2026-12-02T00:00:00+00:00",
            latest_candle_age_seconds=5.0,
        )

    monkeypatch.setattr(market_data, "get_ohlcv", fake_get_ohlcv)

    kraken_mark = market_data.get_latest_market_mark("LINKUSD")
    deriv_mark = market_data.get_latest_market_mark("R50")

    assert [call["provider"] for call in calls] == ["kraken", "deriv"]
    assert all(call["allow_demo"] is False for call in calls)
    assert all(call["interval"] == "1m" for call in calls)
    # The returned value stays a two-item tuple for existing callers.
    assert kraken_mark[:2] == (123.45, "live")
    assert kraken_mark.provider == market_data.KRAKEN_PROVIDER
    assert deriv_mark.provider == market_data.DERIV_PROVIDER


def test_reset_preserves_schema_and_exposes_account_epoch(account):
    account.buy("AAPL", 1, price=100.0)
    snapshot = account.snapshot()
    account.reset()
    after = account.snapshot()

    assert after["account_epoch"] == snapshot["account_epoch"] + 1
    assert after["cash"] == pytest.approx(10_000.0)
    assert after["closed_trade_count"] == 0
    assert after["performance"]["has_history"] is False
    connection = sqlite3.connect(account.db_path)
    try:
        version = connection.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()[0]
    finally:
        connection.close()
    assert int(version) == SCHEMA_VERSION
    assert integrity_ok(account.db_path)
