"""Phase 3 provider registry, provenance and live-primitive tests."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.data import (
    DEMO_PROVIDER,
    DERIV_PROVIDER,
    KRAKEN_PROVIDER,
    MT4_PROVIDER,
    MT5_PROVIDER,
    YAHOO_PROVIDER,
    deriv_client,
    kraken_client,
    market_data,
)
from app.integrations import provider_registry
from app.main import app

client = TestClient(app)


def frame(periods: int = 8) -> pd.DataFrame:
    end = pd.Timestamp.now(tz="UTC").floor("D")
    index = pd.date_range(end=end - pd.Timedelta(days=1), periods=periods, freq="D")
    return pd.DataFrame(
        {
            "open": np.full(periods, 100.0),
            "high": np.full(periods, 102.0),
            "low": np.full(periods, 99.0),
            "close": np.full(periods, 101.0),
            "volume": np.full(periods, 1000.0),
        },
        index=index,
    )


def deriv_status(status: str) -> dict:
    return {
        "provider": DERIV_PROVIDER,
        "status": status,
        "detail": f"Controlled {status} state.",
        "last_success_at": "2026-11-29T12:00:00Z" if status == "connected" else None,
        "last_error": "Public request failed." if status == "unavailable" else None,
        "last_symbol": "R_50" if status == "connected" else None,
        "last_candle_count": 10 if status == "connected" else 0,
        "success_count": 1 if status == "connected" else 0,
        "authentication_required": False,
        "markets": list(deriv_client.SUPPORTED_MARKETS),
        "timeframes": list(deriv_client.SUPPORTED_TIMEFRAMES),
        "max_candles": deriv_client.MAX_CANDLES,
        "rate_limit_note": "220 requests per minute.",
        "documentation": "https://developers.deriv.com/docs/intro/api-overview/",
    }


class FakeTransport:
    def __init__(self, messages: list[str]) -> None:
        self.messages = list(messages)
        self.sent: list[dict] = []
        self.connected = False
        self.closed = 0

    def connect(self) -> None:
        self.connected = True

    def send_json(self, payload: dict) -> None:
        self.sent.append(payload)

    def receive_text(self) -> str:
        return self.messages.pop(0)

    def close(self) -> None:
        self.closed += 1


def kraken_status(status: str) -> dict:
    return {
        "provider": KRAKEN_PROVIDER,
        "status": status,
        "detail": f"Controlled {status} state.",
        "last_success_at": "2026-11-29T12:00:00Z" if status == "connected" else None,
        "last_error": "Provider network error." if status == "unavailable" else None,
        "last_symbol": "BTCUSD" if status == "connected" else None,
        "last_candle_count": 720 if status == "connected" else 0,
        "success_count": 1 if status == "connected" else 0,
        "authentication_required": False,
        "markets": list(kraken_client.SUPPORTED_MARKETS),
        "timeframes": list(kraken_client.SUPPORTED_TIMEFRAMES),
        "max_candles": kraken_client.MAX_CANDLES,
        "rate_limit_note": "Public OHLC caching and timeouts.",
        "documentation": "https://docs.kraken.com/api/docs/rest-api/get-ohlc-data",
        "live_stream": {
            "supported": True,
            "enabled_in_charts": True,
            "status": "live" if status == "connected" else "inactive",
            "connections": 1 if status == "connected" else 0,
        },
    }


def tick_message(symbol: str, epoch: int, quote: float) -> str:
    return json.dumps(
        {
            "msg_type": "tick",
            "tick": {
                "symbol": symbol,
                "epoch": epoch,
                "quote": quote,
                "bid": quote - 0.1,
                "ask": quote + 0.1,
                "pip_size": 2,
            },
        }
    )


def _unavailable_terminal_status(provider: str) -> dict:
    return {
        "provider": provider,
        "status": "unavailable",
        "detail": "No local terminal is available for this test.",
        "last_success_at": None,
        "last_error": None,
        "last_symbol": None,
        "last_candle_count": 0,
        "success_count": 0,
        "timeframes": [],
        "rate_limit_note": "",
        "streaming": {},
    }


def _patch_terminal_clients(monkeypatch):
    empty_catalog = {"symbols": {}, "asset_classes": {}}
    for provider_id, name in (
        ("metatrader-5", MT5_PROVIDER),
        ("metatrader-4", MT4_PROVIDER),
    ):
        adapter = provider_registry.PROVIDERS[provider_id]
        monkeypatch.setattr(
            adapter.client,
            "status_snapshot",
            lambda name=name: _unavailable_terminal_status(name),
        )
        monkeypatch.setattr(
            adapter.client,
            "symbol_catalog",
            lambda force=False: dict(empty_catalog),
        )
        adapter.refresh(force=True)


def test_provider_directory_is_honest_and_complete(monkeypatch):
    monkeypatch.setattr(
        provider_registry.deriv_client, "status_snapshot", lambda: deriv_status("not_tested")
    )
    _patch_terminal_clients(monkeypatch)
    response = client.get("/api/providers")
    assert response.status_code == 200

    payload = response.json()
    by_id = {item["id"]: item for item in payload["providers"]}
    statuses = {item["provider_id"]: item for item in payload["statuses"]}

    assert len(by_id) == len(statuses) == 9
    assert by_id["deriv"]["readiness"] == "supported"
    assert by_id["deriv"]["logo"].startswith("./assets/platforms/")
    assert by_id["kraken"]["readiness"] == "supported"
    assert by_id["kraken"]["logo"].startswith("./assets/platforms/")
    assert by_id["kraken"]["capabilities"]["live_ticks"] is True
    assert by_id["yahoo-finance"]["role"] == "public_chart"
    assert by_id["yahoo-finance"]["visible"] is True
    assert by_id["yahoo-finance"]["implemented"] is True
    assert by_id["yahoo-finance"]["capabilities"]["live_ticks"] is False
    assert by_id["deriv"]["asset_classes"]["R50"] == "Synthetic indices"
    assert by_id["kraken"]["asset_classes"]["BTCUSD"] == "Crypto"
    assert by_id["yahoo-finance"]["asset_classes"]["AAPL"] == "Stocks"
    assert statuses["deriv"]["status"] == "not_tested"
    assert statuses["kraken"]["status"] in {"not_tested", "unavailable"}
    assert statuses["kraken"]["capabilities"]["order_placement"] is False
    for provider_id in ("metatrader-5", "metatrader-4"):
        assert by_id[provider_id]["implemented"] is True
        assert by_id[provider_id]["role"] == "local_terminal"
        assert by_id[provider_id]["capabilities"]["live_ticks"] is False
        assert statuses[provider_id]["status"] == "unavailable"
        assert statuses[provider_id]["implemented"] is True
        assert "terminal" in statuses[provider_id]["detail"].lower()
    assert statuses["tradingview"]["status"] == "unavailable"
    assert not any(item["status"] == "connected" for item in payload["statuses"])

    for item in payload["providers"]:
        assert item["documentation"].startswith("https://")
        assert item["capabilities"]["order_placement"] is False
    for item in payload["statuses"]:
        assert item["capabilities"]["order_placement"] is False
        assert item["credentials"]
        assert item["cost"]
        assert item["implemented"] is False or item["provider_id"] in {
            "deriv",
            "kraken",
            "yahoo-finance",
            "metatrader-4",
            "metatrader-5",
        }


def test_deriv_status_maps_real_state_and_stream_metadata(monkeypatch):
    monkeypatch.setattr(
        provider_registry.deriv_client, "status_snapshot", lambda: deriv_status("connected")
    )
    response = client.get("/api/providers/deriv")
    assert response.status_code == 200

    payload = response.json()
    assert payload["status"] == "connected"
    assert payload["provider"] == DERIV_PROVIDER
    assert payload["implemented"] is True
    assert payload["last_success_at"] == "2026-11-29T12:00:00Z"
    assert payload["data_freshness_seconds"] is not None
    assert payload["capabilities"]["historical_candles"] is True
    assert payload["capabilities"]["live_ticks"] is True
    assert payload["capabilities"]["order_placement"] is False
    assert "Crypto/CFD" in payload["markets"]
    assert payload["streaming"]["supported"] is True
    assert payload["streaming"]["enabled_in_charts"] is True


def test_kraken_status_maps_real_state_and_stream_metadata(monkeypatch):
    monkeypatch.setattr(
        provider_registry.kraken_client,
        "status_snapshot",
        lambda: kraken_status("connected"),
    )
    monkeypatch.setattr(
        provider_registry.kraken_client,
        "describe_live_stream",
        lambda: {
            "supported": True,
            "enabled_in_charts": True,
            "authentication_required": False,
            "status": "live",
            "active": True,
            "connections": 1,
        },
    )
    response = client.get("/api/providers/kraken")
    assert response.status_code == 200

    payload = response.json()
    assert payload["status"] == "connected"
    assert payload["provider"] == KRAKEN_PROVIDER
    assert payload["implemented"] is True
    assert payload["last_symbol"] == "BTCUSD"
    assert payload["last_candle_count"] == 720
    assert payload["success_count"] == 1
    assert payload["data_freshness_seconds"] is not None
    assert payload["connection_type"] == "public_https"
    assert payload["capabilities"]["historical_candles"] is True
    assert payload["capabilities"]["live_ticks"] is True
    assert payload["capabilities"]["order_placement"] is False
    assert "Crypto" in payload["markets"]
    assert "1wk" in payload["timeframes"]
    assert "1mo" not in payload["timeframes"]
    assert payload["streaming"]["enabled_in_charts"] is True
    assert payload["streaming"]["authentication_required"] is False
    assert payload["streaming"]["connections"] == 1
    assert payload["credentials"].startswith("None")


def test_generic_test_endpoint_makes_only_a_real_deriv_check(monkeypatch):
    calls: list[str] = []

    def fake_probe() -> dict:
        calls.append("probe")
        deriv_client.record_success("R_50", 10)
        return deriv_client.status_snapshot()

    monkeypatch.setattr(provider_registry.deriv_client, "probe_connection", fake_probe)
    response = client.post("/api/providers/deriv/test")

    assert calls == ["probe"]
    assert response.status_code == 200
    assert response.json()["status"] == "connected"
    assert response.json()["last_success_at"]


def test_generic_test_endpoint_makes_only_a_real_kraken_check(monkeypatch):
    calls: list[str] = []

    def fake_probe() -> dict:
        calls.append("probe")
        kraken_client.record_success("BTCUSD", 720)
        return kraken_client.status_snapshot()

    monkeypatch.setattr(provider_registry.kraken_client, "probe_connection", fake_probe)
    response = client.post("/api/providers/kraken/test")

    assert calls == ["probe"]
    assert response.status_code == 200
    assert response.json()["status"] == "connected"
    assert response.json()["last_success_at"]
    assert response.json()["last_symbol"] == "BTCUSD"


def test_planned_provider_test_never_makes_an_external_request(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("planned providers must not make provider requests")

    monkeypatch.setattr(provider_registry, "get_ohlcv", forbidden)
    monkeypatch.setattr(provider_registry.market_data, "_fetch_yahoo", forbidden)

    response = client.post("/api/providers/ctrader/test")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "requires_credentials"
    assert payload["implemented"] is False
    assert payload["last_success_at"] is None
    assert payload["streaming"]["enabled"] is False


def test_unknown_provider_returns_404():
    assert client.get("/api/providers/not-a-provider").status_code == 404
    assert client.post("/api/providers/not-a-provider/test").status_code == 404


def test_deriv_snapshot_rejects_unsupported_symbol_without_substitution(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("no fetch may occur for an unsupported symbol")

    monkeypatch.setattr(provider_registry, "get_ohlcv", forbidden)
    with pytest.raises(Exception, match="curated symbols"):
        provider_registry.get_snapshot("deriv", "AAPL", "1d", "1mo")


def test_kraken_snapshot_rejects_unsupported_symbol_without_substitution(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("no fetch may occur for an unsupported symbol")

    monkeypatch.setattr(provider_registry, "get_ohlcv", forbidden)
    with pytest.raises(Exception, match="curated symbols"):
        provider_registry.get_snapshot("kraken", "AAPL", "1d", "1mo")


def test_kraken_snapshot_uses_common_normalised_envelope(monkeypatch):
    candles = frame()
    calls: list[tuple] = []

    def fake_get(symbol, interval, range_, **kwargs):
        calls.append((symbol, interval, range_, kwargs.get("provider")))
        return market_data.MarketData(
            frame=candles,
            source="live",
            provider=KRAKEN_PROVIDER,
            symbol=symbol,
            provider_symbol="BTC/USD",
            note="Public market data from Kraken public market data.",
            fetched_at=datetime.now(timezone.utc),
            completeness_known=True,
        )

    monkeypatch.setattr(provider_registry, "get_ohlcv", fake_get)
    snapshot = provider_registry.get_snapshot("kraken", "BTCUSD", "1d", "1mo")

    assert calls == [("BTCUSD", "1d", "1mo", "kraken")]
    assert snapshot.symbol == "BTCUSD"
    assert snapshot.provider == KRAKEN_PROVIDER
    assert snapshot.frame.equals(candles)
    assert snapshot.fetched_at is not None
    assert snapshot.data_mode == "historical_snapshot"
    assert snapshot.connection_type == "public_https"


def test_yahoo_snapshot_uses_common_normalised_envelope(monkeypatch):
    candles = frame()
    monkeypatch.setattr(
        provider_registry.market_data,
        "_load_yahoo_chain",
        lambda *_args, **_kwargs: market_data._ProviderFrame(
            frame=candles,
            provider=YAHOO_PROVIDER,
            status="ok",
            error=None,
            note="Public market data from Yahoo Finance; values may be delayed.",
            completeness_known=True,
        ),
    )

    snapshot = provider_registry.get_snapshot("yahoo-finance", "AAPL", "1d", "1mo")
    assert snapshot.symbol == "AAPL"
    assert snapshot.provider == YAHOO_PROVIDER
    assert snapshot.frame.equals(candles)
    assert snapshot.fetched_at is not None
    assert snapshot.data_mode == "historical_snapshot"
    assert snapshot.connection_type == "public_https"


def test_live_tick_validation_deduplication_and_freshness(monkeypatch):
    monkeypatch.setattr(deriv_client, "_pace_requests", lambda: None)
    epoch = int(time.time())
    transport = FakeTransport(
        [
            tick_message("R_50", epoch, 100.0),
            tick_message("R_50", epoch, 100.0),
            tick_message("OTHER", epoch, 99.0),
            tick_message("R_50", epoch, 101.0),
        ]
    )
    stream = deriv_client.DerivTickStream("R_50", transport_factory=lambda: transport)
    stream.open()

    assert transport.connected is True
    assert transport.sent == [{"ticks": "R_50", "subscribe": 1}]

    first = stream.read_tick()
    second = stream.read_tick()
    assert first.quote == 100.0
    assert first.bid == 99.9 and first.ask == 100.1
    assert second.quote == 101.0
    assert second.epoch == epoch
    assert second.symbol == "R_50"
    assert second.received_at.endswith("Z")
    stream.close()
    assert transport.closed == 1


def test_deriv_tick_stream_closes_transport_when_subscription_open_fails(monkeypatch):
    monkeypatch.setattr(deriv_client, "_pace_requests", lambda: None)

    class FailedSubscription(FakeTransport):
        def send_json(self, payload: dict) -> None:
            super().send_json(payload)
            raise RuntimeError("subscription failed")

    transport = FailedSubscription([])
    stream = deriv_client.DerivTickStream(
        "R_50", transport_factory=lambda: transport
    )
    with pytest.raises(RuntimeError, match="subscription failed"):
        stream.open()

    assert transport.closed == 1
    assert stream._transport is None


def test_live_tick_rejects_stale_and_malformed_data(monkeypatch):
    monkeypatch.setattr(deriv_client, "_pace_requests", lambda: None)

    stale = deriv_client.DerivTickStream(
        "R_50", stale_after=10, transport_factory=lambda: FakeTransport([tick_message("R_50", 1, 100.0)])
    ).open()
    with pytest.raises(deriv_client.DerivError, match="stale"):
        stale.read_tick()

    malformed = deriv_client.DerivTickStream(
        "R_50", transport_factory=lambda: FakeTransport(["not-json"])
    ).open()
    with pytest.raises(deriv_client.DerivError, match="parsed"):
        malformed.read_tick()


def test_live_tick_reconnect_keeps_deduplication_window(monkeypatch):
    monkeypatch.setattr(deriv_client, "_pace_requests", lambda: None)
    epoch = int(time.time())
    first = FakeTransport([tick_message("R_50", epoch, 100.0)])
    second = FakeTransport(
        [tick_message("R_50", epoch, 100.0), tick_message("R_50", epoch, 101.0)]
    )
    transports = iter([first, second])
    stream = deriv_client.DerivTickStream("R_50", transport_factory=lambda: next(transports))

    stream.open()
    assert stream.read_tick().quote == 100.0
    stream.reconnect()
    assert first.closed == 1
    assert stream.read_tick().quote == 101.0
    stream.close()


def test_live_stream_description_enables_chart_updates():
    description = deriv_client.describe_live_stream()
    assert description["supported"] is True
    assert description["mechanism"] == "public_websocket"
    assert description["authentication_required"] is False
    assert description["enabled_in_charts"] is True
    assert "1m" in description["intervals"]
    assert "1d" in description["intervals"]
    assert "1wk" not in description["intervals"]
    assert "current candle" in description["note"]


def test_market_data_provenance_is_exposed(monkeypatch):
    market_data._market_cache.clear()
    candles = frame()
    monkeypatch.setattr(market_data, "_fetch_yahoo", lambda *_args, **_kwargs: candles)

    data = market_data.get_ohlcv("PROVTEST", "1d", "1mo", allow_demo=False)
    assert data.provider == YAHOO_PROVIDER
    assert data.fetched_at is not None
    assert data.fetched_at_iso.endswith("Z")
    assert data.freshness_seconds is not None
    assert data.freshness_seconds >= 0
    assert data.data_mode == "historical_snapshot"
    assert data.connection_type == "public_https"

    response = client.get("/api/market/data?symbol=PROVTEST&interval=1d&range=1mo")
    assert response.status_code == 200
    payload = response.json()
    assert payload["fetched_at"].endswith("Z")
    assert payload["freshness_seconds"] is not None
    assert payload["data_mode"] == "historical_snapshot"
    market_data._market_cache.clear()


def test_demo_fallback_provenance_is_labelled_and_safe(monkeypatch):
    market_data._market_cache.clear()

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("provider token=secret-value")

    monkeypatch.setattr(market_data, "_fetch_yahoo", unavailable)
    data = market_data.get_ohlcv("DEMOProv", "1d", "1mo", allow_demo=True)

    assert data.provider == DEMO_PROVIDER
    assert data.source == "demo"
    assert data.provider_status == "fallback"
    assert data.data_mode == "demo"
    assert data.connection_type == "local_simulation"
    assert data.fetched_at is not None
    assert "secret-value" not in data.note
    market_data._market_cache.clear()


def test_provider_registry_publishes_live_market_defaults(monkeypatch):
    _patch_terminal_clients(monkeypatch)
    directory = provider_registry.get_directory()
    descriptors = {item["id"]: item for item in directory["providers"]}
    statuses = {item["provider_id"]: item for item in directory["statuses"]}

    deriv = descriptors["deriv"]
    assert deriv["implemented"] is True
    assert deriv["default_symbol"] == "R50"
    assert deriv["default_native_symbol"] == "R_50"
    assert deriv["default_interval"] == "1m"
    assert deriv["supported_symbols"]["R50"] == "R_50"
    assert "1m" in deriv["live_intervals"]

    kraken = descriptors["kraken"]
    assert kraken["implemented"] is True
    assert kraken["default_symbol"] == "BTCUSD"
    assert kraken["default_native_symbol"] == "BTC/USD"
    assert kraken["default_interval"] == "1m"
    assert kraken["supported_symbols"]["BTCUSD"] == "BTC/USD"
    assert "1m" in kraken["live_intervals"]

    # Statuses expose the same registry facts so one endpoint can drive both
    # the provider cards and the chart's provider switching.
    assert statuses["deriv"]["supported_symbols"] == deriv["supported_symbols"]
    assert statuses["kraken"]["default_native_symbol"] == "BTC/USD"
    assert statuses["kraken"]["live_intervals"] == kraken["live_intervals"]

    # MT4/MT5 are implemented adapters, but with no local terminal they must
    # honestly publish no discovered symbols and no default instrument.
    for provider_id in ("metatrader-4", "metatrader-5"):
        assert descriptors[provider_id]["implemented"] is True
        assert statuses[provider_id]["implemented"] is True
        assert descriptors[provider_id]["role"] == "local_terminal"
        assert descriptors[provider_id]["default_symbol"] is None
        assert descriptors[provider_id]["supported_symbols"] == {}
        assert statuses[provider_id]["status"] == "unavailable"
        assert "terminal" in statuses[provider_id]["detail"].lower()


def test_registry_resolves_display_and_native_symbols_without_substitution():
    assert provider_registry.resolve_market_symbol("deriv", "R50") == {
        "symbol": "R50",
        "native_symbol": "R_50",
    }
    assert provider_registry.resolve_market_symbol("deriv", "r_50") == {
        "symbol": "R50",
        "native_symbol": "R_50",
    }
    assert provider_registry.resolve_market_symbol("kraken", "BTCUSD") == {
        "symbol": "BTCUSD",
        "native_symbol": "BTC/USD",
    }
    assert provider_registry.resolve_market_symbol("kraken", "btc/usd") == {
        "symbol": "BTCUSD",
        "native_symbol": "BTC/USD",
    }
    assert provider_registry.resolve_market_symbol("kraken", "LINKUSD") == {
        "symbol": "LINKUSD",
        "native_symbol": "LINK/USD",
    }

    assert provider_registry.resolve_market_symbol("deriv", "BTCUSD")["native_symbol"] == "cryBTCUSD"
    assert provider_registry.resolve_market_symbol("deriv", "AAPL") is None
    assert provider_registry.resolve_market_symbol("kraken", "AAPL") is None
    assert provider_registry.resolve_market_symbol("metatrader-5", "R50") is None
    assert provider_registry.resolve_market_symbol("not-a-provider", "R50") is None


def test_market_endpoint_rejects_symbol_unsupported_by_selected_provider():
    market_data._market_cache.clear()
    response = client.get(
        "/api/market/data?symbol=AAPL&interval=1m&range=1d&provider=kraken"
    )
    assert response.status_code == 400
    assert "curated symbols" in response.json()["detail"]
    assert "AAPL" not in response.json().get("symbol", "")
    market_data._market_cache.clear()
