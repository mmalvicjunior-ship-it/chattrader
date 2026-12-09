from __future__ import annotations

import socket
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import app.data.market_data as market_data
from app.data import deriv_client, kraken_client
from app.data import MarketData, latest_candle_is_stale
from app.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def clear_market_cache():
    market_data._market_cache.clear()
    market_data._cache_inflight.clear()
    yield
    market_data._market_cache.clear()
    market_data._cache_inflight.clear()


def candle_frame(count: int = 60) -> pd.DataFrame:
    index = pd.date_range(
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        periods=count,
        freq="min",
    )
    return pd.DataFrame(
        {
            "open": [100.0 + index for index in range(count)],
            "high": [102.0 + index for index in range(count)],
            "low": [99.0 + index for index in range(count)],
            "close": [101.0 + index for index in range(count)],
            "volume": [0.0] * count,
        },
        index=index,
    )


def test_deriv_historical_endpoint_maps_r50_and_timeframe(monkeypatch):
    calls = []

    def request_candles(symbol, interval, range_, timeout=None):
        calls.append((symbol, interval, range_, timeout))
        frame = candle_frame()
        return deriv_client.DerivCandleResult(
            frame=frame,
            requested_count=len(frame),
            received_count=len(frame),
        )

    monkeypatch.setattr(deriv_client, "request_candles", request_candles)
    response = client.get(
        "/api/market/data",
        params={"symbol": "R50", "interval": "5m", "range": "1d", "provider": "deriv"},
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["symbol"], body["interval"], body["provider"]) == (
        "R50",
        "5m",
        "Deriv public market data",
    )
    assert body["source"] == "live"
    assert len(body["candles"]) == 60
    assert calls[0][:3] == ("R_50", "5m", "1d")
    assert 0 < calls[0][3] <= market_data.MARKET_DATA_REQUEST_BUDGET_SECONDS


def test_kraken_historical_endpoint_keeps_curated_link_pair(monkeypatch):
    calls = []

    def request_candles(symbol, interval, range_, timeout=None):
        calls.append((symbol, interval, range_, timeout))
        return SimpleNamespace(frame=candle_frame(), history_note="Controlled test fixture.")

    monkeypatch.setattr(kraken_client, "request_candles", request_candles)
    response = client.get(
        "/api/market/data",
        params={
            "symbol": "LINKUSD",
            "interval": "1m",
            "range": "1d",
            "provider": "kraken",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "live"
    assert body["provider"] == "Kraken public market data"
    assert body["symbol"] == "LINKUSD"
    assert market_data.KRAKEN_SYMBOLS["LINKUSD"] == "LINK/USD"
    assert calls[0][:3] == ("LINKUSD", "1m", "1d")
    assert 0 < calls[0][3] <= market_data.MARKET_DATA_REQUEST_BUDGET_SECONDS


def test_provider_timeout_returns_labelled_demo_before_frontend_deadline(monkeypatch):
    timeouts = []

    def timeout(*_args, timeout=None, **_kwargs):
        timeouts.append(timeout)
        raise socket.timeout("controlled provider timeout")

    monkeypatch.setattr(deriv_client, "request_candles", timeout)
    response = client.get(
        "/api/market/data",
        params={"symbol": "R50", "interval": "1m", "range": "1d", "provider": "deriv"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "demo"
    assert body["provider"] == "Demo data"
    assert body["provider_status"] == "fallback"
    assert "Provider request timed out" in body["provider_error"]
    assert market_data.MARKET_DATA_REQUEST_BUDGET_SECONDS < 8.0
    assert 0 < timeouts[0] <= market_data.MARKET_DATA_REQUEST_BUDGET_SECONDS


def test_market_freshness_uses_observation_age_not_recent_fetch_time(monkeypatch):
    data = MarketData(
        frame=candle_frame(),
        source="live",
        provider=market_data.DERIV_PROVIDER,
        symbol="R50",
        fetched_at=datetime.now(timezone.utc),
    )

    assert data.freshness_seconds is not None
    assert data.freshness_seconds > 300 * 24 * 60 * 60
    assert latest_candle_is_stale(data.frame, "1m")

    monkeypatch.setattr("app.api.market.get_ohlcv", lambda *_args, **_kwargs: data)
    response = client.get(
        "/api/market/data",
        params={"symbol": "R50", "interval": "1m", "range": "1d", "provider": "deriv"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["data_stale"] is True
    assert body["freshness_seconds"] > 300 * 24 * 60 * 60
    assert "latest historical candle is stale" in body["note"]


def test_live_provider_attempt_resolves_inside_shared_budget_before_fallback(monkeypatch):
    """A live provider attempt must resolve inside the shared provider budget.

    The budget is the deadline a live provider attempt (and any fallback inside the
    same load) resolves against. It must stay below the frontend abort deadline so the
    labelled fallback still resolves inside the request the browser is willing to
    serve, while retaining headroom for genuine public-provider latency instead of
    truncating the live attempt into a spurious timeout.
    """
    clock = {"now": 100.0}
    monkeypatch.setattr(market_data.time, "monotonic", lambda: clock["now"])
    monkeypatch.setenv("MARKET_DATA_TIMEOUT_SECONDS", "10")
    token = market_data._provider_request_deadline.set(107.5)
    try:
        assert market_data._timeout() == pytest.approx(market_data.MARKET_DATA_REQUEST_BUDGET_SECONDS)
    finally:
        market_data._provider_request_deadline.reset(token)
    assert market_data.MARKET_DATA_REQUEST_BUDGET_SECONDS < 8.0


def test_deriv_yahoo_fallback_shares_the_original_request_deadline(monkeypatch):
    clock = {"now": 100.0}
    timeouts = []
    monkeypatch.setattr(market_data.time, "monotonic", lambda: clock["now"])

    def timeout_deriv(*_args, timeout=None, **_kwargs):
        timeouts.append(timeout)
        clock["now"] += timeout
        raise socket.timeout("controlled Deriv timeout")

    def timeout_yahoo(*_args, **_kwargs):
        timeouts.append(market_data._timeout())
        raise socket.timeout("no remaining request budget")

    monkeypatch.setattr(deriv_client, "request_candles", timeout_deriv)
    monkeypatch.setattr(market_data, "_fetch_yahoo", timeout_yahoo)
    data = market_data.get_ohlcv("XAUUSD", "1d", "1d")

    assert data.source == "demo"
    assert timeouts == [
        market_data.MARKET_DATA_REQUEST_BUDGET_SECONDS,
        0.05,
    ]


def test_inflight_historical_requests_share_one_provider_fetch(monkeypatch):
    calls = []

    def request_candles(symbol, interval, range_, **_kwargs):
        calls.append((symbol, interval, range_))
        frame = candle_frame()
        return deriv_client.DerivCandleResult(
            frame=frame,
            requested_count=len(frame),
            received_count=len(frame),
        )

    monkeypatch.setattr(deriv_client, "request_candles", request_candles)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda _: market_data.get_ohlcv("R50", "1m", "1d"),
            range(2),
        ))

    assert calls == [("R_50", "1m", "1d")]
    assert all(result.source == "live" for result in results)
