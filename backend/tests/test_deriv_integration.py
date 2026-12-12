"""Phase 2 regressions for the free, read-only Deriv market-data integration."""

from __future__ import annotations

import socket

import pytest
from fastapi.testclient import TestClient

import app.data.market_data as market_data
from app.data import (
    DEMO_PROVIDER,
    DERIV_PROVIDER,
    YAHOO_PROVIDER,
    MarketDataError,
)
from app.data import deriv_client
from app.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def reset_provider_state():
    market_data._market_cache.clear()
    market_data._cache_inflight.clear()
    with deriv_client._status_lock:
        deriv_client._status.update(
            {
                "last_success_at": None,
                "last_error": None,
                "last_error_at": None,
                "last_symbol": None,
                "last_candle_count": 0,
                "success_count": 0,
            }
        )
    yield
    market_data._market_cache.clear()
    market_data._cache_inflight.clear()


def sample_candles(count: int = 5) -> list[dict[str, float | int]]:
    return [
        {
            "epoch": 1_760_000_000 + index * 86_400,
            "open": 100.0 + index,
            "high": 102.0 + index,
            "low": 99.0 + index,
            "close": 101.0 + index,
        }
        for index in range(count)
    ]


def sample_frame(interval: str = "1d", count: int = 40):
    frame = market_data.generate_demo_data("R50", interval, "1mo", count=count)
    frame["volume"] = 0.0
    return frame


def fake_result(interval: str = "1d", count: int = 40) -> deriv_client.DerivCandleResult:
    frame = sample_frame(interval, count)
    return deriv_client.DerivCandleResult(
        frame=frame,
        requested_count=count,
        received_count=len(frame),
    )


def test_deriv_request_validates_and_normalises_candles(monkeypatch):
    payloads = []

    def fake_request(payload, timeout=None):
        payloads.append(payload)
        return {"candles": sample_candles()}

    monkeypatch.setattr(deriv_client, "_request", fake_request)
    result = deriv_client.request_candles("R_50", "1d", "1d")

    assert payloads[0]["ticks_history"] == "R_50"
    assert payloads[0]["granularity"] == 86_400
    assert payloads[0]["style"] == "candles"
    assert len(result.frame) == 5
    assert list(result.frame.columns) == ["open", "high", "low", "close", "volume"]
    assert (result.frame["volume"] == 0.0).all()
    assert result.frame.index.is_monotonic_increasing
    assert not result.frame.index.has_duplicates
    assert deriv_client.status_snapshot()["status"] == "connected"


def test_deriv_request_retries_transient_transport_failure_within_deadline(monkeypatch):
    calls = []
    clock = {"now": 100.0}

    def sleep(seconds):
        clock["now"] += seconds

    def fail_once(payload, deadline):
        calls.append((payload, deadline))
        if len(calls) == 1:
            clock["now"] = deadline
            raise deriv_client.DerivError("Provider request timed out.")
        return {"candles": sample_candles(30)}

    monkeypatch.setattr(deriv_client.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(deriv_client.time, "sleep", sleep)
    monkeypatch.setattr(deriv_client, "_request_once", fail_once)

    result = deriv_client.request_candles("R_50", "1d", "1d", timeout=2.0)

    assert len(result.frame) == 30
    assert len(calls) == 2
    assert calls[0][1] < calls[1][1] <= 102.0


def test_deriv_request_does_not_retry_provider_rejections(monkeypatch):
    calls = []

    def reject(payload, deadline):
        calls.append(payload)
        raise deriv_client.DerivError("Provider rate limit reached.")

    monkeypatch.setattr(deriv_client, "_request_once", reject)
    monkeypatch.setattr(deriv_client.time, "sleep", lambda _seconds: None)

    with pytest.raises(deriv_client.DerivError, match="rate limit"):
        deriv_client.request_candles("R_50", "1d", "1d", timeout=2.0)

    assert len(calls) == 1


@pytest.mark.parametrize(
    "candles",
    [
        [{"epoch": 1, "open": 10, "high": 9, "low": 8, "close": 10}],
        [{"epoch": 1, "open": 10, "high": 11, "low": 12, "close": 10}],
        [{"epoch": 1, "open": "bad", "high": 11, "low": 9, "close": 10}],
        [],
    ],
)
def test_deriv_rejects_invalid_candle_data(candles):
    with pytest.raises(deriv_client.DerivError, match="candle"):
        deriv_client.candles_to_frame(candles, 86_400)


def test_deriv_rejects_duplicate_timestamps():
    candles = sample_candles(2)
    candles[1]["epoch"] = candles[0]["epoch"]
    with pytest.raises(deriv_client.DerivError, match="duplicate"):
        deriv_client.candles_to_frame(candles, 86_400)


def test_deriv_missing_symbol_and_rate_limit_errors_are_sanitized():
    assert deriv_client._error_message({"error": {"code": "InvalidSymbol"}}) == (
        "Provider does not recognise that symbol."
    )
    assert deriv_client._error_message({"error": {"code": "RateLimit"}}) == (
        "Provider rate limit reached."
    )


def test_deriv_probe_failure_never_reports_a_connection(monkeypatch):
    def timeout(*_args, **_kwargs):
        raise socket.timeout("simulated outage")

    monkeypatch.setattr(deriv_client, "request_candles", timeout)
    status = deriv_client.probe_connection()

    assert status["status"] == "unavailable"
    assert status["last_error"] == "Provider request timed out."
    assert status["last_success_at"] is None
    assert "connected" not in status["detail"].lower()


def test_deriv_status_is_stale_after_success_then_error():
    deriv_client.record_success("R_50", 30)
    deriv_client.record_error(socket.timeout("simulated outage"))

    status = deriv_client.status_snapshot()

    assert status["status"] == "stale"
    assert status["last_success_at"] is not None
    assert status["last_error"] == "Provider request timed out."
    assert status["last_error_at"] is not None
    assert status["last_error_at"] >= status["last_success_at"]
    assert status["last_symbol"] == "R_50"
    assert status["success_count"] == 1


def test_deriv_probe_uses_a_small_daily_request(monkeypatch):
    payloads = []

    def fake_request(payload, timeout=None):
        payloads.append(payload)
        return {"candles": sample_candles(30)}

    monkeypatch.setattr(deriv_client, "_request", fake_request)
    status = deriv_client.probe_connection()

    assert payloads[0]["ticks_history"] == deriv_client.PROBE_SYMBOL
    assert payloads[0]["granularity"] == 86_400
    assert payloads[0]["count"] <= 100
    assert status["status"] == "connected"
    assert status["last_candle_count"] == 30


def test_deriv_persistent_stream_idle_window_covers_stale_after():
    """A quiet-but-healthy Deriv subscription must not be killed by the short idle timeout.

    The live ``ticks`` subscription is persistent; its idle read window must cover
    the provider staleness window so a healthy-but-quiet stream is not reported as
    ``Provider request timed out.`` before staleness would ever be judged.
    """
    stream = deriv_client.DerivTickStream("R_50")
    transport = stream._factory()
    assert getattr(transport, "persistent", False) is True
    assert float(getattr(transport, "timeout", 0)) >= stream.stale_after


def test_deriv_is_primary_provider_for_curated_symbols(monkeypatch):
    calls = []
    yahoo_calls = []

    def fake_deriv(symbol, interval, range_, **_kwargs):
        calls.append((symbol, interval, range_))
        return fake_result(interval)

    def fake_yahoo(*_args, **_kwargs):
        yahoo_calls.append(1)
        return sample_frame()

    monkeypatch.setattr(market_data.deriv_client, "request_candles", fake_deriv)
    monkeypatch.setattr(market_data, "_fetch_yahoo", fake_yahoo)

    data = market_data.get_ohlcv("r50", "1d", "1d")

    assert calls == [("R_50", "1d", "1d")]
    assert yahoo_calls == []
    assert data.source == "live"
    assert data.provider == DERIV_PROVIDER
    assert data.provider_symbol == "R_50"
    assert data.provider_status == "ok"
    assert data.provider_error is None
    assert "Deriv candles do not include volume" in data.note
    assert "Yahoo Finance" not in data.note


def test_yahoo_fallback_is_labelled_when_deriv_is_unavailable(monkeypatch):
    yahoo_calls = []

    def fail_deriv(*_args, **_kwargs):
        raise deriv_client.DerivError("Provider request timed out.")

    def fake_yahoo(symbol, interval, range_):
        yahoo_calls.append(symbol)
        return sample_frame(interval)

    monkeypatch.setattr(market_data.deriv_client, "request_candles", fail_deriv)
    monkeypatch.setattr(market_data, "_fetch_yahoo", fake_yahoo)

    data = market_data.get_ohlcv("XAUUSD", "1d", "1d")

    assert yahoo_calls == ["GC=F"]
    assert data.source == "live"
    assert data.provider == YAHOO_PROVIDER
    assert data.provider_symbol == "GC=F"
    assert data.provider_status == "fallback"
    assert data.provider_error == "Provider request timed out."
    assert "Yahoo Finance public market data fallback" in data.note


def test_demo_fallback_is_labelled_when_all_live_providers_fail(monkeypatch):
    def fail_deriv(*_args, **_kwargs):
        raise deriv_client.DerivError("Provider network error.")

    def fail_yahoo(*_args, **_kwargs):
        raise socket.timeout("simulated outage")

    monkeypatch.setattr(market_data.deriv_client, "request_candles", fail_deriv)
    monkeypatch.setattr(market_data, "_fetch_yahoo", fail_yahoo)

    data = market_data.get_ohlcv("R50", "1d", "1d")

    assert data.source == "demo"
    assert data.provider == DEMO_PROVIDER
    assert data.provider_status == "fallback"
    assert "showing labelled demo data" in data.note
    assert "Provider network error." in data.note
    assert "not real market prices" in data.note.lower()


def test_strict_mode_reports_combined_provider_failure(monkeypatch):
    def fail_deriv(*_args, **_kwargs):
        raise deriv_client.DerivError("Provider network error.")

    def fail_yahoo(*_args, **_kwargs):
        raise socket.timeout("simulated outage 127.0.0.1")

    monkeypatch.setattr(market_data.deriv_client, "request_candles", fail_deriv)
    monkeypatch.setattr(market_data, "_fetch_yahoo", fail_yahoo)

    with pytest.raises(MarketDataError) as error:
        market_data.get_ohlcv("BTCUSD", "1d", "1d", allow_demo=False)

    message = str(error.value)
    assert message.startswith("Market data unavailable: Provider network error.")
    assert "Yahoo Finance: Provider request timed out." in message
    assert "127.0.0.1" not in message


def test_deriv_native_four_hour_candles_are_not_locally_aggregated(monkeypatch):
    calls = []

    def fake_deriv(symbol, interval, range_, **_kwargs):
        calls.append((symbol, interval))
        return fake_result(interval)

    monkeypatch.setattr(market_data.deriv_client, "request_candles", fake_deriv)
    data = market_data.get_ohlcv("R50", "4h", "1mo")

    assert calls == [("R_50", "4h")]
    assert data.provider == DERIV_PROVIDER
    assert "aggregated locally" not in data.note


def test_weekly_deriv_candles_are_aggregated_from_daily_data(monkeypatch):
    calls = []

    def fake_deriv(symbol, interval, range_, **_kwargs):
        calls.append((symbol, interval))
        return fake_result("1d")

    monkeypatch.setattr(market_data.deriv_client, "request_candles", fake_deriv)
    data = market_data.get_ohlcv("R50", "1wk", "3mo")

    assert calls == [("R_50", "1d")]
    assert data.provider == DERIV_PROVIDER
    assert "aggregated locally from complete daily" in data.note
    assert len(data.frame) > 0


def test_failed_local_aggregation_uses_labelled_demo_fallback(monkeypatch):
    def fake_deriv(symbol, interval, range_, **_kwargs):
        return fake_result("1d")

    def fail_aggregation(*_args, **_kwargs):
        raise deriv_client.DerivError("Provider returned no candles.")

    monkeypatch.setattr(market_data.deriv_client, "request_candles", fake_deriv)
    monkeypatch.setattr(market_data, "_aggregate_deriv_daily", fail_aggregation)
    data = market_data.get_ohlcv("R50", "1wk", "1d")

    assert data.source == "demo"
    assert data.provider == DEMO_PROVIDER
    assert data.provider_status == "fallback"
    assert "Provider returned no candles." in data.note
    assert "Not real market prices" in data.note


def test_market_and_analysis_endpoints_expose_provider_attribution(monkeypatch):
    def fake_deriv(symbol, interval, range_, **_kwargs):
        return fake_result(interval)

    monkeypatch.setattr(market_data.deriv_client, "request_candles", fake_deriv)

    market = client.get("/api/market/data?symbol=R50&interval=1d&range=1mo")
    analysis = client.get("/api/analysis?symbol=R50&interval=1d&range=1mo")

    assert market.status_code == 200
    assert analysis.status_code == 200
    assert market.json()["provider"] == DERIV_PROVIDER
    assert analysis.json()["provider"] == DERIV_PROVIDER
    assert "Deriv candles do not include volume" in market.json()["note"]


def test_integration_status_endpoints_are_registered_and_honest(monkeypatch):
    schema = client.get("/openapi.json").json()
    assert "get" in schema["paths"]["/api/integrations/deriv"]
    assert "post" in schema["paths"]["/api/integrations/deriv/test"]

    initial = client.get("/api/integrations/deriv")
    assert initial.status_code == 200
    assert initial.json()["status"] == "not_tested"
    assert initial.json()["authentication_required"] is False

    def connected_status():
        return {
            **deriv_client.status_snapshot(),
            "status": "connected",
            "last_success_at": "2026-11-29T12:00:00Z",
            "last_symbol": "R_50",
            "last_candle_count": 10,
        }

    monkeypatch.setattr("app.api.integrations.probe_connection", connected_status)
    tested = client.post("/api/integrations/deriv/test")
    assert tested.status_code == 200
    assert tested.json()["status"] == "connected"
    assert tested.json()["last_symbol"] == "R_50"
