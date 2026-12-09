"""Regressions for paper-trading replay provenance.

The history ledger must start from the persisted original starting balance (the
initial virtual deposit) and replay the recorded fills. It must never start from
the cash balance left after those fills, and a restarted process must not replace
the persisted starting balance with a constructor default.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.data import LatestClose
from app.services.paper_trading import PaperTradingAccount


def _fresh_mark(price: float) -> LatestClose:
    timestamp = datetime.now(timezone.utc) - timedelta(seconds=10)
    return LatestClose(
        price,
        "live",
        provider="Test public feed",
        price_timestamp_iso=timestamp.isoformat().replace("+00:00", "Z"),
        price_age_seconds=10,
    )


def test_replay_starts_from_starting_balance_not_post_trade_cash(tmp_path):
    account = PaperTradingAccount(
        db_path=tmp_path / "history-replay.sqlite3",
        starting_balance=5_000.0,
    )
    account.buy("AAPL", 2, price=100.0)
    account.buy("MSFT", 1, price=200.0)
    account.sell("AAPL", 1, price=150.0)

    snapshot = account.snapshot(
        mark_prices=True,
        price_lookup=lambda symbol: _fresh_mark(180.0),
    )
    trades = snapshot["trades"]
    curve = snapshot["performance"]["equity_curve"]

    # A replay seeded with final cash ($4,750) would not produce these values.
    assert snapshot["starting_balance"] == pytest.approx(5_000.0)
    assert snapshot["cash"] == pytest.approx(4_750.0)
    assert curve[0]["label"] == "start"
    assert curve[0]["equity"] == pytest.approx(5_000.0)
    assert trades[0]["cash_after"] == pytest.approx(4_800.0)
    assert trades[0]["equity_after"] == pytest.approx(5_000.0)
    assert trades[1]["cash_after"] == pytest.approx(4_600.0)
    assert trades[1]["equity_after"] == pytest.approx(5_000.0)
    assert trades[2]["cash_after"] == pytest.approx(4_750.0)
    assert trades[2]["equity_after"] == pytest.approx(5_100.0)

    assert snapshot["total_realized_pnl"] == pytest.approx(50.0)
    assert snapshot["total_unrealized_pnl"] == pytest.approx(60.0)
    assert snapshot["total_equity"] == pytest.approx(5_110.0)
    assert snapshot["total_pnl"] == pytest.approx(110.0)
    assert curve[-1]["label"] == "current"
    assert curve[-1]["equity"] == pytest.approx(5_110.0)
    assert curve[-1]["realized_pnl"] == pytest.approx(50.0)
    assert curve[-1]["unrealized_pnl"] == pytest.approx(60.0)
    realized_history = snapshot["performance"]["realized_pnl_history"]
    assert realized_history[-1]["cumulative_realized_pnl"] == pytest.approx(50.0)
    assert "recorded simulated fills" in snapshot["performance"]["note"]


def test_restarted_account_replays_persisted_starting_balance(tmp_path):
    db_path = tmp_path / "restarted-history.sqlite3"
    first = PaperTradingAccount(db_path=db_path, starting_balance=5_000.0)
    first.buy("AAPL", 1, price=100.0)
    first.sell("AAPL", 1, price=120.0)

    # A different constructor default must never rewrite stored account history.
    restarted = PaperTradingAccount(db_path=db_path, starting_balance=99_999.0)
    snapshot = restarted.snapshot()
    trades = snapshot["trades"]

    assert snapshot["starting_balance"] == pytest.approx(5_000.0)
    assert snapshot["cash"] == pytest.approx(5_020.0)
    assert snapshot["performance"]["equity_curve"][0]["equity"] == pytest.approx(5_000.0)
    assert trades[0]["cash_after"] == pytest.approx(4_900.0)
    assert trades[1]["cash_after"] == pytest.approx(5_020.0)
    assert snapshot["total_realized_pnl"] == pytest.approx(20.0)
    assert snapshot["performance"]["realized_pnl_history"][0]["cumulative_realized_pnl"] == pytest.approx(20.0)
