"""Tests for deterministic automated paper trading.

Every test uses a temporary SQLite database. The real paper-trading account is
never read, written, or reset. No broker, real order, or live account is used.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import app.services.bot_trading as bot_service
from app.api import bot as bot_api
from app.data import MarketData, MarketDataError, generate_demo_data
from app.main import app
from app.models.schemas import EvidenceItem
from app.services.bot_trading import (
    ACTIVE_STATUSES,
    AutomatedPaperTradingService,
    BotStateError,
    BotValidationError,
    evaluate_price_exit,
    evaluate_signal,
    stop_loss_level,
    take_profit_level,
    validate_market_frame,
)
from app.services.paper_storage import utc_now
from app.services.paper_trading import PaperTradingAccount

client = TestClient(app)


def wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def clock():
    return {"value": 1000.0}


@pytest.fixture
def service(tmp_path, clock, monkeypatch):
    account = PaperTradingAccount(db_path=tmp_path / "bot.sqlite3")
    bot = AutomatedPaperTradingService(
        account,
        poll_seconds=0.02,
        clock=lambda: clock["value"],
        utc_now_fn=utc_now,
        stop_join_seconds=0.05,
    )
    monkeypatch.setattr(bot_api, "bot", bot)
    yield bot
    if bot._status in ACTIVE_STATUSES or bot._status == "Risk Limit Reached":
        bot.stop()


def demo_frame(symbol: str = "AAPL") -> "object":
    """Return a historical frame whose newest 1d candle is already complete."""
    frame = generate_demo_data(symbol, "1d", "6mo", count=60)
    frame.index = frame.index - pd.Timedelta(days=2)
    return frame


def install_market(
    monkeypatch,
    frame=None,
    source: str = "live",
    *,
    provider_status: str = "ok",
    provider_error: str | None = None,
    completeness_known: bool = True,
):
    holder = {
        "frame": frame if frame is not None else demo_frame(),
        "source": source,
        "provider_status": provider_status,
        "provider_error": provider_error,
        "completeness_known": completeness_known,
        "providers": [],
    }

    def fake_get_ohlcv(symbol, interval, range_, *, allow_demo=True, provider="deriv"):
        holder["providers"].append(provider)
        return MarketData(
            frame=holder["frame"].copy(deep=True),
            source=holder["source"],
            symbol=symbol,
            provider_symbol=symbol,
            provider_status=holder["provider_status"],
            provider_error=holder["provider_error"],
            completeness_known=holder["completeness_known"],
        )

    monkeypatch.setattr(bot_service, "get_ohlcv", fake_get_ohlcv)
    return holder


def install_noop_thread(monkeypatch):
    """Track bot thread creation without running a market-data worker."""
    created = []

    class NoopThread:
        def __init__(self, *args, **kwargs):
            self.name = kwargs.get("name")
            self.started = False
            created.append(self)

        def start(self):
            self.started = True

        def is_alive(self):
            return False

    monkeypatch.setattr(
        bot_service,
        "threading",
        SimpleNamespace(
            Event=threading.Event,
            Thread=NoopThread,
            current_thread=threading.current_thread,
        ),
    )
    return created


def install_blocking_market(monkeypatch):
    """Market data that can be deterministically blocked and released."""
    entered = threading.Event()
    release = threading.Event()
    holder = install_market(monkeypatch)

    def blocking_get_ohlcv(symbol, interval, range_, *, allow_demo=True, provider="deriv"):
        holder["providers"].append(provider)
        entered.set()
        assert release.wait(timeout=2.0), "blocked market data was never released"
        return MarketData(
            frame=holder["frame"].copy(deep=True),
            source=holder["source"],
            symbol=symbol,
            provider_status=holder["provider_status"],
            provider_error=holder["provider_error"],
            completeness_known=holder["completeness_known"],
        )

    monkeypatch.setattr(bot_service, "get_ohlcv", blocking_get_ohlcv)
    return holder, entered, release


def start_and_trade(service, monkeypatch):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)
    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)
    return holder


def bullish_analysis(frame):
    close = float(frame["close"].iloc[-1])
    return {
        "trend": {"direction": "uptrend", "detail": "Shorter average above longer average."},
        "moving_averages": {
            "SMA short": [{"time": "now", "value": close * 0.98}],
            "SMA long": [{"time": "now", "value": close * 0.96}],
        },
        "rsi": [{"time": "now", "value": 55.0}],
        "macd": {
            "macd": [{"time": "now", "value": 1.0}],
            "signal": [{"time": "now", "value": 0.5}],
            "histogram": [{"time": "now", "value": 0.5}],
        },
        "volume": {
            "observation": "above_average",
            "relative_volume": 1.4,
            "price_relation": "Price rose with above-average volume.",
        },
        "volatility": {"classification": "moderate"},
        "patterns": {
            "patterns": [
                {
                    "name": "Bullish engulfing",
                    "time": "now",
                    "direction": "bullish",
                    "explanation": "Past candle shape only.",
                    "strength": "moderate",
                    "rule": "test rule",
                }
            ]
        },
    }


def bullish_evidence():
    return [
        EvidenceItem(
            category="bullish",
            label="Trend",
            detail="Past sample leans upward.",
            source_field="trend.direction",
        ),
        EvidenceItem(
            category="bullish",
            label="Moving averages",
            detail="Short average is above long average.",
            source_field="moving_averages",
        ),
        EvidenceItem(
            category="neutral",
            label="Volume",
            detail="Participation context.",
            source_field="volume.observation",
        ),
    ]


def conflicting_evidence():
    return [
        EvidenceItem(category="bullish", label="Trend", detail="Up.", source_field="trend"),
        EvidenceItem(category="bearish", label="MACD", detail="Down.", source_field="macd"),
        EvidenceItem(
            category="conflicting",
            label="Evidence agreement",
            detail="Mixed.",
            source_field="evidence.combined",
        ),
    ]


def exit_analysis(frame):
    analysis = bullish_analysis(frame)
    close = float(frame["close"].iloc[-1])
    analysis["trend"]["direction"] = "downtrend"
    analysis["moving_averages"]["SMA short"] = [{"time": "now", "value": close * 1.02}]
    analysis["rsi"] = [{"time": "now", "value": 72.0}]
    analysis["macd"]["histogram"] = [{"time": "now", "value": -0.6}]
    analysis["patterns"]["patterns"] = []
    return analysis


def install_bullish(monkeypatch):
    monkeypatch.setattr(
        bot_service,
        "build_analysis",
        lambda frame, interval: bullish_analysis(frame),
    )
    monkeypatch.setattr(bot_service, "build_evidence_items", lambda analysis, interval: bullish_evidence())


def install_bearish(monkeypatch):
    monkeypatch.setattr(
        bot_service,
        "build_analysis",
        lambda frame, interval: exit_analysis(frame),
    )
    monkeypatch.setattr(
        bot_service,
        "build_evidence_items",
        lambda analysis, interval: [
            EvidenceItem(category="bearish", label="Trend", detail="Down.", source_field="trend"),
            EvidenceItem(category="bearish", label="MACD", detail="Down.", source_field="macd"),
        ],
    )


def lower_close(frame, fraction: float):
    changed = frame.copy(deep=True)
    last = changed.iloc[-1].copy()
    last["close"] = float(last["close"]) * (1.0 - fraction)
    last["low"] = min(float(last["low"]), float(last["close"]))
    changed.iloc[-1] = last
    return changed


def next_candle(frame, fraction: float = 0.0):
    changed = frame.copy(deep=True)
    changed = changed.iloc[1:].copy()
    last = changed.iloc[-1].copy()
    last["close"] = float(last["close"]) * (1.0 + fraction)
    last["high"] = max(float(last["high"]), float(last["close"]))
    last["low"] = min(float(last["low"]), float(last["close"]))
    # Advance only far enough to create a new completed candle while staying
    # inside the documented clock-skew and freshness limits.
    last.name = changed.index[-1] + pd.Timedelta(minutes=1)
    changed.iloc[-1] = last
    changed.index = list(changed.index[:-1]) + [last.name]
    return changed


def test_status_starts_stopped_and_routes_are_registered(service):
    response = client.get("/api/bot/status")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "Stopped"
    assert body["settings"]["max_session_loss"] == 1.5
    paths = client.get("/openapi.json").json()["paths"]
    assert {
        "/api/bot/status",
        "/api/bot/start",
        "/api/bot/pause",
        "/api/bot/resume",
        "/api/bot/stop",
        "/api/bot/session",
        "/api/bot/history",
        "/api/bot/settings",
    } <= set(paths)


def test_start_and_stop_lifecycle(service, monkeypatch):
    install_market(monkeypatch)
    install_bullish(monkeypatch)

    started = client.post(
        "/api/bot/start",
        json={"symbol": "AAPL", "interval": "1d", "range": "6mo", "provider": "yahoo-finance"},
    )
    assert started.status_code == 200
    assert started.json()["status"] in ("Starting", "Running")
    assert wait_until(lambda: client.get("/api/bot/status").json()["status"] == "Running")

    stopped = client.post("/api/bot/stop")
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "Stopped"
    assert stopped.json()["session"]["stop_reason"] == "Manual stop"
    assert any(item["type"] == "stop" for item in stopped.json()["activity"])


def test_manual_pause_blocks_evaluation_and_resume_continues_same_session(service, monkeypatch):
    holder = start_and_trade(service, monkeypatch)
    session_id = service.status().session.id
    before_candle = service.status().session.last_candle_time
    assert before_candle

    paused = client.post("/api/bot/pause")
    assert paused.status_code == 200
    assert paused.json()["status"] == "Paused"
    assert paused.json()["session"]["manual_paused"] is True
    assert paused.json()["session"]["id"] == session_id
    assert any(item["type"] == "pause" for item in paused.json()["activity"])

    # Idempotent: pausing again changes nothing.
    again = client.post("/api/bot/pause")
    assert again.status_code == 200
    assert again.json()["session"]["id"] == session_id

    # A fresh completed candle arriving while manually paused must not be
    # evaluated (and therefore cannot create a simulated trade).
    holder["frame"] = next_candle(holder["frame"], 0.01)
    time.sleep(0.3)
    held = service.status()
    assert held.status == "Paused"
    assert held.session.manual_paused is True
    assert held.session.last_candle_time == before_candle
    assert held.session.entries == 1
    assert len([t for t in held.account.trades if t.side == "buy"]) == 1

    resumed = client.post("/api/bot/resume")
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "Running"
    assert resumed.json()["session"]["manual_paused"] is False
    assert resumed.json()["session"]["id"] == session_id
    assert any(item["type"] == "resume" for item in resumed.json()["activity"])

    # The same session now processes the new candle exactly once; the
    # already-entered position is not duplicated.
    assert wait_until(
        lambda: service.status().session.last_candle_time != before_candle
    )
    time.sleep(0.15)
    after = service.status()
    assert after.session.id == session_id
    assert after.session.entries == 1
    assert len([t for t in after.account.trades if t.side == "buy"]) == 1

    # Resume while running (not manually paused) is a harmless no-op.
    noop = client.post("/api/bot/resume")
    assert noop.status_code == 200
    assert noop.json()["session"]["id"] == session_id


def test_pause_and_resume_require_an_active_session(service):
    assert client.post("/api/bot/pause").status_code == 409
    assert client.post("/api/bot/resume").status_code == 409
    assert client.get("/api/bot/status").json()["status"] == "Stopped"


def test_stop_from_manual_pause_clears_the_pause_flag(service, monkeypatch):
    start_and_trade(service, monkeypatch)
    assert client.post("/api/bot/pause").status_code == 200

    stopped = client.post("/api/bot/stop")
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "Stopped"
    assert stopped.json()["session"]["manual_paused"] is False
    assert stopped.json()["session"]["stop_reason"] == "Manual stop"


def test_bot_stays_starting_until_fresh_market_evaluation_succeeds(service, monkeypatch):
    _, entered, release = install_blocking_market(monkeypatch)
    install_bullish(monkeypatch)

    service.start(
        symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance"
    )
    assert entered.wait(1.0)
    starting = service.status()
    assert starting.status == "Starting"
    assert starting.session.last_evaluated_at is None
    assert starting.session.last_signal is None

    release.set()
    assert wait_until(lambda: service.status().status == "Running")
    evaluated = service.status().session
    assert evaluated.last_evaluated_at
    assert evaluated.last_signal is not None
    assert evaluated.last_signal.action == "buy"
    assert evaluated.last_signal.score >= 7


def test_duplicate_start_is_idempotent_for_same_selection(service, monkeypatch):
    install_market(monkeypatch)
    install_bullish(monkeypatch)
    payload = {"symbol": "MSFT", "interval": "1d", "range": "6mo", "provider": "yahoo-finance"}

    first = client.post("/api/bot/start", json=payload)
    second = client.post("/api/bot/start", json=payload)
    assert first.status_code == 200
    # A retried START for the identical selection returns the running session
    # instead of erroring or creating a duplicate worker/session.
    assert second.status_code == 200
    assert second.json()["session"]["id"] == first.json()["session"]["id"]
    assert service._next_session_number == 2

    conflicting = client.post(
        "/api/bot/start",
        json={"symbol": "AAPL", "interval": "1d", "range": "6mo", "provider": "yahoo-finance"},
    )
    assert conflicting.status_code == 409
    assert "already" in conflicting.json()["detail"]


def test_start_uses_explicit_provider_for_data_and_status(service, monkeypatch):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)

    response = client.post(
        "/api/bot/start",
        json={
            "symbol": "BTCUSD",
            "interval": "1d",
            "range": "6mo",
            "provider": "kraken",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["current_provider"] == "kraken"
    assert body["session"]["provider"] == "kraken"
    assert body["session"]["symbol"] == "BTCUSD"
    assert wait_until(lambda: service.status().session.entries == 1)
    assert holder["providers"]
    assert all(provider == "kraken" for provider in holder["providers"])


def test_start_rejects_unknown_provider_without_opening_session(service):
    response = client.post(
        "/api/bot/start",
        json={"symbol": "AAPL", "interval": "1d", "range": "6mo", "provider": "binance"},
    )

    assert response.status_code == 400
    assert "provider" in response.json()["detail"].lower()
    assert client.get("/api/bot/status").json()["status"] == "Stopped"


def test_unsupported_market_is_rejected_before_session_or_thread(service, monkeypatch):
    threads = install_noop_thread(monkeypatch)

    with pytest.raises(BotValidationError) as excinfo:
        service.start(symbol="AAPL", provider="kraken")

    detail = str(excinfo.value)
    assert "Kraken" in detail
    assert "AAPL" in detail
    assert "curated market list" in detail
    assert "BTCUSD" in detail
    assert threads == []
    assert service._worker is None
    assert service.status().session is None
    assert service.status().status == "Stopped"


def test_api_returns_actionable_detail_for_unsupported_market(service):
    response = client.post(
        "/api/bot/start",
        json={"symbol": "AAPL", "interval": "1d", "range": "6mo", "provider": "kraken"},
    )

    detail = response.json()["detail"]
    assert response.status_code == 400
    assert "Kraken" in detail
    assert "AAPL" in detail
    assert "curated market list" in detail
    assert client.get("/api/bot/status").json()["status"] == "Stopped"
    assert service._session is None
    assert service._worker is None


@pytest.mark.parametrize(
    ("symbol", "provider"),
    [
        ("R50", "deriv"),
        ("BTCUSD", "kraken"),
        ("LINKUSD", "kraken"),
        ("AAPL", "yahoo-finance"),
        ("MSFT", "yahoo-finance"),
    ],
)
def test_supported_markets_are_accepted(service, monkeypatch, symbol, provider):
    threads = install_noop_thread(monkeypatch)

    response = service.start(symbol=symbol, interval="1d", range_="6mo", provider=provider)

    assert response.current_provider == provider
    assert response.session.symbol == symbol
    assert response.session.provider == provider
    assert len(threads) == 1
    assert threads[0].started is True


def test_concurrent_start_requests_create_one_session(service, monkeypatch):
    install_market(monkeypatch)
    install_bullish(monkeypatch)
    payload = {"symbol": "AAPL", "interval": "1d", "range": "6mo", "provider": "yahoo-finance"}

    with ThreadPoolExecutor(max_workers=4) as executor:
        responses = list(executor.map(lambda _: client.post("/api/bot/start", json=payload), range(4)))

    # All concurrent identical STARTs are idempotent retries of one session.
    assert sorted(response.status_code for response in responses) == [200, 200, 200, 200]
    session_ids = {response.json()["session"]["id"] for response in responses}
    assert len(session_ids) == 1
    assert service.status().session is not None
    assert service._next_session_number == 2


def test_valid_signal_creates_explained_virtual_buy(service, monkeypatch):
    install_market(monkeypatch)
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)

    status = service.status()
    assert status.session.symbol == "AAPL"
    assert status.session.interval == "1d"
    assert status.completed_trades == []
    assert any(item.symbol == "AAPL" for item in status.account.trades)
    assert status.session.entries == 1
    entry_activity = [item for item in status.activity if item.type == "entry"]
    assert entry_activity
    assert any("45-65 range" in reason for reason in entry_activity[0].reasons)


def test_mixed_evidence_is_explained_and_withholds_agreement_confirmation(service, monkeypatch):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)
    monkeypatch.setattr(
        bot_service,
        "build_evidence_items",
        lambda analysis, interval: conflicting_evidence(),
    )

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(
        lambda: any(item.type == "analysis" for item in service.status().activity)
    )

    status = service.status()
    decision_messages = " ".join(
        item.message + " " + " ".join(item.reasons)
        for item in status.activity
        if item.type in ("analysis", "rejection")
    )
    # Mixed evidence is reported and withholds the agreement confirmation, but it
    # is no longer an automatic veto: an otherwise-qualified setup still trades.
    assert "mixed" in decision_messages.lower() or "conflicting" in decision_messages.lower()
    assert status.session.entries == 1
    assert any(trade["side"] == "buy" for trade in service.account.snapshot()["trades"])
    # One visible strategy decision per candle: no second rejection row for the
    # same evaluation.
    candle_time = status.session.last_candle_time
    decision_rows = [
        item
        for item in status.activity
        if item.candle_time == candle_time and item.type in ("analysis", "rejection")
    ]
    assert len(decision_rows) == 1


def test_duplicate_candle_cannot_create_another_order(service, monkeypatch):
    install_market(monkeypatch)
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)
    time.sleep(0.15)  # several background cycles on the same candle

    status = service.status()
    assert status.session.entries == 1
    assert sum(1 for trade in status.account.trades if trade.side == "buy") == 1
    # Repeated processing of the same candle must not create misleading
    # "duplicate rejected" rejection rows.
    duplicates = [
        item
        for item in status.activity
        if item.type == "rejection" and "already evaluated" in item.message
    ]
    assert not duplicates


def test_duplicate_candle_does_not_duplicate_activity_entries(service, monkeypatch):
    """One visible strategy decision per candle; extra polling cycles do not add
    duplicate activity entries or rejection rows."""
    install_market(monkeypatch)
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)
    time.sleep(0.25)  # many background cycles on the same completed candle

    status = service.status()
    analyzed_candles = [
        item.candle_time
        for item in status.activity
        if item.type == "analysis" and item.candle_time
    ]
    # Exactly one analysis evaluation recorded for the evaluated candle even though
    # the polling loop re-fetched the same completed candle many times.
    assert len(analyzed_candles) == len(set(analyzed_candles))
    replaced_c_node = [c for c in analyzed_candles if c == status.session.last_candle_time]
    assert len(replaced_c_node) == 1
    # No duplicate same-candle rejection rows were added by repeated attempts.
    same_candle_rejections = [
        item
        for item in status.activity
        if item.type == "rejection"
        and item.candle_time == status.session.last_candle_time
        and "already evaluated" in item.message
    ]
    assert not same_candle_rejections


def test_session_pl_includes_unrealized_mark_to_market(service, monkeypatch):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)
    entry_price = holder["frame"]["close"].iloc[-1]
    holder["frame"] = lower_close(holder["frame"], 0.005)
    def mark_to_market_refreshed() -> bool:
        current = service.status().unrealized_pnl
        return current is not None and pytest.approx(-0.5, abs=0.05) == current

    assert wait_until(mark_to_market_refreshed, timeout=1.0)

    status = service.status()
    assert status.status == "Running"
    assert pytest.approx(status.session_pnl, abs=0.05) == -0.5
    assert pytest.approx(status.unrealized_pnl, abs=0.05) == -0.5
    assert pytest.approx(status.realized_pnl, abs=0.05) == 0.0
    assert entry_price > 0


def test_status_account_uses_the_bot_evaluation_mark(service, monkeypatch):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)
    holder["frame"] = lower_close(holder["frame"], 0.005)

    def marked_loss_visible() -> bool:
        current = service.status().unrealized_pnl
        return current is not None and pytest.approx(-0.5, abs=0.05) == current

    assert wait_until(marked_loss_visible, timeout=1.0)

    status = service.status()
    position = next(item for item in status.account.positions if item.symbol == "AAPL")
    assert position.valuation_status == "bot_mark"
    assert position.current_price == pytest.approx(status.session.last_price)
    assert position.current_price_source == "live"
    assert status.account.valuation_status == "bot_mark"
    assert status.account.total_unrealized_pnl == pytest.approx(
        status.unrealized_pnl, abs=0.05
    )
    assert status.account.total_pnl == pytest.approx(
        status.account.total_realized_pnl + status.account.total_unrealized_pnl,
        abs=0.05,
    )
    # Bot status must not paint last-fill equity over the marked account that the
    # browser already fetched from /api/paper/account?mark_prices=true.
    assert status.account.total_equity == pytest.approx(status.current_equity, abs=0.05)


def test_realized_exit_is_recorded_with_explanation(service, monkeypatch):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)
    install_bearish(monkeypatch)
    holder["frame"] = next_candle(holder["frame"], 0.01)
    assert wait_until(lambda: service.status().session.exits == 1)

    status = service.status()
    assert status.session.exits == 1
    assert len(status.completed_trades) == 1
    assert status.completed_trades[0].side == "sell"
    assert status.completed_trades[0].explanation
    assert status.realized_pnl > 0
    assert status.realized_pnl == pytest.approx(1.0, abs=0.05)


def test_isolated_live_lifecycle_open_mark_exit_updates_balances(service, monkeypatch, tmp_path):
    """One complete live-bot trade on an isolated DB: entry, mark, exit, P/L.

    The real ``data/paper_trading.sqlite3`` account is read-only in this suite;
    the bot is bound to the fixture's temporary database instead.
    """
    live_db = Path(__file__).resolve().parents[1] / "data" / "paper_trading.sqlite3"
    live_before = live_db.stat().st_mtime_ns if live_db.exists() else None

    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)
    starting = service.account.snapshot()["starting_balance"]

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)
    assert (tmp_path / "bot.sqlite3").exists()

    after_entry = service.status()
    assert after_entry.open_positions
    assert after_entry.realized_pnl == pytest.approx(0.0, abs=1e-6)
    assert after_entry.unrealized_pnl == pytest.approx(0.0, abs=0.05)
    # Buying the target notional moves cash out but leaves total equity flat.
    assert after_entry.account.cash == pytest.approx(starting - 100.0, abs=2.0)
    assert after_entry.current_equity == pytest.approx(starting, abs=1.0)

    # Mark-to-market loss before any exit: unrealized only, cash unchanged.
    holder["frame"] = lower_close(holder["frame"], 0.005)

    def marked_loss_visible() -> bool:
        current = service.status().unrealized_pnl
        return current is not None and pytest.approx(-0.5, abs=0.05) == current

    assert wait_until(marked_loss_visible, timeout=1.5)
    marked = service.status()
    assert marked.session.exits == 0
    assert marked.unrealized_pnl == pytest.approx(-0.5, abs=0.05)
    assert marked.realized_pnl == pytest.approx(0.0, abs=1e-6)
    assert marked.account.total_pnl == pytest.approx(-0.5, abs=0.05)
    assert marked.current_equity == pytest.approx(starting - 0.5, abs=0.1)

    # A bearish completed candle closes the position and realizes the gain.
    install_bearish(monkeypatch)
    holder["frame"] = next_candle(holder["frame"], 0.01)
    assert wait_until(lambda: service.status().session.exits == 1)

    closed = service.status()
    assert closed.open_positions == []
    assert len(closed.completed_trades) == 1
    assert closed.completed_trades[0].side == "sell"
    # Net gain is ~+0.5%: the exit candle is 1% above the marked-down close,
    # which was 0.5% below entry.
    assert closed.realized_pnl == pytest.approx(0.5, abs=0.05)
    assert closed.unrealized_pnl == pytest.approx(0.0, abs=1e-6)
    assert closed.account.cash == pytest.approx(starting + closed.realized_pnl, abs=0.05)
    assert closed.current_equity == pytest.approx(closed.account.cash, abs=0.05)
    assert closed.account.total_pnl == pytest.approx(closed.realized_pnl, abs=0.05)

    live_after = live_db.stat().st_mtime_ns if live_db.exists() else None
    assert live_before == live_after, "the live paper database must not be touched"


def test_max_loss_stops_bot_and_closes_bot_positions(service, monkeypatch):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance", max_session_loss=1.0)
    assert wait_until(lambda: service.status().session.entries == 1)
    holder["frame"] = lower_close(holder["frame"], 0.02)
    assert wait_until(lambda: service.status().status == "Risk Limit Reached")

    status = service.status()
    assert status.session.max_session_loss == 1.0
    assert "Maximum session loss" in status.stop_reason
    assert status.open_positions == []
    assert any(item.type == "risk" for item in status.activity)
    assert status.session.exits >= 1


def test_keep_positions_policy_leaves_virtual_position_open(service, monkeypatch):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)

    service.start(
        symbol="AAPL",
        provider="yahoo-finance",
        interval="1d",
        range_="6mo",
        max_session_loss=1.0,
        stop_policy="keep_positions",
    )
    assert wait_until(lambda: service.status().session.entries == 1)
    holder["frame"] = lower_close(holder["frame"], 0.02)
    assert wait_until(lambda: service.status().status == "Risk Limit Reached")

    status = service.status()
    assert status.session.stop_policy == "keep_positions"
    assert len(status.open_positions) == 1
    assert "requires a manual restart" in status.stop_reason


def test_risk_latch_does_not_restart_without_manual_start(service, monkeypatch):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance", max_session_loss=1.0)
    assert wait_until(lambda: service.status().session.entries == 1)
    holder["frame"] = lower_close(holder["frame"], 0.02)
    assert wait_until(lambda: service.status().status == "Risk Limit Reached")

    time.sleep(0.1)
    assert service.status().status == "Risk Limit Reached"
    restarted = service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance", max_session_loss=1.0)
    assert restarted.status in ("Starting", "Running")
    assert restarted.session.id != "bot-session-1"


def test_existing_virtual_position_prevents_overlap(service, monkeypatch):
    install_market(monkeypatch)
    install_bullish(monkeypatch)
    service.account.buy("AAPL", 1.0, price=100.0)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.rejections >= 1)

    status = service.status()
    assert status.session.entries == 0
    assert len(status.open_positions) == 1
    assert "already open" in " ".join(
        item.message for item in status.activity if item.type == "rejection"
    )


def test_market_data_failure_pauses_without_trading(service, monkeypatch):
    def failing(*_args, **_kwargs):
        raise RuntimeError("provider offline")

    monkeypatch.setattr(bot_service, "get_ohlcv", failing)
    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().status == "Paused")

    status = service.status()
    assert status.session.entries == 0
    assert any(item.type == "rejection" for item in status.activity)
    assert any(item.type == "error" for item in status.activity)


def test_malformed_market_data_is_rejected():
    frame = demo_frame().copy(deep=True)
    frame.loc[frame.index[-1], "close"] = float("nan")
    with pytest.raises(BotValidationError):
        validate_market_frame(frame, "1d")


def test_backend_restart_recovers_active_session_without_duplicate_trades(tmp_path, monkeypatch):
    account = PaperTradingAccount(db_path=tmp_path / "restart.sqlite3")
    first = AutomatedPaperTradingService(account, poll_seconds=0.01)
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)
    started = first.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    session_id = started.session.id
    assert wait_until(lambda: first.status().session.entries == 1)
    buys_before = [t for t in account.snapshot()["trades"] if t["side"] == "buy"]
    assert len(buys_before) == 1

    # Simulate process teardown (not a user STOP): the thread exits but the
    # durable active state must survive for the next backend process.
    first.shutdown()
    assert first._worker is not None and not first._worker.thread.is_alive()

    second = AutomatedPaperTradingService(account, poll_seconds=0.01)
    assert wait_until(lambda: second.status().status == "Running")
    recovered = second.status()
    assert recovered.session is not None
    assert recovered.session.id == session_id
    assert recovered.session.entries == 1
    assert second._worker is not None and second._worker.thread.is_alive()
    assert any(
        item.type == "start" and "recovered after a backend restart" in item.message
        for item in recovered.activity
    )
    # The already-processed candle must not produce a duplicate buy.
    time.sleep(0.2)
    buys_after = [t for t in account.snapshot()["trades"] if t["side"] == "buy"]
    assert buys_after == buys_before
    assert len(holder["frame"]) > 0

    second.stop()
    assert second.status().status == "Stopped"


def test_stop_loss_take_profit_levels_survive_backend_restart(tmp_path, monkeypatch):
    """Persisted SL/TP levels are recovered and still close the position."""
    account = PaperTradingAccount(db_path=tmp_path / "sltp-restart.sqlite3")
    first = AutomatedPaperTradingService(account, poll_seconds=0.01)
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)
    started = first.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    session_id = started.session.id
    assert wait_until(lambda: first.status().session.entries == 1)
    entry_price = float(holder["frame"]["close"].iloc[-1])
    opened = first.status()
    assert opened.session.stop_loss_price == pytest.approx(entry_price * 0.99)
    assert opened.session.take_profit_price == pytest.approx(entry_price * 1.02)

    # Process teardown (not a user STOP) must not lose the open position's
    # automatic price exits.
    first.shutdown()

    second = AutomatedPaperTradingService(account, poll_seconds=0.01)
    try:
        assert wait_until(lambda: second.status().status == "Running")
        recovered = second.status()
        assert recovered.session is not None
        assert recovered.session.id == session_id
        assert recovered.session.entries == 1
        assert recovered.session.exits == 0
        assert recovered.open_positions
        assert recovered.session.stop_loss_price == pytest.approx(entry_price * 0.99)
        assert recovered.session.take_profit_price == pytest.approx(entry_price * 1.02)
        buys = [t for t in account.snapshot()["trades"] if t["side"] == "buy"]
        assert len(buys) == 1  # recovery did not duplicate the entry

        # The recovered stop-loss (not merely the displayed value) closes the
        # position on the next completed candle through the level.
        holder["frame"] = next_candle(holder["frame"], -0.012)
        assert wait_until(lambda: second.status().session.exits == 1)
        closed = second.status()
        assert len(closed.completed_trades) == 1
        assert "Stop-loss" in closed.completed_trades[0].explanation
        assert closed.open_positions == []
        assert closed.session.stop_loss_price is None
        assert closed.session.take_profit_price is None
    finally:
        if second._status in ACTIVE_STATUSES or second._status == "Risk Limit Reached":
            second.stop()


def test_backend_restart_preserves_stopped_session(tmp_path, monkeypatch):
    account = PaperTradingAccount(db_path=tmp_path / "restart-stopped.sqlite3")
    first = AutomatedPaperTradingService(account, poll_seconds=0.01)
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)
    started = first.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: first.status().session.entries == 1)
    stopped = first.stop()
    assert stopped.status == "Stopped"
    assert stopped.session.stop_reason == "Manual stop"
    trades_before = account.snapshot()["trades"]

    # No new simulated trades after STOP, even on a fresh bullish candle.
    holder["frame"] = next_candle(holder["frame"], 0.01)
    time.sleep(0.2)
    assert account.snapshot()["trades"] == trades_before

    second = AutomatedPaperTradingService(account, poll_seconds=0.01)
    status = second.status()
    assert status.status == "Stopped"
    assert status.session is not None
    assert status.session.id == started.session.id
    assert status.session.stop_reason == "Manual stop"
    assert second._worker is None
    assert second.history().count == 1
    assert account.snapshot()["trades"] == trades_before
    time.sleep(0.15)
    assert account.snapshot()["trades"] == trades_before


def test_browser_disconnect_does_not_stop_backend_worker(service, monkeypatch):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)
    started = client.post(
        "/api/bot/start",
        json={"symbol": "AAPL", "interval": "1d", "range": "6mo", "provider": "yahoo-finance"},
    )
    assert started.status_code == 200
    session_id = started.json()["session"]["id"]
    assert wait_until(lambda: service.status().session.entries == 1)

    # "Browser closed": no bot API/status requests at all from here. Drive the
    # next candle purely through the market holder and watch the paper ledger.
    install_bearish(monkeypatch)
    holder["frame"] = next_candle(holder["frame"], 0.01)
    assert wait_until(
        lambda: any(t["side"] == "sell" for t in service.account.snapshot()["trades"])
    )
    assert service._worker is not None and service._worker.thread.is_alive()

    # "Browser reopened / signed in again": status reflects the backend worker.
    reopened = client.get("/api/bot/status").json()
    assert reopened["status"] == "Running"
    assert reopened["session"]["id"] == session_id
    assert reopened["session"]["exits"] == 1


def test_self_correction_tightens_pauses_then_auto_resumes(service, monkeypatch, clock):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)

    def candle_iso() -> str:
        return str(pd.Timestamp(holder["frame"].index[-1]).isoformat())

    def wait_for_candle() -> None:
        expected = candle_iso()
        assert wait_until(lambda: service.status().session.last_candle_time == expected)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)

    # First losing bot exit: streak grows, no correction yet.
    install_bearish(monkeypatch)
    holder["frame"] = next_candle(holder["frame"], -0.005)
    assert wait_until(lambda: service.status().session.exits == 1)
    after_first = service.status().session
    assert after_first.consecutive_losing_exits == 1
    assert after_first.correction_level == 0

    # Re-enter, then a second consecutive losing exit triggers correction.
    clock["value"] += 61
    install_bullish(monkeypatch)
    holder["frame"] = next_candle(holder["frame"], 0.0)
    assert wait_until(lambda: service.status().session.entries == 2)
    install_bearish(monkeypatch)
    holder["frame"] = next_candle(holder["frame"], -0.005)
    assert wait_until(lambda: service.status().session.exits == 2)

    corrected = service.status()
    assert corrected.session.correction_level == 1
    assert corrected.session.correction_pause_candles_remaining == 2
    assert "consecutive losing" in (corrected.session.last_correction_reason or "")
    assert any(item.type == "correction" for item in corrected.activity)
    assert corrected.session.max_session_loss == 1.5  # loss limit never loosened/tightened away

    # Two bullish candles are reassessed but withheld by the correction pause.
    clock["value"] += 61
    install_bullish(monkeypatch)
    for _ in range(2):
        holder["frame"] = next_candle(holder["frame"], 0.0)
        wait_for_candle()
    paused = service.status().session
    assert paused.entries == 2
    assert paused.correction_pause_candles_remaining == 0
    assert any(
        item.type == "correction" and "pause complete" in item.message
        for item in service.status().activity
    )

    # Automatic resumption at the tightened threshold (8 of 9 at level 1).
    holder["frame"] = next_candle(holder["frame"], 0.0)
    assert wait_until(lambda: service.status().session.entries == 3)
    resumed = service.status()
    assert resumed.session.last_signal.required_score == 8
    assert resumed.session.correction_level == 1

    # A profitable exit relaxes the correction by one level (recovery recorded).
    install_bearish(monkeypatch)
    holder["frame"] = next_candle(holder["frame"], 0.02)
    assert wait_until(lambda: service.status().session.exits == 3)
    recovered = service.status().session
    assert recovered.correction_level == 0
    assert "Recovery" in (recovered.last_correction_reason or "")


def test_history_records_completed_sessions(service, monkeypatch):
    install_market(monkeypatch)
    install_bullish(monkeypatch)
    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)
    service.stop()

    response = client.get("/api/bot/history")
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert body["sessions"][0]["status"] == "Stopped"
    assert any(item["type"] == "start" for item in body["activity"])


@pytest.mark.parametrize("payload", [
    {"max_session_loss": 0.99, "stop_policy": "close_positions"},
    {"max_session_loss": 1.51, "stop_policy": "close_positions"},
    {"max_session_loss": 1.25, "stop_policy": "close_everything"},
])
def test_invalid_settings_are_rejected(service, payload):
    response = client.post("/api/bot/settings", json=payload)
    assert response.status_code == 422


def test_valid_settings_and_active_settings_change(service):
    response = client.post(
        "/api/bot/settings",
        json={"max_session_loss": 1.0, "stop_policy": "keep_positions"},
    )
    assert response.status_code == 200
    assert response.json()["settings"] == {
        "max_session_loss": 1.0,
        "stop_policy": "keep_positions",
    }

    service.status()
    service._status = "Running"
    try:
        blocked = client.post(
            "/api/bot/settings",
            json={"max_session_loss": 1.5, "stop_policy": "close_positions"},
        )
        assert blocked.status_code == 409
    finally:
        service._status = "Stopped"


def test_signal_evaluator_is_deterministic_and_conflict_is_a_score_deduction():
    frame = demo_frame()
    close = float(frame["close"].iloc[-1])
    decision_a = evaluate_signal(bullish_analysis(frame), bullish_evidence(), close)
    decision_b = evaluate_signal(bullish_analysis(frame), bullish_evidence(), close)
    assert decision_a.action == "buy"
    assert decision_a.score == decision_b.score
    assert decision_a.reasons == decision_b.reasons

    conflicting = evaluate_signal(
        bullish_analysis(frame), conflicting_evidence(), close
    )
    # Conflict no longer vetoes the trade; it withholds the agreement
    # confirmation, so it is reported as a deduction rather than a hard stop.
    assert not any(
        "conflicting" in reason.lower() or "mixed" in reason.lower()
        for reason in conflicting.hard_blockers
    )
    assert any("mixed" in reason.lower() for reason in conflicting.informational_signals)
    # With one fewer confirmation the score is exactly one lower than a clean
    # two-bullish-evidence sample.
    clean = evaluate_signal(bullish_analysis(frame), bullish_evidence(), close)
    assert clean.score == conflicting.score + 1


# ---------------------------------------------------------------------------
# Phase 5.2 regressions
# ---------------------------------------------------------------------------


def test_status_after_account_reset(service, monkeypatch):
    start_and_trade(service, monkeypatch)
    service.account.reset()

    response = client.get("/api/bot/status")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] in ("Paused", "Stopped")
    assert "reset or replaced" in (body["stop_reason"] or "")
    assert "current_equity" in body and "session_pnl" in body


def test_session_response_after_account_reset(service, monkeypatch):
    start_and_trade(service, monkeypatch)
    service.account.reset()

    response = client.get("/api/bot/session")
    assert response.status_code == 200
    body = response.json()
    assert body["session"] is not None
    assert body["current_equity"] == pytest.approx(
        body["account"]["starting_balance"], abs=0.01
    )
    assert body["account"]["positions"] == []


def test_stop_after_account_reset(service, monkeypatch):
    start_and_trade(service, monkeypatch)
    service.account.reset()

    response = client.post("/api/bot/stop")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "Stopped"
    assert body["session"]["stop_reason"] == "Manual stop"


def test_stop_then_immediate_start_while_market_data_is_blocked(service, monkeypatch):
    _, entered, release = install_blocking_market(monkeypatch)
    install_bullish(monkeypatch)
    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert entered.wait(1.0)
    try:
        stopped = service.stop()
        # A blocked worker cannot be joined immediately; the honest state is
        # Stopping until the loop exits, never a silent return to Running.
        assert stopped.status == "Stopping"
        assert stopped.error and "still stopping" in stopped.error
        session_number = service._next_session_number

        with pytest.raises(BotStateError, match="previous worker"):
            service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
        assert service._next_session_number == session_number
        assert service._worker is not None and service._worker.thread is not None
        assert service._worker.thread.is_alive()
    finally:
        release.set()
    assert wait_until(lambda: not service._worker.thread.is_alive())
    assert wait_until(lambda: service.status().status == "Stopped")


def test_old_worker_cannot_operate_on_new_session(service, monkeypatch):
    _, entered, release = install_blocking_market(monkeypatch)
    install_bullish(monkeypatch)
    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert entered.wait(1.0)
    service.stop()
    trades_before = service.account.snapshot()["trades"]

    # Simulate the race window by exposing a different session to the old worker.
    service._session = bot_service._Session(
        id="bot-session-race",
        symbol="MSFT",
        interval="1d",
        range="6mo",
        started_at=service._utc_now(),
        starting_equity=1000.0,
        starting_cash=1000.0,
        starting_realized=0.0,
        max_session_loss=1.0,
        stop_policy="close_positions",
        status="Starting",
    )
    release.set()
    assert wait_until(lambda: not service._worker.thread.is_alive())

    assert service._session.entries == []
    assert service._session.last_candle_time is None
    assert service.account.snapshot()["trades"] == trades_before


def test_manual_winning_pnl_cannot_mask_bot_losses(service, monkeypatch):
    holder = start_and_trade(service, monkeypatch)
    service.account.buy("MSFT", 8.0, price=100.0)
    service.account.sell("MSFT", 8.0, price=200.0)

    holder["frame"] = lower_close(holder["frame"], 0.02)
    assert wait_until(lambda: service.status().status == "Risk Limit Reached")

    status = service.status()
    assert status.account_realized_pnl >= 790.0 - 20.0
    assert status.session_pnl <= -1.0
    assert status.status == "Risk Limit Reached"


def test_manual_losing_pnl_cannot_trigger_bot_risk_stop(service, monkeypatch):
    start_and_trade(service, monkeypatch)
    service.account.buy("MSFT", 8.0, price=100.0)
    service.account.sell("MSFT", 8.0, price=10.0)
    time.sleep(0.08)

    status = service.status()
    assert status.account_realized_pnl <= -700.0 + 20.0
    assert status.session_pnl > -0.5
    assert status.status == "Running"


@pytest.mark.parametrize(
    "limit,loss_fraction,should_stop",
    [
        (1.0, 0.008, False),
        (1.0, 0.012, True),
        (1.25, 0.010, False),
        (1.25, 0.015, True),
        (1.5, 0.012, False),
        (1.5, 0.018, True),
    ],
)
def test_risk_threshold_boundary_conditions(
    service, monkeypatch, limit, loss_fraction, should_stop
):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)
    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance", max_session_loss=limit)
    assert wait_until(lambda: service.status().session.entries == 1)

    holder["frame"] = lower_close(holder["frame"], loss_fraction)
    if should_stop:
        assert wait_until(lambda: service.status().status == "Risk Limit Reached")
    else:
        time.sleep(0.08)
    status = service.status()
    assert (status.status == "Risk Limit Reached") is should_stop


def test_risk_closure_affects_only_bot_owned_quantity(service, monkeypatch):
    holder = start_and_trade(service, monkeypatch)
    entry_price = float(holder["frame"]["close"].iloc[-1])
    service.account.buy("AAPL", 1.0, price=entry_price)

    holder["frame"] = lower_close(holder["frame"], 0.02)
    assert wait_until(lambda: service.status().status == "Risk Limit Reached")

    positions = service.account.snapshot()["positions"]
    remaining = next((item for item in positions if item["symbol"] == "AAPL"), None)
    assert remaining is not None
    assert float(remaining["quantity"]) == pytest.approx(1.0, abs=1e-6)
    assert service.status().session.exits >= 1


def test_risk_stop_reports_bot_validation_error_during_closure(service, monkeypatch):
    holder = start_and_trade(service, monkeypatch)

    def reject_sell(*_args, **_kwargs):
        raise bot_service.BotValidationError("simulated closure validation failure")

    monkeypatch.setattr(service.account, "sell", reject_sell)
    holder["frame"] = lower_close(holder["frame"], 0.02)
    assert wait_until(lambda: service.status().status == "Risk Limit Reached")

    status = service.status()
    assert any(
        "Could not close bot-managed AAPL" in item.message
        and "simulated closure validation failure" in item.message
        for item in status.activity
        if item.type == "rejection"
    )
    assert status.status == "Risk Limit Reached"


def test_archived_risk_stop_sessions_remain_unchanged(service, monkeypatch):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)
    service.start(
        symbol="AAPL",
        provider="yahoo-finance",
        interval="1d",
        range_="6mo",
        max_session_loss=1.0,
        stop_policy="keep_positions",
    )
    assert wait_until(lambda: service.status().session.entries == 1)
    holder["frame"] = lower_close(holder["frame"], 0.02)
    assert wait_until(lambda: service.status().status == "Risk Limit Reached")

    before = client.get("/api/bot/history").json()["sessions"][0]
    service.stop()
    after = client.get("/api/bot/history").json()["sessions"][0]
    assert after == before
    assert after["status"] == "Risk Limit Reached"


def test_reset_detection_without_trade_ids(service, monkeypatch):
    install_market(monkeypatch)
    install_bullish(monkeypatch)
    # Keep the bot Running without opening a position so the account can be
    # reset mid-session and the reset detection exercised.
    install_bearish(monkeypatch)
    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().status == "Running")
    assert service.account.snapshot()["trades"] == []

    service.account.reset()
    response = client.get("/api/bot/status")
    assert response.status_code == 200
    assert "reset or replaced" in (response.json()["stop_reason"] or "")


@pytest.mark.parametrize("bad_field", ["high", "low"])
def test_malformed_ohlc_candle_envelopes_are_rejected(bad_field):
    frame = demo_frame().copy(deep=True)
    last = frame.iloc[-1].copy()
    if bad_field == "high":
        last["high"] = float(last["close"]) - 1.0
        last["low"] = min(float(last["low"]), float(last["high"]) - 0.01)
    else:
        last["low"] = max(float(last["open"]), float(last["close"])) + 1.0
        last["high"] = float(last["low"]) + 0.01
    frame.iloc[-1] = last
    with pytest.raises(BotValidationError):
        validate_market_frame(frame, "1d")


@pytest.mark.parametrize(
    "payload",
    [
        {"max_session_loss": 1.37, "stop_policy": "close_positions"},
        {"max_session_loss": 1.10, "stop_policy": "close_positions"},
    ],
)
def test_non_documented_loss_limits_are_rejected(service, payload):
    response = client.post("/api/bot/settings", json=payload)
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Phase 5.4 regressions
# ---------------------------------------------------------------------------


def frame_ending_at(frame, timestamp):
    shifted = frame.copy(deep=True)
    shifted.index = shifted.index - pd.Timestamp(shifted.index[-1]) + pd.Timestamp(timestamp)
    return shifted


def test_duplicate_timestamps_are_rejected():
    frame = demo_frame().copy(deep=True)
    index = list(frame.index)
    index[-1] = index[-2]
    frame.index = index

    with pytest.raises(BotValidationError, match="Duplicate candle timestamps"):
        validate_market_frame(frame, "1d", now=datetime.now(timezone.utc))


def test_future_dated_candles_beyond_skew_are_rejected():
    now = datetime.now(timezone.utc)
    frame = frame_ending_at(demo_frame(), now.replace(tzinfo=None) + timedelta(minutes=10))

    with pytest.raises(BotValidationError, match="future-dated"):
        validate_market_frame(frame, "1d", now=now)


def test_small_clock_skew_is_permitted():
    now = datetime.now(timezone.utc)
    frame = frame_ending_at(demo_frame(), now.replace(tzinfo=None) + timedelta(seconds=30))

    validate_market_frame(frame, "1d", now=now)


def test_invalid_and_out_of_order_timestamps_are_rejected():
    now = datetime.now(timezone.utc)
    invalid = demo_frame().copy(deep=True)
    index = list(invalid.index)
    index[-1] = "not-a-timestamp"
    invalid.index = index
    with pytest.raises(BotValidationError, match="timestamp is invalid"):
        validate_market_frame(invalid, "1d", now=now)

    out_of_order = demo_frame().copy(deep=True)
    index = list(out_of_order.index)
    index[-1], index[-2] = index[-2], index[-1]
    out_of_order.index = index
    with pytest.raises(BotValidationError, match="chronological order"):
        validate_market_frame(out_of_order, "1d", now=now)


def test_bot_skips_in_progress_candle_and_uses_completed_candle(service, monkeypatch):
    completed = demo_frame()
    # The newest bar starts two minutes before "now", so it is still in progress;
    # the preceding bar is conservatively complete.
    in_progress = completed.copy(deep=True)
    in_progress.index = in_progress.index + pd.Timedelta(days=2, seconds=-120)
    install_market(monkeypatch, in_progress)
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)

    status = service.status()
    newest = str(pd.Timestamp(in_progress.index[-1]).isoformat())
    previous = str(pd.Timestamp(in_progress.index[-2]).isoformat())
    assert status.session.last_candle_time == previous
    assert status.session.last_candle_time != newest
    assert status.latest_candle_complete is True


def test_bot_accepts_a_completed_newest_candle(service, monkeypatch):
    frame = demo_frame()
    holder = install_market(monkeypatch, frame)
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)

    status = service.status()
    assert status.session.last_candle_time == str(pd.Timestamp(frame.index[-1]).isoformat())
    assert status.latest_candle_complete is True
    assert holder["source"] == "live"


def test_bot_accepts_locally_completed_four_hour_data(service, monkeypatch):
    frame = generate_demo_data("AAPL", "4h", "6mo", count=60)
    frame.index = frame.index - pd.Timedelta(hours=5)
    install_market(monkeypatch, frame, completeness_known=False)
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="4h", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)

    status = service.status()
    assert status.session.last_candle_time == str(pd.Timestamp(frame.index[-1]).isoformat())
    assert status.latest_candle_complete is True


def test_bot_waits_for_unconfirmed_nonaggregated_data(service, monkeypatch):
    frame = generate_demo_data("AAPL", "1h", "6mo", count=60)
    frame.index = frame.index - pd.Timedelta(hours=2)
    install_market(
        monkeypatch,
        frame,
        source="live",
        provider_status="ok",
        completeness_known=False,
    )
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="1h", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().status == "Paused")

    status = service.status()
    assert status.session.entries == 0
    assert any("completeness" in " ".join(item.reasons) for item in status.activity)


def test_validate_market_frame_uses_hour_scale_age_limit_for_four_hours():
    now = datetime.now(timezone.utc)
    frame = generate_demo_data("AAPL", "4h", "6mo", count=60)
    frame.index = pd.date_range(
        end=now.replace(tzinfo=None) - pd.Timedelta(hours=15), periods=60, freq="4h"
    )

    validate_market_frame(frame, "4h", now=now)

    stale = frame.copy(deep=True)
    stale.index = stale.index - pd.Timedelta(hours=2)
    with pytest.raises(BotValidationError, match="stale"):
        validate_market_frame(stale, "4h", now=now)


def test_bot_waits_when_completeness_is_unknown(service, monkeypatch):
    install_market(monkeypatch, completeness_known=False)
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().status == "Paused")

    status = service.status()
    assert status.session.entries == 0
    assert any("completeness" in " ".join(item.reasons) for item in status.activity)


def test_initial_demo_fallback_pauses_without_entering(service, monkeypatch):
    holder = install_market(
        monkeypatch,
        source="demo",
        provider_status="fallback",
        provider_error="Provider rate limit (HTTP 429).",
    )
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().status == "Paused")

    status = service.status()
    assert status.session.entries == 0
    assert status.data_source == "demo"
    assert status.provider_status == "fallback"
    assert "HTTP 429" in (status.provider_error or "")
    assert any(item.type == "source" for item in status.activity)
    assert status.session.entries == 0

    holder.update(source="live", provider_status="ok", provider_error=None)
    assert wait_until(lambda: service.status().status == "Running")
    assert service.status().data_source == "live"
    assert service.status().provider_status == "ok"


def test_live_to_demo_transition_pauses_and_recovers_without_trading_demo(service, monkeypatch):
    holder = install_market(monkeypatch, source="live")
    install_bullish(monkeypatch)
    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance", max_session_loss=1.0)
    assert wait_until(lambda: service.status().session.entries == 1)
    entries_before = service.status().session.entries
    positions_before = service.account.snapshot()["positions"]

    holder.update(
        source="demo",
        provider_status="fallback",
        provider_error="Provider rate limit (HTTP 429).",
    )
    assert wait_until(lambda: service.status().status == "Paused")

    body = client.get("/api/bot/status").json()
    assert body["status"] == "Paused"
    assert body["data_source"] == "demo"
    assert body["provider_status"] == "fallback"
    assert "HTTP 429" in (body["provider_error"] or "")
    assert body["session"]["provider_status"] == "fallback"
    assert body["session"]["max_session_loss"] == 1.0
    transition_events = [
        item for item in body["activity"] if item["type"] == "source" and "live -> demo" in item["message"]
    ]
    assert transition_events
    assert "HTTP 429" in transition_events[-1]["message"]

    status = service.status()
    assert status.session.entries == entries_before
    assert [item.symbol for item in status.open_positions] == [
        item["symbol"] for item in positions_before
    ]

    entries_before = status.session.entries
    holder.update(source="live", provider_status="ok", provider_error=None)
    assert wait_until(lambda: service.status().status == "Running")
    assert service.status().status == "Running"
    assert service.status().session.entries == entries_before
    assert service.status().data_source == "live"
    assert service.status().provider_status == "ok"


def test_newest_first_pattern_list_blocks_on_recent_bearish_candle():
    frame = demo_frame()
    analysis = bullish_analysis(frame)
    bullish = analysis["patterns"]["patterns"][0]
    bearish = {
        "name": "Bearish engulfing",
        "time": "newest",
        "direction": "bearish",
        "explanation": "Past candle shape only.",
        "strength": "moderate",
        "rule": "test rule",
    }
    analysis["patterns"]["patterns"] = [bearish, bullish, bullish, bullish, bullish]

    decision = evaluate_signal(
        analysis, bullish_evidence(), float(frame["close"].iloc[-1])
    )
    assert decision.action == "hold"
    assert any("Bearish engulfing" in reason for reason in decision.blockers)


def test_partial_settings_update_preserves_omitted_value(service):
    first = client.post(
        "/api/bot/settings",
        json={"max_session_loss": 1.0, "stop_policy": "keep_positions"},
    )
    assert first.status_code == 200

    second = client.post("/api/bot/settings", json={"max_session_loss": 1.25})
    assert second.status_code == 200
    assert second.json()["settings"] == {
        "max_session_loss": 1.25,
        "stop_policy": "keep_positions",
    }

    third = client.post("/api/bot/settings", json={"stop_policy": "close_positions"})
    assert third.status_code == 200
    assert third.json()["settings"] == {
        "max_session_loss": 1.25,
        "stop_policy": "close_positions",
    }


def test_buy_validation_failure_is_logged_without_pausing(service, monkeypatch):
    install_market(monkeypatch)
    install_bullish(monkeypatch)

    def reject_buy(*_args, **_kwargs):
        raise bot_service.PaperTradingError("virtual buy validation failed")

    monkeypatch.setattr(service.account, "buy", reject_buy)
    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")

    assert wait_until(
        lambda: any(
            "simulated buy was rejected" in item.message.lower()
            for item in service.status().activity
        )
    )
    status = service.status()
    assert status.status in ("Starting", "Running")
    assert status.session.entries == 0
    assert service.account.snapshot()["positions"] == []


def test_failed_entry_bookkeeping_reconciles_and_keeps_ownership(service, monkeypatch):
    install_market(monkeypatch)
    install_bullish(monkeypatch)

    def broken_capture(*_args, **_kwargs):
        raise sqlite3.OperationalError("trade capture unavailable")

    monkeypatch.setattr(service, "_capture_new_trades_locked", broken_capture)
    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")

    assert wait_until(lambda: service.status().session.entries == 1)
    status = service.status()
    assert status.status in ("Starting", "Running")
    assert any(
        "verified from the persisted account" in item.message.lower()
        for item in status.activity
    )
    assert service._session is not None
    assert service._session.owned.get("AAPL", 0) > 0
    assert any(
        item["symbol"] == "AAPL" and item["side"] == "buy"
        for item in service.account.snapshot()["trades"]
    )


def test_reset_detection_uses_account_epoch_even_with_live_source(service, monkeypatch):
    start_and_trade(service, monkeypatch)
    service.stop()  # Remove worker races; this test inspects fingerprint state directly.
    epoch_before = service.account.snapshot()["account_epoch"]
    service.account.reset()
    assert service.account.snapshot()["account_epoch"] > epoch_before
    with sqlite3.connect(service.account.db_path) as connection:
        connection.execute(
            "UPDATE account_state SET last_price_source = 'live' WHERE id = 1"
        )
        connection.commit()

    with service._lock:
        info = service._sync_metrics_locked()
    assert info is not None
    assert info["reset_detected"] is True


def test_archived_risk_stop_has_final_marked_metrics(service, monkeypatch):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)
    service.start(
        symbol="AAPL",
        provider="yahoo-finance",
        interval="1d",
        range_="6mo",
        max_session_loss=1.0,
    )
    assert wait_until(lambda: service.status().session.entries == 1)
    holder["frame"] = lower_close(holder["frame"], 0.02)
    assert wait_until(lambda: service.status().status == "Risk Limit Reached")

    archived = client.get("/api/bot/history").json()["sessions"][0]
    assert archived["status"] == "Risk Limit Reached"
    assert abs(archived["unrealized_pnl"] or 0.0) < 1e-6
    assert (archived["realized_pnl"] or 0.0) < 0
    assert abs((archived["session_pnl"] or 0.0) - archived["realized_pnl"]) < 1e-6

# ---------------------------------------------------------------------------
# Live-bot diagnostics and unavailable-volume scoring regressions
# ---------------------------------------------------------------------------


def test_unavailable_volume_is_excluded_from_score_denominator():
    frame = demo_frame()
    analysis = bullish_analysis(frame)
    analysis["rsi"] = [{"time": "now", "value": 70.0}]
    analysis["macd"]["histogram"] = [{"time": "now", "value": -0.5}]
    analysis["volume"] = {
        "observation": "below_average",
        "relative_volume": 0.5,
        "price_relation": "Price rose on below-average volume.",
    }
    with_volume = evaluate_signal(analysis, bullish_evidence(), float(frame["close"].iloc[-1]))
    assert with_volume.available_checks == 9
    assert with_volume.required_score == 7
    assert with_volume.action == "hold"
    assert with_volume.score == 6

    analysis["volume"] = {
        "observation": "unavailable",
        "relative_volume": None,
        "volume_ma": None,
        "price_relation": "Volume is unavailable from this provider.",
    }
    without_volume = evaluate_signal(analysis, bullish_evidence(), float(frame["close"].iloc[-1]))
    assert without_volume.available_checks == 8
    assert without_volume.required_score == 6
    assert without_volume.score == 6
    assert without_volume.action == "buy"
    assert any("excluded" in note.lower() for note in without_volume.notes)


def test_bot_records_hold_diagnostics_and_analysis_activity(service, monkeypatch):
    install_market(monkeypatch)
    install_bearish(monkeypatch)
    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.last_signal is not None)

    status = service.status()
    signal = status.session.last_signal
    assert signal.action == "hold"
    assert signal.available_checks == 9
    assert signal.required_score == 7
    assert signal.checks
    assert signal.blockers
    assert signal.order_result and "No order" in signal.order_result
    assert signal.provider == "yahoo-finance"
    assert signal.candle_complete is True
    assert status.session.recent_signals
    assert status.recent_signals
    assert signal.hard_blockers
    assert signal.decision_reason.startswith("HOLD:")
    # One visible strategy decision per candle for a HOLD: a single analysis row
    # and no duplicate rejection row for the same candle.
    decision_rows = [
        item
        for item in status.activity
        if item.candle_time == signal.candle_time
        and item.type in ("analysis", "rejection")
    ]
    assert len(decision_rows) == 1
    assert decision_rows[0].type == "analysis"
    assert "HOLD" in decision_rows[0].message
    assert "No simulated entry" in decision_rows[0].message


def test_live_mark_updates_unrealized_pnl_without_new_candle(service, monkeypatch):
    frame = demo_frame()
    base_price = float(frame["close"].iloc[-1])
    holder = {"mark_price": base_price}

    def fake_get_ohlcv(symbol, interval, range_, *, allow_demo=True, provider="deriv"):
        changed = frame.copy(deep=True)
        if interval == "1m":
            last = changed.iloc[-1].copy()
            last["close"] = holder["mark_price"]
            last["high"] = max(float(last["high"]), holder["mark_price"])
            last["low"] = min(float(last["low"]), holder["mark_price"])
            changed.iloc[-1] = last
        return MarketData(
            frame=changed,
            source="live",
            symbol=symbol,
            provider_symbol=symbol,
            provider_status="ok",
            completeness_known=True,
        )

    monkeypatch.setattr(bot_service, "get_ohlcv", fake_get_ohlcv)
    install_bullish(monkeypatch)
    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)
    before = service.status()
    candle_time = before.session.last_candle_time

    holder["mark_price"] = base_price * 1.02
    assert wait_until(
        lambda: service.status().session.last_mark_price is not None
        and abs(service.status().session.last_mark_price - holder["mark_price"]) < 1e-6
    )
    after = service.status()
    assert after.session.last_mark_source == "live"
    assert after.session.last_mark_at
    assert after.session.last_mark_error is None
    assert after.session.last_candle_time == candle_time
    assert after.session.entries == 1
    assert after.account.total_unrealized_pnl > 0
    position = after.account.positions[0]
    expected = (holder["mark_price"] - position.average_entry_price) * position.quantity
    assert abs(position.unrealized_pnl - expected) < 1e-4

# ---------------------------------------------------------------------------
# Hard-blocker vs informational-signal reporting regressions
# ---------------------------------------------------------------------------


def test_informational_deductions_do_not_pretend_to_be_hard_blockers():
    frame = demo_frame()
    analysis = bullish_analysis(frame)
    analysis["rsi"] = [{"time": "now", "value": 72.0}]
    analysis["macd"]["histogram"] = [{"time": "now", "value": -0.5}]
    analysis["volume"] = {
        "observation": "below_average",
        "relative_volume": 0.5,
        "price_relation": "Price rose on below-average volume.",
    }
    evidence = [
        EvidenceItem(
            category="bullish",
            label="Trend",
            detail="Up.",
            source_field="trend",
        )
    ]

    decision = evaluate_signal(analysis, evidence, float(frame["close"].iloc[-1]))

    assert decision.action == "hold"
    assert decision.score < decision.required_score
    assert decision.hard_blockers == []
    joined = " ".join(decision.informational_signals).lower()
    assert "rsi" in joined
    assert "macd" in joined
    assert "volume" in joined
    assert "evidence" in joined
    assert decision.volume_status == "not_confirmed"
    assert "below the required" in decision.decision_reason.lower()
    assert "no hard safety blocker" in decision.decision_reason.lower()


def test_high_volatility_is_a_hard_blocker_even_with_a_high_score():
    frame = demo_frame()
    analysis = bullish_analysis(frame)
    analysis["volatility"] = {"classification": "high"}

    decision = evaluate_signal(analysis, bullish_evidence(), float(frame["close"].iloc[-1]))

    assert decision.score >= decision.required_score
    assert decision.action == "hold"
    assert any("volatility" in reason.lower() for reason in decision.hard_blockers)
    assert not any("volatility" in reason.lower() for reason in decision.informational_signals)
    assert "hard safety blocker" in decision.decision_reason.lower()


def test_missing_indicator_values_are_hard_blockers():
    frame = demo_frame()
    analysis = bullish_analysis(frame)
    analysis["moving_averages"] = {}
    analysis["rsi"] = []
    analysis["macd"]["histogram"] = []

    decision = evaluate_signal(analysis, bullish_evidence(), float(frame["close"].iloc[-1]))

    assert decision.action == "hold"
    joined = " ".join(decision.hard_blockers).lower()
    assert "moving-average" in joined
    assert "rsi" in joined
    assert "macd" in joined


def test_conflicting_evidence_is_a_score_deduction_not_a_hard_blocker():
    frame = demo_frame()

    decision = evaluate_signal(
        bullish_analysis(frame), conflicting_evidence(), float(frame["close"].iloc[-1])
    )

    assert decision.hard_blockers == []
    assert any("mixed" in reason.lower() for reason in decision.informational_signals)
    assert not any(
        "conflicting" in reason.lower() for reason in decision.hard_blockers
    )
    # All other checks still agree, so the trade is allowed with a caution.
    assert decision.action == "buy"
    assert decision.decision_reason.startswith("BUY:")


def test_valid_entry_reports_buy_reason_and_confirmed_volume():
    frame = demo_frame()

    decision = evaluate_signal(
        bullish_analysis(frame), bullish_evidence(), float(frame["close"].iloc[-1])
    )

    assert decision.action == "buy"
    assert decision.hard_blockers == []
    assert decision.volume_status == "confirmed"
    assert decision.decision_reason.startswith("BUY:")
    assert "no hard safety blocker" in decision.decision_reason.lower()


def test_unavailable_volume_is_labelled_unavailable_not_confirmed():
    frame = demo_frame()
    analysis = bullish_analysis(frame)
    analysis["volume"] = {
        "observation": "unavailable",
        "relative_volume": None,
        "volume_ma": None,
        "price_relation": "Volume is unavailable from this provider.",
    }

    decision = evaluate_signal(analysis, bullish_evidence(), float(frame["close"].iloc[-1]))

    assert decision.volume_status == "unavailable"
    assert decision.available_checks == 8
    assert decision.required_score == 6
    assert any("unavailable" in note.lower() for note in decision.notes)
    assert any("not treated as confirmed" in note.lower() for note in decision.notes)
    assert "not treated as confirmed" in decision.decision_reason.lower()


# ---------------------------------------------------------------------------
# Automatic stop-loss / take-profit and end-to-end reconciliation
# ---------------------------------------------------------------------------


def test_price_exit_evaluator_levels_and_gaps():
    stop = stop_loss_level(100.0)
    target = take_profit_level(100.0)
    assert stop == pytest.approx(99.0)
    assert target == pytest.approx(102.0)

    assert "Stop-loss" in evaluate_price_exit(99.0, stop, target)
    # A gap far through the level still reports the stop-loss exit.
    assert "Stop-loss" in evaluate_price_exit(90.0, stop, target)
    assert "Take-profit" in evaluate_price_exit(102.0, stop, target)
    assert "Take-profit" in evaluate_price_exit(110.0, stop, target)
    assert evaluate_price_exit(100.0, stop, target) is None
    assert evaluate_price_exit(100.0, None, None) is None
    assert evaluate_price_exit(float("nan"), stop, target) is None


def test_stop_loss_closes_position_at_completed_close(service, monkeypatch):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)
    entry_price = float(holder["frame"]["close"].iloc[-1])

    opened = service.status()
    assert opened.session.stop_loss_price == pytest.approx(entry_price * 0.99)
    assert opened.session.take_profit_price == pytest.approx(entry_price * 1.02)
    # The entry candle itself can never exit the trade it created.
    assert opened.session.exits == 0
    assert opened.open_positions
    entry_activity = [item for item in opened.activity if item.type == "entry"]
    assert any("Stop-loss" in reason for reason in entry_activity[0].reasons)

    # Next completed candle closes 1.2% below entry: through the −1.0% stop
    # while still inside the $1.50 session loss limit.
    holder["frame"] = next_candle(holder["frame"], -0.012)
    assert wait_until(lambda: service.status().session.exits == 1)

    closed = service.status()
    assert len(closed.completed_trades) == 1
    assert "Stop-loss" in closed.completed_trades[0].explanation
    assert closed.completed_trades[0].price == pytest.approx(entry_price * 0.988)
    assert closed.open_positions == []
    assert closed.session.stop_loss_price is None
    assert closed.session.take_profit_price is None
    assert closed.realized_pnl == pytest.approx(-1.2, abs=0.06)


def test_take_profit_closes_position_at_completed_close(service, monkeypatch):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)
    entry_price = float(holder["frame"]["close"].iloc[-1])

    holder["frame"] = next_candle(holder["frame"], 0.025)
    assert wait_until(lambda: service.status().session.exits == 1)

    closed = service.status()
    assert len(closed.completed_trades) == 1
    assert "Take-profit" in closed.completed_trades[0].explanation
    assert closed.completed_trades[0].price == pytest.approx(entry_price * 1.025)
    assert closed.open_positions == []
    assert closed.session.stop_loss_price is None
    assert closed.realized_pnl == pytest.approx(2.5, abs=0.06)


def test_gap_through_stop_loss_fills_at_candle_close(service, monkeypatch):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)
    # The live-mark feed is interrupted, so only the completed-candle path can
    # close the position: the stop-loss must fill at the gapped close.
    candle_fetch = bot_service.get_ohlcv

    def no_live_mark(symbol, interval, range_, *, allow_demo=True, provider="deriv"):
        if interval == "1m":
            raise MarketDataError("live mark feed unavailable")
        return candle_fetch(symbol, interval, range_, allow_demo=allow_demo, provider=provider)

    monkeypatch.setattr(bot_service, "get_ohlcv", no_live_mark)

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1)
    entry_price = float(holder["frame"]["close"].iloc[-1])
    stop_price = service.status().session.stop_loss_price

    # One candle gaps −8%: the exit fills at that close, not at the level.
    holder["frame"] = next_candle(holder["frame"], -0.08)
    assert wait_until(lambda: service.status().session.exits == 1)

    closed = service.status()
    exit_trade = closed.completed_trades[0]
    assert "Stop-loss" in exit_trade.explanation
    assert exit_trade.price == pytest.approx(entry_price * 0.92)
    assert exit_trade.price < stop_price
    assert closed.realized_pnl == pytest.approx(-8.0, abs=0.1)
    assert closed.open_positions == []


def _real_uptrend_frame() -> "object":
    """Deterministic steadily-rising candles for the *real* analysis pipeline."""
    count = 90
    closes = []
    price = 100.0
    for _ in range(count):
        price *= 1.01
        closes.append(price)
    opens = [closes[0] * 0.999] + closes[:-1]
    highs = [max(o, c) * 1.002 for o, c in zip(opens, closes)]
    lows = [min(o, c) * 0.998 for o, c in zip(opens, closes)]
    volumes = [1000.0 + (i % 7) * 50 for i in range(count)]
    for i in range(count - 12, count):
        volumes[i] = 1800.0 + (i - (count - 12)) * 60
    end = pd.Timestamp.now(tz="UTC").normalize() - pd.Timedelta(days=2)
    index = pd.date_range(end=end, periods=count, freq="1D", tz="UTC")
    return pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes},
        index=index,
    )


def test_real_candle_fixture_full_cycle_reconciles(service, monkeypatch):
    """Entry/exit/balances from genuine (unmocked) analysis on candle fixtures."""
    frame = _real_uptrend_frame()
    holder = install_market(monkeypatch, frame=frame)
    starting = service.account.snapshot()
    assert starting["trades"] == []
    assert starting["positions"] == []

    service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
    assert wait_until(lambda: service.status().session.entries == 1, timeout=3.0)

    opened = service.status()
    signal = opened.session.last_signal
    assert signal is not None and signal.action == "buy"
    assert signal.score >= signal.required_score
    assert signal.candle_complete
    assert opened.open_positions

    # One completed candle below the stop-loss closes the cycle automatically.
    holder["frame"] = next_candle(frame, -0.04)
    assert wait_until(lambda: service.status().session.exits == 1, timeout=3.0)

    closed = service.status()
    assert closed.open_positions == []
    assert len(closed.completed_trades) == 1
    buy = next(t for t in closed.account.trades if t.side == "buy")
    sell = next(t for t in closed.account.trades if t.side == "sell")
    expected_realized = (float(sell.price) - float(buy.price)) * float(buy.quantity)

    # The ledger, the bot session, and the account snapshot must all agree.
    assert float(sell.realized_pnl) == pytest.approx(expected_realized, abs=1e-4)
    assert closed.account.total_realized_pnl == pytest.approx(expected_realized, abs=1e-4)
    assert closed.realized_pnl == pytest.approx(expected_realized, abs=1e-4)
    assert closed.account.cash == pytest.approx(10000.0 + expected_realized, abs=0.05)
    assert closed.current_equity == pytest.approx(closed.account.cash, abs=0.05)
    assert closed.session.stop_loss_price is None
    assert closed.session.take_profit_price is None


def test_bot_accounts_are_isolated_between_users(service, monkeypatch, tmp_path):
    holder = install_market(monkeypatch)
    install_bullish(monkeypatch)
    other_account = PaperTradingAccount(db_path=tmp_path / "other.sqlite3")
    other = AutomatedPaperTradingService(
        other_account,
        poll_seconds=0.02,
        clock=lambda: 1000.0,
        utc_now_fn=utc_now,
        stop_join_seconds=0.05,
    )
    try:
        service.start(symbol="AAPL", interval="1d", range_="6mo", provider="yahoo-finance")
        assert wait_until(lambda: service.status().session.entries == 1)

        other_status = other.status()
        assert other_status.status == "Stopped"
        assert other_status.session is None
        other_snapshot = other_account.snapshot()
        assert other_snapshot["cash"] == pytest.approx(10000.0)
        assert other_snapshot["trades"] == []
        assert other_snapshot["positions"] == []

        # The first user's full cycle completes without touching the second.
        holder["frame"] = next_candle(holder["frame"], -0.02)
        assert wait_until(lambda: service.status().session.exits == 1)
        assert other_account.snapshot()["trades"] == []
        assert other_account.snapshot()["cash"] == pytest.approx(10000.0)
    finally:
        if other._status in ACTIVE_STATUSES or other._status == "Risk Limit Reached":
            other.stop()
