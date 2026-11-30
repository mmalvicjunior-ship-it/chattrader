"""Phase 5 tests for the read-only Kraken public market-data adapter."""

from __future__ import annotations

import json
import socket
import threading
import time
from datetime import datetime, timezone

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient

from app.api import live as live_api
from app.data import KRAKEN_PROVIDER, MarketDataError, kraken_client, market_data
from app.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def reset_kraken_state():
    market_data._market_cache.clear()
    market_data._cache_inflight.clear()
    with kraken_client._status_lock:
        kraken_client._status.update(
            {
                "last_success_at": None,
                "last_error": None,
                "last_symbol": None,
                "last_candle_count": 0,
                "success_count": 0,
            }
        )
    with kraken_client._live_lock:
        kraken_client._live_state.update(
            {
                "connections": 0,
                "last_tick_epoch": None,
                "last_tick_at": None,
                "last_symbol": None,
                "last_quote": None,
                "last_error": None,
            }
        )
    yield
    market_data._market_cache.clear()
    market_data._cache_inflight.clear()
    with kraken_client._status_lock:
        kraken_client._status.update(
            {
                "last_success_at": None,
                "last_error": None,
                "last_symbol": None,
                "last_candle_count": 0,
                "success_count": 0,
            }
        )
    with kraken_client._live_lock:
        kraken_client._live_state.update(
            {
                "connections": 0,
                "last_tick_epoch": None,
                "last_tick_at": None,
                "last_symbol": None,
                "last_quote": None,
                "last_error": None,
            }
        )


def ohlc_row(
    epoch: int,
    open_: float = 100.0,
    high: float = 102.0,
    low: float = 99.0,
    close: float = 101.0,
    volume: float = 12.5,
) -> list:
    return [epoch, open_, high, low, close, 101.0, volume, 42]


def daily_rows(count: int = 5) -> list[list]:
    start = 1_760_000_000
    return [ohlc_row(start + index * 86_400, 100.0 + index, 102.0 + index, 99.0 + index, 101.0 + index) for index in range(count)]


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self.payload = payload

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> bool:
        return False


def install_rest(monkeypatch, payload: dict, calls: list | None = None) -> None:
    def fake_urlopen(request, timeout=None):
        if calls is not None:
            calls.append((request.full_url, timeout))
        return FakeResponse(payload)

    monkeypatch.setattr(kraken_client.urllib.request, "urlopen", fake_urlopen)


def ack(symbol: str = "BTC/USD", success: bool = True) -> str:
    return json.dumps(
        {
            "channel": "trade",
            "method": "subscribe",
            "result": {"channel": "trade", "snapshot": False, "symbol": symbol},
            "success": success,
        }
    )


def trade(price: float, epoch: int, trade_id: int | None, symbol: str = "BTC/USD") -> str:
    timestamp = datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")
    return json.dumps(
        {
            "channel": "trade",
            "type": "update",
            "data": [
                {
                    "symbol": symbol,
                    "price": str(price),
                    "timestamp": timestamp,
                    "trade_id": trade_id,
                    "seq": trade_id or 1,
                }
            ],
        }
    )


class FakeTransport:
    def __init__(self, messages: list[str]) -> None:
        self.messages = list(messages)
        self.sent: list[dict] = []
        self.closed = 0
        self.connected = False

    def connect(self) -> None:
        self.connected = True

    def send_json(self, payload: dict) -> None:
        self.sent.append(payload)

    def receive_text(self) -> str:
        if not self.messages:
            raise socket.timeout("script exhausted")
        return self.messages.pop(0)

    def close(self) -> None:
        self.closed += 1


def test_kraken_rest_request_maps_btc_and_normalises_candles(monkeypatch):
    calls: list[tuple] = []
    install_rest(
        monkeypatch,
        {"error": [], "result": {"BTC/USD": daily_rows(), "last": "recent"}},
        calls,
    )

    result = kraken_client.request_candles("btcusd", "1d", "1mo")

    assert len(calls) == 1
    assert "pair=XBTUSD" in calls[0][0]
    assert "interval=1440" in calls[0][0]
    assert "assetVersion=1" in calls[0][0]
    assert "api.kraken.com" in calls[0][0]
    assert list(result.frame.columns) == ["open", "high", "low", "close", "volume"]
    assert result.frame.index.is_monotonic_increasing
    assert not result.frame.index.has_duplicates
    assert (result.frame["volume"] > 0).all()
    assert result.requested_count >= len(result.frame)
    assert "not-yet-committed" in result.history_note
    assert kraken_client.status_snapshot()["status"] == "connected"
    assert kraken_client.status_snapshot()["last_symbol"] == "BTCUSD"


def test_kraken_rest_maps_other_curated_pairs_without_auth(monkeypatch):
    calls: list[tuple] = []
    install_rest(
        monkeypatch,
        {"error": [], "result": {"ETH/USD": daily_rows(3), "last": "recent"}},
        calls,
    )

    result = kraken_client.request_candles("ETHUSD", "1d", "5d")

    assert "pair=ETHUSD" in calls[0][0]
    assert result.received_count == 3
    assert "assetVersion=1" in calls[0][0]


@pytest.mark.parametrize(
    "rows",
    [
        [ohlc_row(1, high=9)],
        [ohlc_row(1, low=103)],
        [ohlc_row(1, close="bad")],
        [ohlc_row(1), ohlc_row(1)],
        [],
    ],
)
def test_kraken_rejects_invalid_candle_rows(rows):
    with pytest.raises(kraken_client.KrakenError, match="candle|timestamp"):
        kraken_client.candles_to_frame(rows)


def test_kraken_rest_rejects_provider_error_and_mismatched_symbol(monkeypatch):
    install_rest(monkeypatch, {"error": ["EGeneral:Invalid arguments"], "result": {}})
    with pytest.raises(kraken_client.KrakenError, match="does not recognise"):
        kraken_client.request_candles("BTCUSD", "1d", "1d")

    install_rest(
        monkeypatch,
        {
            "error": [],
            "result": {"XBT/USD": daily_rows(2), "ETH/USD": daily_rows(2)},
        },
    )
    with pytest.raises(kraken_client.KrakenError, match="did not match"):
        kraken_client.request_candles("BTCUSD", "1d", "1d")


def test_kraken_rejects_unsupported_symbol_and_interval_without_a_request(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("no request may be made for unsupported inputs")

    monkeypatch.setattr(kraken_client.urllib.request, "urlopen", forbidden)

    with pytest.raises(kraken_client.KrakenError, match="symbol"):
        kraken_client.request_candles("AAPL", "1d", "1d")
    with pytest.raises(kraken_client.KrakenError, match="timeframe"):
        kraken_client.request_candles("BTCUSD", "1mo", "1d")


def test_kraken_status_never_claims_success_without_a_real_request(monkeypatch):
    initial = kraken_client.status_snapshot()
    assert initial["status"] == "not_tested"
    assert "connected" not in initial["detail"].lower()
    assert initial["authentication_required"] is False

    def timeout(*_args, **_kwargs):
        raise socket.timeout("simulated outage")

    monkeypatch.setattr(kraken_client, "request_candles", timeout)
    failed = kraken_client.probe_connection()
    assert failed["status"] == "unavailable"
    assert failed["last_success_at"] is None
    assert failed["last_error"] == "Provider request timed out."
    assert "connected" not in failed["detail"].lower()


def test_kraken_probe_records_a_real_successful_request(monkeypatch):
    install_rest(
        monkeypatch,
        {"error": [], "result": {"BTC/USD": daily_rows(30), "last": "recent"}},
    )
    status = kraken_client.probe_connection()

    assert status["status"] == "connected"
    assert status["last_symbol"] == "BTCUSD"
    assert status["last_candle_count"] == 30
    assert status["success_count"] == 1


def test_kraken_stream_accepts_chattrader_and_native_pair_codes():
    display_stream = kraken_client.KrakenTickStream(
        "BTCUSD", timeout=1, transport_factory=lambda: FakeTransport([])
    )
    native_stream = kraken_client.KrakenTickStream(
        "BTC/USD", timeout=1, transport_factory=lambda: FakeTransport([])
    )
    assert (display_stream.symbol, display_stream.ws_symbol) == ("BTCUSD", "BTC/USD")
    assert (native_stream.symbol, native_stream.ws_symbol) == ("BTCUSD", "BTC/USD")
    with pytest.raises(kraken_client.KrakenError, match="symbol"):
        kraken_client.KrakenTickStream(
            "AAPL/USD", timeout=1, transport_factory=lambda: FakeTransport([])
        )


def test_kraken_stream_validates_ack_and_deduplicates_trades():
    transport = FakeTransport(
        [
            ack("ETH/USD"),  # wrong symbol is ignored in ack phase
            ack(),
            trade(100.0, int(time.time()), 7),
            trade(100.0, int(time.time()), 7),  # duplicate trade id
            trade(101.5, int(time.time()), 9),
        ]
    )
    stream = kraken_client.KrakenTickStream(
        "BTCUSD", timeout=1, stale_after=60, transport_factory=lambda: transport
    )

    assert stream.open() is stream
    assert transport.connected is True
    assert transport.sent[0]["method"] == "subscribe"
    assert transport.sent[0]["params"] == {
        "channel": "trade",
        "symbol": ["BTC/USD"],
        "snapshot": False,
    }

    first = stream.read_tick()
    second = stream.read_tick()
    assert first.trade_id == 7
    assert first.quote == 100.0
    assert first.symbol == "BTCUSD"
    assert first.bid is None and first.ask is None
    assert second.trade_id == 9
    assert second.quote == 101.5

    stream.close()
    assert transport.closed == 1


def test_kraken_stream_rejects_failed_subscription_and_bad_trades():
    rejected = FakeTransport([ack(success=False)])
    stream = kraken_client.KrakenTickStream(
        "BTCUSD", timeout=1, transport_factory=lambda: rejected
    )
    with pytest.raises(kraken_client.KrakenError, match="rejected"):
        stream.open()

    invalid = FakeTransport([ack(), trade(0.0, int(time.time()), 1)])
    stream = kraken_client.KrakenTickStream(
        "BTCUSD", timeout=1, transport_factory=lambda: invalid
    )
    stream.open()
    with pytest.raises(kraken_client.KrakenError, match="invalid"):
        stream.read_tick()

    stale = FakeTransport([ack(), trade(10.0, int(time.time()) - 120, 1)])
    stream = kraken_client.KrakenTickStream(
        "BTCUSD", timeout=1, stale_after=30, transport_factory=lambda: stale
    )
    stream.open()
    with pytest.raises(kraken_client.KrakenError, match="stale"):
        stream.read_tick()


def test_kraken_reconnect_keeps_the_deduplication_window():
    now = int(time.time())
    first = FakeTransport([ack(), trade(100.0, now, 7)])
    second = FakeTransport([ack(), trade(100.0, now, 7), trade(101.0, now, 8)])
    transports = [first, second]
    stream = kraken_client.KrakenTickStream(
        "BTCUSD", timeout=1, transport_factory=lambda: transports.pop(0)
    )

    stream.open()
    assert stream.read_tick().trade_id == 7
    stream.reconnect()
    assert stream.read_tick().trade_id == 8
    stream.close()
    assert first.closed == 1


def test_kraken_live_state_tracks_open_tick_stale_and_close(monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(kraken_client.time, "time", lambda: now)

    assert kraken_client.live_stream_status()["status"] == "inactive"
    kraken_client.record_live_open("BTC/USD")
    assert kraken_client.live_stream_status()["status"] == "connecting"
    assert kraken_client.live_stream_status()["last_tick_at"] is None
    assert kraken_client.describe_live_stream()["connections"] == 1

    tick = kraken_client.LiveTick(
        symbol="BTCUSD",
        epoch=now,
        quote=123.5,
        bid=None,
        ask=None,
        received_at=kraken_client._timestamp(),
        trade_id=1,
    )
    kraken_client.record_live_tick(tick)
    live = kraken_client.live_stream_status()
    assert live["active"] is True
    assert live["status"] == "live"
    assert live["last_quote"] == 123.5

    monkeypatch.setattr(
        kraken_client.time,
        "time",
        lambda: now + kraken_client.LIVE_STALE_AFTER_SECONDS + 1,
    )
    assert kraken_client.live_stream_status()["status"] == "stale"

    kraken_client.record_live_close()
    kraken_client.record_live_error(kraken_client.KrakenError("Provider network error."))
    failed = kraken_client.live_stream_status()
    assert failed["connections"] == 0
    assert failed["status"] == "error"
    assert failed["last_error"] == "Provider network error."


def test_explicit_kraken_selection_has_no_silent_fallback(monkeypatch):
    def fail(*_args, **_kwargs):
        raise kraken_client.KrakenError("Provider network error.")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("explicit Kraken selection must not substitute a provider")

    monkeypatch.setattr(market_data.kraken_client, "request_candles", fail)
    monkeypatch.setattr(market_data, "_fetch_yahoo", forbidden)
    monkeypatch.setattr(market_data.deriv_client, "request_candles", forbidden)

    with pytest.raises(MarketDataError, match="Kraken market data unavailable"):
        market_data.get_ohlcv("BTCUSD", "1d", "1d", provider="kraken")


def test_default_provider_remains_deriv_and_cache_keys_are_provider_specific(monkeypatch):
    calls: list[tuple] = []

    def fake_deriv(symbol, interval, range_, **_kwargs):
        calls.append((symbol, interval))
        return market_data.deriv_client.DerivCandleResult(
            frame=market_data.generate_demo_data("R50", interval, range_, count=40),
            requested_count=40,
            received_count=40,
        )

    monkeypatch.setattr(market_data.deriv_client, "request_candles", fake_deriv)

    assert market_data.normalize_provider(None) == "deriv"
    assert market_data.normalize_provider("") == "deriv"
    assert market_data.normalize_provider("KRAKEN") == "kraken"
    with pytest.raises(MarketDataError, match="Provider must be one of"):
        market_data.normalize_provider("binance")

    data = market_data.get_ohlcv("R50", "1d", "1d")
    assert calls == [("R_50", "1d")]
    assert data.provider == "Deriv public market data"


def test_market_and_analysis_endpoints_honour_explicit_kraken_provider(monkeypatch):
    rows = [
        ohlc_row(
            1_760_000_000 + index * 86_400,
            100.0 + index / 10,
            102.0 + index / 10,
            99.0 + index / 10,
            101.0 + index / 10,
        )
        for index in range(60)
    ]
    install_rest(monkeypatch, {"error": [], "result": {"BTC/USD": rows, "last": "recent"}})

    market = client.get(
        "/api/market/data?provider=kraken&symbol=BTCUSD&interval=1d&range=1mo"
    )
    assert market.status_code == 200
    payload = market.json()
    assert payload["provider"] == KRAKEN_PROVIDER
    assert payload["source"] == "live"
    assert payload["connection_type"] == "public_https"
    assert len(payload["candles"]) == 60

    analysis = client.get(
        "/api/analysis?provider=kraken&symbol=BTCUSD&interval=1d&range=1mo"
    )
    assert analysis.status_code == 200
    assert analysis.json()["provider"] == KRAKEN_PROVIDER

    rejected = client.get(
        "/api/market/data?provider=kraken&symbol=BTCUSD&interval=1mo&range=1mo"
    )
    assert rejected.status_code == 400
    assert "calendar-month" in rejected.json()["detail"]


class ScriptedStream:
    def __init__(self, ticks=(), error=None) -> None:
        self.ticks = list(ticks)
        self.error = error or kraken_client.KrakenError("Provider connection closed.")
        self.opened = False
        self.closed = False
        self.reads = 0

    def open(self):
        self.opened = True
        return self

    def close(self) -> None:
        self.closed = True

    def read_tick(self):
        if self.reads >= len(self.ticks):
            raise self.error
        tick = self.ticks[self.reads]
        self.reads += 1
        return tick


class BlockingStream(ScriptedStream):
    def __init__(self, first_tick) -> None:
        super().__init__([first_tick])
        self.released = threading.Event()

    def read_tick(self):
        if self.reads == 0:
            return super().read_tick()
        self.released.wait(2)
        raise kraken_client.KrakenError("Provider connection closed.")

    def close(self) -> None:
        super().close()
        self.released.set()


def kraken_tick(epoch: int, quote: float, trade_id: int) -> kraken_client.LiveTick:
    return kraken_client.LiveTick(
        symbol="BTCUSD",
        epoch=epoch,
        quote=quote,
        bid=None,
        ask=None,
        received_at=kraken_client._timestamp(),
        trade_id=trade_id,
    )


def receive_until_status(websocket, status: str, limit: int = 12) -> list[dict]:
    frames: list[dict] = []
    for _ in range(limit):
        frame = websocket.receive_json()
        frames.append(frame)
        if frame.get("type") == "status" and frame.get("status") == status:
            return frames
    raise AssertionError(f"No {status!r} status frame received: {frames}")


def test_kraken_live_socket_rejects_unsupported_inputs_honestly():
    with client.websocket_connect(
        "/api/live/ticks?provider=kraken&symbol=AAPL&interval=1m"
    ) as websocket:
        frame = websocket.receive_json()
        assert frame["status"] == "unavailable"
        assert frame["provider"] == KRAKEN_PROVIDER
        assert "curated Kraken crypto symbols" in frame["message"]
        assert "Deriv" not in frame["message"]
        with pytest.raises(WebSocketDisconnect) as error:
            websocket.receive_json()
        assert error.value.code == 1008

    with client.websocket_connect(
        "/api/live/ticks?provider=kraken&symbol=BTCUSD&interval=1wk"
    ) as websocket:
        frame = websocket.receive_json()
        assert frame["status"] == "unavailable"
        assert frame["provider"] == KRAKEN_PROVIDER
        with pytest.raises(WebSocketDisconnect):
            websocket.receive_json()


def test_kraken_live_relay_labels_frames_and_filters_duplicates(monkeypatch):
    epoch = int(time.time())
    first = kraken_tick(epoch, 100.0, 1)
    duplicate = kraken_tick(epoch, 100.0, 1)
    older = kraken_tick(epoch - 60, 99.0, 0)
    newer = kraken_tick(epoch + 60, 102.0, 2)
    streams: list[ScriptedStream] = []

    def factory(symbol, **kwargs):
        is_first = not streams
        stream = ScriptedStream(
            ticks=[first, duplicate, older, newer] if is_first else [],
            error=kraken_client.KrakenError("Live data is stale."),
        )
        streams.append(stream)
        return stream

    monkeypatch.setattr(live_api.kraken_client, "KrakenTickStream", factory)
    monkeypatch.setattr(live_api, "RECONNECT_DELAYS", (0,))

    with client.websocket_connect(
        "/api/live/ticks?provider=kraken&symbol=BTCUSD&interval=1m"
    ) as websocket:
        frames = receive_until_status(websocket, "unavailable")

    statuses = [frame for frame in frames if frame["type"] == "status"]
    ticks = [frame for frame in frames if frame["type"] == "tick"]

    assert [frame["status"] for frame in statuses] == [
        "connecting",
        "live",
        "reconnecting",
        "reconnecting",
        "unavailable",
    ]
    assert all(frame["provider"] == KRAKEN_PROVIDER for frame in frames)
    assert all(frame["data_mode"] == "live_tick" for frame in frames)
    assert all(frame["symbol"] == "BTCUSD" for frame in frames)
    assert all(frame["provider_symbol"] == "BTC/USD" for frame in frames)
    assert all(frame["interval"] == "1m" for frame in frames)
    assert [frame["quote"] for frame in ticks] == [100.0, 102.0]
    assert [frame["trade_id"] for frame in ticks] == [1, 2]
    assert len(streams) == 2
    assert all(stream.opened and stream.closed for stream in streams)
    assert kraken_client.live_stream_status()["connections"] == 0
    assert kraken_client.live_stream_status()["last_quote"] == 102.0
    assert kraken_client.live_stream_status()["last_error"] == "Live data is stale."


def test_kraken_live_relay_closes_stream_when_browser_disconnects(monkeypatch):
    created: list[ScriptedStream] = []

    def factory(symbol, **kwargs):
        stream = BlockingStream(kraken_tick(int(time.time()), 42.0, 3))
        created.append(stream)
        return stream

    monkeypatch.setattr(live_api.kraken_client, "KrakenTickStream", factory)

    with client.websocket_connect(
        "/api/live/ticks?provider=kraken&symbol=BTCUSD&interval=5m"
    ) as websocket:
        frames = []
        while not any(frame["type"] == "tick" for frame in frames):
            frames.append(websocket.receive_json())

    assert created and created[0].closed
    assert kraken_client.live_stream_status()["connections"] == 0


def test_provider_config_selects_only_the_requested_stream():
    from app.data import deriv_client

    assert live_api.provider_config(None)["stream"] is deriv_client.DerivTickStream
    assert live_api.provider_config("deriv")["stream"] is deriv_client.DerivTickStream
    assert live_api.provider_config("kraken")["stream"] is kraken_client.KrakenTickStream
    assert live_api.provider_config("binance")["stream"] is None
    assert live_api.provider_config("KRACKEN")["stream"] is None


def test_kraken_live_relay_never_opens_a_deriv_stream(monkeypatch):
    from app.data import deriv_client

    seen: list[tuple[str, str]] = []

    def kraken_factory(symbol, **_kwargs):
        seen.append(("kraken", symbol))
        return BlockingStream(kraken_tick(int(time.time()), 100.0, 1))

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Kraken selection must not open a Deriv stream")

    monkeypatch.setattr(live_api.kraken_client, "KrakenTickStream", kraken_factory)
    monkeypatch.setattr(live_api.deriv_client, "DerivTickStream", forbidden)

    with client.websocket_connect(
        "/api/live/ticks?provider=kraken&symbol=BTCUSD&interval=1m"
    ) as websocket:
        frames = []
        while not any(frame["type"] == "tick" for frame in frames):
            frames.append(websocket.receive_json())

    assert seen == [("kraken", "BTC/USD")]
    assert all(frame["provider"] == KRAKEN_PROVIDER for frame in frames)
    assert kraken_client.live_stream_status()["connections"] == 0
    assert deriv_client.live_stream_status()["connections"] == 0


def test_deriv_live_relay_never_opens_a_kraken_stream(monkeypatch):
    from app.data import deriv_client

    seen: list[tuple[str, str]] = []

    def deriv_factory(symbol, **_kwargs):
        seen.append(("deriv", symbol))
        tick = deriv_client.LiveTick(
            symbol=symbol,
            epoch=int(time.time()),
            quote=50.0,
            bid=49.9,
            ask=50.1,
            received_at=deriv_client._timestamp(),
        )
        return BlockingStream(tick)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Deriv selection must not open a Kraken stream")

    monkeypatch.setattr(live_api.deriv_client, "DerivTickStream", deriv_factory)
    monkeypatch.setattr(live_api.kraken_client, "KrakenTickStream", forbidden)

    with client.websocket_connect(
        "/api/live/ticks?provider=deriv&symbol=R50&interval=1m"
    ) as websocket:
        frames = []
        while not any(frame["type"] == "tick" for frame in frames):
            frames.append(websocket.receive_json())

    assert seen == [("deriv", "R_50")]
    assert all(frame["provider"] == "Deriv public market data" for frame in frames)
    assert deriv_client.live_stream_status()["connections"] == 0
    assert kraken_client.live_stream_status()["connections"] == 0
