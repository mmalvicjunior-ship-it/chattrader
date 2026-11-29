"""API smoke tests using the in-process FastAPI test client."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

import app.data.market_data as market_data
from app.data import MarketDataError
from app.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def clear_market_cache():
    market_data._market_cache.clear()
    market_data._cache_inflight.clear()
    yield
    market_data._market_cache.clear()
    market_data._cache_inflight.clear()


def force_demo(monkeypatch):
    def offline(*_args, **_kwargs):
        raise RuntimeError("offline for test")

    monkeypatch.setattr("app.data.market_data._fetch_yahoo", offline)


def test_health_endpoint():
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_market_endpoint_with_demo_fallback(monkeypatch):
    force_demo(monkeypatch)
    response = client.get("/api/market/data?symbol=MSFT&interval=1d&range=1mo")
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "demo"
    assert body["symbol"] == "MSFT"
    assert len(body["candles"]) > 0
    assert "Not real market prices" in body["note"]


def test_market_endpoint_supports_locally_aggregated_four_hours(monkeypatch):
    force_demo(monkeypatch)
    response = client.get("/api/market/data?symbol=MSFT&interval=4h&range=6mo")
    assert response.status_code == 200
    body = response.json()
    assert body["interval"] == "4h"
    assert len(body["candles"]) > 0
    assert body["latest_candle_complete"] is None
    assert "aggregated locally from 1h" in body["note"]
    assert body["note"].count("aggregated locally from 1h") == 1

    hours = {int(candle["time"][11:13]) for candle in body["candles"]}
    assert hours <= {0, 4, 8, 12, 16, 20}

    hourly = client.get("/api/market/data?symbol=MSFT&interval=1h&range=6mo").json()
    assert len(body["candles"]) < len(hourly["candles"])


def test_four_hour_live_note_does_not_claim_in_progress_candles(monkeypatch):
    import numpy as np
    import pandas as pd

    def live_hourly(symbol, interval, range_):
        assert interval == "1h"
        index = pd.date_range("2026-01-01", periods=8, freq="h", tz="UTC")
        return pd.DataFrame(
            {
                "open": np.full(8, 100.0),
                "high": np.full(8, 101.0),
                "low": np.full(8, 99.0),
                "close": np.full(8, 100.0),
                "volume": np.full(8, 100.0),
            },
            index=index,
        )

    monkeypatch.setattr(market_data, "_fetch_yahoo", live_hourly)
    response = client.get("/api/market/data?symbol=MSFT&interval=4h&range=6mo")
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "live"
    assert body["latest_candle_complete"] is None
    lowered = body["note"].lower()
    assert "in-progress" not in lowered
    assert "four consecutive complete 1h candles" in lowered
    assert "completeness is verified locally, not provider-confirmed" in lowered
    assert body["note"].count("4h candles are") == 1
    assert body["note"].count("Public market data from Yahoo Finance") == 1


def test_analysis_endpoint_supports_four_hours(monkeypatch):
    force_demo(monkeypatch)
    response = client.get("/api/analysis?symbol=MSFT&interval=4h&range=6mo")
    assert response.status_code == 200
    body = response.json()
    assert body["interval"] == "4h"
    assert body["latest_candle_complete"] is None


def test_analysis_endpoint_with_demo_fallback(monkeypatch):
    force_demo(monkeypatch)
    response = client.get("/api/analysis?symbol=MSFT&interval=1d&range=1mo")
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "demo"
    existing_fields = {
        "symbol",
        "interval",
        "range",
        "source",
        "moving_averages",
        "rsi",
        "macd",
        "support_resistance",
        "trend",
        "explanations",
        "summary",
        "disclaimer",
    }
    phase_three_fields = {
        "patterns",
        "volume",
        "volatility",
        "volume_ma",
        "relative_volume",
        "atr",
        "historical_volatility",
    }
    assert existing_fields <= set(body)
    assert phase_three_fields <= set(body)
    assert "explanations" in body and "summary" in body
    assert body["trend"]["direction"] in ("uptrend", "downtrend", "sideways")
    assert "guaranteed predictions" in body["disclaimer"]
    assert {
        "patterns",
        "volume",
        "volatility",
        "observations",
        "bullish_evidence",
        "bearish_evidence",
        "conflicting_signals",
        "data_quality",
    } <= set(body["explanations"])


def test_analysis_endpoint_keeps_interval_specific_volatility(monkeypatch):
    force_demo(monkeypatch)
    response = client.get("/api/analysis?symbol=MSFT&interval=1H&range=1mo")
    assert response.status_code == 200
    body = response.json()
    assert body["interval"] == "1h"
    assert body["volatility"]["interval"] == "1h"
    assert body["volatility"]["annualization_periods"] == 1638
    assert "different intervals are not directly comparable" in body["volatility"]["method"]
    assert body["patterns"]["count"] <= 25


@pytest.mark.parametrize(
    "query",
    ["/api/market/data?symbol=BAD%20SYMBOL", "/api/analysis?interval=3s", "/api/market/data?range=forever"],
)
def test_invalid_parameters_return_400(query):
    assert client.get(query).status_code == 400


def test_market_cache_returns_isolated_dataframe_copies(monkeypatch):
    calls = {"count": 0}

    def fake_fetch(symbol, interval, range_):
        calls["count"] += 1
        frame = market_data.generate_demo_data(symbol, interval, range_)
        frame.iloc[0, frame.columns.get_loc("close")] = 123.0
        return frame

    monkeypatch.setattr(market_data, "_fetch_yahoo", fake_fetch)
    first = market_data.get_ohlcv("CACHE", "1d", "1mo")
    first.frame.iloc[0, first.frame.columns.get_loc("close")] = 999.0
    second = market_data.get_ohlcv("CACHE", "1d", "1mo")

    assert calls["count"] == 1
    assert first.frame is not second.frame
    assert second.frame.iloc[0, second.frame.columns.get_loc("close")] == 123.0


def test_market_cache_expires(monkeypatch):
    clock = {"now": 1000.0}
    calls = {"count": 0}
    monkeypatch.setattr(market_data, "_now", lambda: clock["now"])

    def fake_fetch(symbol, interval, range_):
        calls["count"] += 1
        return market_data.generate_demo_data(symbol, interval, range_)

    monkeypatch.setattr(market_data, "_fetch_yahoo", fake_fetch)
    market_data.get_ohlcv("EXPIRY", "1d", "1mo")
    market_data.get_ohlcv("EXPIRY", "1d", "1mo")
    assert calls["count"] == 1

    clock["now"] += market_data.MARKET_DATA_CACHE_SECONDS + 1
    market_data.get_ohlcv("EXPIRY", "1d", "1mo")
    assert calls["count"] == 2


def test_allow_demo_false_does_not_reuse_cached_demo(monkeypatch):
    force_demo(monkeypatch)
    assert market_data.get_ohlcv("STRICT", "1d", "1mo", allow_demo=True).source == "demo"
    with pytest.raises(MarketDataError, match="Market data unavailable"):
        market_data.get_ohlcv("STRICT", "1d", "1mo", allow_demo=False)


def test_market_cache_uses_demo_fallback_and_avoids_repeated_failures(monkeypatch):
    calls = {"count": 0}

    def offline(*_args, **_kwargs):
        calls["count"] += 1
        raise RuntimeError("offline test")

    monkeypatch.setattr(market_data, "_fetch_yahoo", offline)
    first = market_data.get_ohlcv("OFFLINE", "1d", "1mo")
    second = market_data.get_ohlcv("OFFLINE", "1d", "1mo")

    assert first.source == second.source == "demo"
    assert calls["count"] == 1


def test_concurrent_identical_requests_share_one_provider_call(monkeypatch):
    calls = []
    lock = threading.Lock()

    def fake_fetch(symbol, interval, range_):
        with lock:
            calls.append(1)
        return market_data.generate_demo_data(symbol, interval, range_)

    monkeypatch.setattr(market_data, "_fetch_yahoo", fake_fetch)
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(
            executor.map(
                lambda _: market_data.get_ohlcv("RACE", "1d", "1mo"),
                range(4),
            )
        )

    assert len(calls) == 1
    assert all(result.source == "live" for result in results)
    assert len({id(result.frame) for result in results}) == 4


def test_market_and_analysis_endpoints_share_cached_data(monkeypatch):
    calls = {"count": 0}

    def offline(*_args, **_kwargs):
        calls["count"] += 1
        raise RuntimeError("offline test")

    monkeypatch.setattr("app.data.market_data._fetch_yahoo", offline)
    market = client.get("/api/market/data?symbol=SHARED&interval=1d&range=1mo")
    analysis = client.get("/api/analysis?symbol=SHARED&interval=1d&range=1mo")

    assert market.status_code == 200
    assert analysis.status_code == 200
    assert calls["count"] == 1
    assert market.json()["source"] == analysis.json()["source"] == "demo"
    assert len(analysis.json()["rsi"]) == len(market.json()["candles"])


def test_chat_endpoint_is_registered():
    schema = client.get("/openapi.json").json()
    assert "/api/chat" in schema["paths"]
    assert "post" in schema["paths"]["/api/chat"]
