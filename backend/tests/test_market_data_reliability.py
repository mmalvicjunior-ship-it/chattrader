"""Phase 5.4 market-data reliability regressions with mocked provider calls."""

from __future__ import annotations

import socket
import urllib.error
from datetime import timedelta

import numpy as np
import pandas as pd
import pytest

import app.data.market_data as market_data
from app.data import FOREX_SYMBOLS, MarketDataError


@pytest.fixture(autouse=True)
def clear_market_cache():
    market_data._market_cache.clear()
    market_data._cache_inflight.clear()
    yield
    market_data._market_cache.clear()
    market_data._cache_inflight.clear()


def mock_frame(symbol: str) -> "object":
    return market_data.generate_demo_data(symbol, "1d", "1mo", count=40)


@pytest.mark.parametrize("display,provider", sorted(FOREX_SYMBOLS.items()))
def test_supported_forex_pairs_translate_only_for_the_provider(monkeypatch, display, provider):
    calls = []

    def fake_fetch(symbol, interval, range_):
        calls.append(symbol)
        return mock_frame(symbol)

    monkeypatch.setattr(market_data, "_fetch_yahoo", fake_fetch)
    data = market_data.get_ohlcv(display.lower(), "1d", "1mo")

    assert calls == [provider]
    assert data.symbol == display
    assert data.provider_symbol == provider
    assert data.source == "live"
    assert data.provider_status == "ok"
    assert data.provider_error is None


@pytest.mark.parametrize("symbol", ["EURJPY", "AUDCAD", "USDEUR", "EURUSD=X", "BAD/SYM"])
def test_unsupported_symbols_are_rejected_before_a_provider_request(monkeypatch, symbol):
    calls = []

    def fake_fetch(*_args, **_kwargs):
        calls.append(1)
        return mock_frame("AAPL")

    monkeypatch.setattr(market_data, "_fetch_yahoo", fake_fetch)
    with pytest.raises(MarketDataError):
        market_data.get_ohlcv(symbol, "1d", "1mo")
    assert calls == []


@pytest.mark.parametrize("symbol", ["AAPL", "BRK-B", "MSFT"])
def test_existing_stock_symbols_remain_compatible(monkeypatch, symbol):
    calls = []

    def fake_fetch(provider_symbol, interval, range_):
        calls.append(provider_symbol)
        return mock_frame(provider_symbol)

    monkeypatch.setattr(market_data, "_fetch_yahoo", fake_fetch)
    data = market_data.get_ohlcv(symbol, "1d", "1mo")

    assert calls == [symbol]
    assert data.symbol == symbol
    assert data.provider_symbol == symbol
    assert data.source == "live"


def test_provider_timeout_is_visible_on_demo_fallback(monkeypatch):
    def timeout(*_args, **_kwargs):
        raise socket.timeout("simulated timeout")

    monkeypatch.setattr(market_data, "_fetch_yahoo", timeout)
    data = market_data.get_ohlcv("TIMEOUT", "1d", "1mo")

    assert data.source == "demo"
    assert data.provider_status == "fallback"
    assert data.provider_error == "Provider request timed out."
    assert "Provider request timed out." in data.note


def test_provider_http_429_is_sanitized_and_visible(monkeypatch):
    def rate_limited(*_args, **_kwargs):
        raise urllib.error.HTTPError(
            "https://provider.invalid/chart", 429, "Too Many Requests", {}, None
        )

    monkeypatch.setattr(market_data, "_fetch_yahoo", rate_limited)
    data = market_data.get_ohlcv("RATE", "1d", "1mo")

    assert data.source == "demo"
    assert data.provider_status == "fallback"
    assert data.provider_error == "Provider rate limit (HTTP 429)."
    assert "provider.invalid" not in data.note


def test_provider_recovery_replaces_fallback_with_live_data(monkeypatch):
    clock = {"now": 1000.0}
    calls = {"count": 0}
    monkeypatch.setattr(market_data, "_now", lambda: clock["now"])

    def fail_then_recover(symbol, interval, range_):
        calls["count"] += 1
        if calls["count"] == 1:
            raise socket.timeout("simulated timeout")
        return mock_frame(symbol)

    monkeypatch.setattr(market_data, "_fetch_yahoo", fail_then_recover)

    fallback = market_data.get_ohlcv("RECOVER", "1d", "1mo")
    assert fallback.source == "demo"
    assert fallback.provider_status == "fallback"

    clock["now"] += market_data.MARKET_DATA_CACHE_SECONDS + 1
    recovered = market_data.get_ohlcv("RECOVER", "1d", "1mo")

    assert calls["count"] == 2
    assert recovered.source == "live"
    assert recovered.provider_status == "ok"
    assert recovered.provider_error is None


def test_strict_mode_reports_unavailable_data_without_exposing_provider_details(monkeypatch):
    def timeout(*_args, **_kwargs):
        raise socket.timeout("secret endpoint detail 127.0.0.1")

    monkeypatch.setattr(market_data, "_fetch_yahoo", timeout)
    with pytest.raises(MarketDataError) as error:
        market_data.get_ohlcv("STRICT", "1d", "1mo", allow_demo=False)

    message = str(error.value)
    assert message.startswith("Market data unavailable: Provider request timed out.")
    assert "secret endpoint detail" not in message


def test_completed_candle_frame_drops_every_trailing_incomplete_candle():
    index = pd.date_range("2026-01-01", periods=5, freq="h", tz="UTC")
    frame = pd.DataFrame(
        {
            "open": np.full(5, 100.0),
            "high": np.full(5, 101.0),
            "low": np.full(5, 99.0),
            "close": np.full(5, 100.0),
            "volume": np.full(5, 10.0),
        },
        index=index,
    )
    # The last two starts are in progress/future relative to this clock; only
    # the first three candles have their full nominal duration plus tolerance.
    now = (index[-3] + timedelta(hours=1, minutes=3)).to_pydatetime()

    completed = market_data.completed_candle_frame(frame, "1h", now=now)

    assert list(completed.index) == list(index[:3])
