"""Separate-process bot worker tests (SQLite, temporary account only).

The API service runs in external mode (durable intent only, no thread) while
``BotWorkerSupervisor`` instances with distinct worker ids compete for the
per-account lease. No real account database is touched.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
import pytest

import app.services.bot_trading as bot_service
from app.data import MarketData, generate_demo_data
from app.services.bot_worker import BotAccountScope, BotWorkerSupervisor
from app.services.bot_trading import AutomatedPaperTradingService
from app.services.paper_storage import (
    acquire_bot_lease,
    load_bot_state_record,
    release_bot_lease,
    renew_bot_lease,
    save_bot_state,
)
from app.services.paper_trading import PaperTradingAccount


def _install_bullish_market(monkeypatch):
    frame = generate_demo_data("AAPL", "1d", "6mo", count=60)
    frame.index = frame.index - pd.Timedelta(days=2)
    close = float(frame["close"].iloc[-1])
    monkeypatch.setattr(
        bot_service,
        "get_ohlcv",
        lambda symbol, interval, range_, *, allow_demo=True, provider="deriv": MarketData(
            frame=frame.copy(deep=True),
            source="live",
            symbol=symbol,
            provider_symbol=symbol,
            provider_status="ok",
            completeness_known=True,
        ),
    )
    monkeypatch.setattr(
        bot_service,
        "build_analysis",
        lambda _frame, _interval: {
            "trend": {"direction": "uptrend"},
            "moving_averages": {
                "SMA short": [{"value": close * 0.98}],
                "SMA long": [{"value": close * 0.96}],
            },
            "rsi": [{"value": 55.0}],
            "macd": {
                "macd": [{"value": 1.0}],
                "signal": [{"value": 0.5}],
                "histogram": [{"value": 0.5}],
            },
            "volume": {
                "observation": "above_average",
                "relative_volume": 1.4,
                "price_relation": "Price rose with above-average volume.",
            },
            "volatility": {"classification": "moderate"},
            "patterns": {"patterns": [{"name": "Bullish engulfing", "direction": "bullish"}]},
        },
    )
    monkeypatch.setattr(
        bot_service,
        "build_evidence_items",
        lambda _analysis, _interval: [{"category": "bullish"}, {"category": "bullish"}],
    )
    return frame


def _wait_until(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _supervisor(account, db_path, worker_id):
    scope = BotAccountScope(user_id=0, db_path=Path(db_path))
    return BotWorkerSupervisor(
        worker_id=worker_id,
        poll_seconds=0.01,
        scan_seconds=0.05,
        account_factory=lambda _scope: account,
        scopes_provider=lambda: [scope],
    )


def _buys(account):
    return [t for t in account.snapshot()["trades"] if t["side"] == "buy"]


def test_only_one_worker_owns_account_and_api_stop_finalizes(tmp_path, monkeypatch):
    _install_bullish_market(monkeypatch)
    db_path = tmp_path / "worker.sqlite3"
    account = PaperTradingAccount(db_path=db_path)

    # API mode: durable START only, no in-process thread.
    api = AutomatedPaperTradingService(account, manage_worker_thread=False, poll_seconds=0.01)
    started = api.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert started.status == "Starting"
    session_id = started.session.id
    assert api._worker is None
    time.sleep(0.2)
    assert _buys(account) == []

    first = _supervisor(account, db_path, "worker-one")
    second = _supervisor(account, db_path, "worker-two")
    try:
        assert first.run_once() == 1
        assert _wait_until(lambda: len(_buys(account)) == 1)
        # The competing worker never claims the lease or trades.
        assert second.run_once() == 0
        time.sleep(0.3)
        assert len(_buys(account)) == 1

        # API sees the external worker's progress from durable state.
        api_status = api.status()
        assert api_status.status == "Running"
        assert api_status.session.id == session_id
        assert api_status.session.entries == 1

        # Duplicate external START for the same selection is idempotent.
        duplicate = api.start(
            symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance"
        )
        assert duplicate.session.id == session_id

        # Explicit STOP persists Stopping intent while the lease is live;
        # the owning worker finalizes it and places no further orders.
        stopped = api.stop()
        assert stopped.status == "Stopping"
        assert _wait_until(lambda: api.status().status == "Stopped")
        trades_after_stop = account.snapshot()["trades"]
        time.sleep(0.3)
        assert account.snapshot()["trades"] == trades_after_stop
        assert len(_buys(account)) == 1

        # Supervisor cleanup releases the lease once the thread has exited.
        assert _wait_until(lambda: first.run_once() == 0)
        record = load_bot_state_record(db_path)
        assert record["payload"]["status"] == "Stopped"
        assert record["owner_id"] is None
    finally:
        first.shutdown()
        second.shutdown()


def test_worker_recovery_after_restart_same_session_no_duplicate(tmp_path, monkeypatch):
    _install_bullish_market(monkeypatch)
    db_path = tmp_path / "worker-restart.sqlite3"
    account = PaperTradingAccount(db_path=db_path)
    api = AutomatedPaperTradingService(account, manage_worker_thread=False, poll_seconds=0.01)
    started = api.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    session_id = started.session.id

    first = _supervisor(account, db_path, "worker-one")
    assert first.run_once() == 1
    assert _wait_until(lambda: len(_buys(account)) == 1)
    first.shutdown()  # graceful worker exit releases the lease, keeps session

    # A fresh API instance still reflects the durable active session.
    api_after_restart = AutomatedPaperTradingService(
        account, manage_worker_thread=False, poll_seconds=0.01
    )
    assert api_after_restart.status().session.id == session_id
    assert api_after_restart.status().status in {"Starting", "Running", "Paused"}

    second = _supervisor(account, db_path, "worker-two")
    try:
        assert second.run_once() == 1
        assert _wait_until(
            lambda: api_after_restart.status().session.entries == 1
        )
        time.sleep(0.3)
        assert len(_buys(account)) == 1  # processed candle not re-traded
        stopped = api_after_restart.stop()
        assert stopped.status in {"Stopping", "Stopped"}
        assert _wait_until(lambda: api_after_restart.status().status == "Stopped")
    finally:
        second.shutdown()


def test_bot_lease_concurrent_claim_has_exactly_one_winner(tmp_path):
    db_path = tmp_path / "lease.sqlite3"
    save_bot_state({"status": "Running"}, db_path)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda i: acquire_bot_lease(
                    db_path, owner_id=f"owner-{i}", ttl_seconds=30
                ),
                range(8),
            )
        )
    assert results.count(True) == 1
    winner = f"owner-{results.index(True)}"

    # Only the recorded owner can renew/release.
    assert renew_bot_lease(db_path, owner_id="intruder", ttl_seconds=30) is False
    assert renew_bot_lease(db_path, owner_id=winner, ttl_seconds=30) is True
    release_bot_lease(db_path, owner_id="intruder")
    assert load_bot_state_record(db_path)["owner_id"] == winner
    release_bot_lease(db_path, owner_id=winner)
    assert load_bot_state_record(db_path)["owner_id"] is None
    assert acquire_bot_lease(db_path, owner_id="after-release", ttl_seconds=30) is True


def test_bot_state_cas_rejects_stale_writer(tmp_path):
    db_path = tmp_path / "cas.sqlite3"
    assert save_bot_state({"status": "Running"}, db_path, expected_version=0) is True
    assert save_bot_state({"status": "Stopping"}, db_path, expected_version=1) is True
    # A stale worker still holding version 0/1 cannot resurrect the session.
    assert save_bot_state({"status": "Running"}, db_path, expected_version=1) is False
    record = load_bot_state_record(db_path)
    assert record["payload"]["status"] == "Stopping"
    assert record["state_version"] == 2
