"""Phase 4 tests for the read-only browser live-tick relay."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient

from app.api import live as live_api
from app.data import deriv_client
from app.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def reset_live_state():
    with deriv_client._live_lock:
        deriv_client._live_state.update(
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
    with deriv_client._live_lock:
        deriv_client._live_state.update(
            {
                "connections": 0,
                "last_tick_epoch": None,
                "last_tick_at": None,
                "last_symbol": None,
                "last_quote": None,
                "last_error": None,
            }
        )


def tick(epoch: int, quote: float, symbol: str = "R_50") -> deriv_client.LiveTick:
    return deriv_client.LiveTick(
        symbol=symbol,
        epoch=epoch,
        quote=quote,
        bid=quote - 0.1,
        ask=quote + 0.1,
        received_at=deriv_client._timestamp(),
    )


def test_tick_frame_forwards_optional_trade_volume():
    raw = SimpleNamespace(
        epoch=int(time.time()),
        quote=10.0,
        bid=None,
        ask=None,
        received_at="2026-12-01T12:00:00Z",
        trade_id=7,
        volume=0.0017339,
    )
    frame = live_api.tick_frame(
        raw,
        symbol="BTCUSD",
        provider_symbol="BTC/USD",
        interval="1m",
        provider_name="Kraken public market data",
    )
    assert frame["trade_id"] == 7
    assert frame["volume"] == 0.0017339

    plain = tick(int(time.time()), 10.0)
    plain_frame = live_api.tick_frame(
        plain, symbol="R50", provider_symbol="R_50", interval="1m"
    )
    assert "trade_id" not in plain_frame
    assert "volume" not in plain_frame


class FakeStream:
    def __init__(self, symbol: str, *, timeout=None, stale_after=None) -> None:
        self.symbol = symbol
        self.timeout = timeout
        self.stale_after = stale_after
        self.opened = False
        self.closed = False
        self.reads = 0

    def open(self):
        self.opened = True
        return self

    def close(self) -> None:
        self.closed = True

    def read_tick(self) -> deriv_client.LiveTick:
        raise deriv_client.DerivError("Provider connection closed.")


class ScriptedStream(FakeStream):
    def __init__(self, *args, ticks=None, error=None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.ticks = list(ticks or [])
        self.error = error or deriv_client.DerivError("Provider connection closed.")

    def read_tick(self) -> deriv_client.LiveTick:
        if self.reads >= len(self.ticks):
            raise self.error
        result = self.ticks[self.reads]
        self.reads += 1
        return result


class BlockingStream(FakeStream):
    def __init__(self, *args, first_tick=None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.first_tick = first_tick
        self.released = threading.Event()

    def read_tick(self) -> deriv_client.LiveTick:
        if self.reads == 0 and self.first_tick is not None:
            self.reads += 1
            return self.first_tick
        self.released.wait(2)
        raise deriv_client.DerivError("Provider connection closed.")

    def close(self) -> None:
        super().close()
        self.released.set()


def receive_until_status(websocket, status: str, limit: int = 12) -> list[dict]:
    frames: list[dict] = []
    for _ in range(limit):
        frame = websocket.receive_json()
        frames.append(frame)
        if frame.get("type") == "status" and frame.get("status") == status:
            return frames
    raise AssertionError(f"No {status!r} status frame received: {frames}")


def test_resolve_symbols_accepts_only_curated_deriv_codes():
    assert live_api.resolve_symbols("R50") == ("R50", "R_50")
    assert live_api.resolve_symbols("r50") == ("R50", "R_50")
    assert live_api.resolve_symbols("R_100") == ("R100", "R_100")
    assert live_api.resolve_symbols("AAPL") is None
    assert live_api.resolve_symbols("") is None


def test_invalid_live_params_send_unavailable_and_close_1008():
    for query in ("AAPL&interval=1m", "R50&interval=1wk"):
        with client.websocket_connect(f"/api/live/ticks?symbol={query}") as websocket:
            frame = websocket.receive_json()
            assert frame["type"] == "status"
            assert frame["status"] == "unavailable"
            assert frame["provider"] == "Deriv public market data"
            assert "curated Deriv symbols" in frame["message"]
            with pytest.raises(WebSocketDisconnect) as error:
                websocket.receive_json()
            assert error.value.code == 1008


def test_live_relay_recovers_after_repeated_errors_and_filters_duplicate_ticks(monkeypatch):
    epoch = int(time.time())
    first = tick(epoch, 10.0)
    duplicate = tick(epoch, 10.0)
    older = tick(epoch - 60, 9.0)
    newer = tick(epoch + 60, 11.0)
    streams: list[FakeStream] = []

    def factory(symbol, **kwargs):
        attempt = len(streams)
        if attempt == 0:
            ticks, error = [first, duplicate, older, newer], deriv_client.DerivError(
                "Live data is stale."
            )
        elif attempt == 1:
            ticks, error = [], deriv_client.DerivError("Provider network error.")
        else:
            stream = BlockingStream(
                symbol, first_tick=tick(epoch + 120, 12.0), **kwargs
            )
            streams.append(stream)
            return stream
        stream = ScriptedStream(symbol, ticks=ticks, error=error, **kwargs)
        streams.append(stream)
        return stream

    monkeypatch.setattr(live_api.deriv_client, "DerivTickStream", factory)
    monkeypatch.setattr(live_api, "RECONNECT_DELAYS", (0,))

    with client.websocket_connect("/api/live/ticks?symbol=R50&interval=1m") as websocket:
        frames = []
        while True:
            frame = websocket.receive_json()
            frames.append(frame)
            if frame.get("type") == "tick" and frame.get("quote") == 12.0:
                break

    status_frames = [frame for frame in frames if frame["type"] == "status"]
    tick_frames = [frame for frame in frames if frame["type"] == "tick"]

    assert [frame["status"] for frame in status_frames] == [
        "connecting",
        "live",
        "reconnecting",
        "reconnecting",
        "reconnecting",
        "reconnecting",
        "live",
    ]
    assert all(frame["provider"] == "Deriv public market data" for frame in frames)
    assert all(frame["data_mode"] == "live_tick" for frame in frames)
    assert all(frame["symbol"] == "R50" for frame in frames)
    assert all(frame["provider_symbol"] == "R_50" for frame in frames)
    assert all(frame["interval"] == "1m" for frame in frames)
    assert [frame["quote"] for frame in tick_frames] == [10.0, 11.0, 12.0]

    state = deriv_client.live_stream_status()
    assert state["connections"] == 0
    assert state["last_quote"] == 12.0
    assert state["last_error"] is None
    assert len(streams) == 3
    assert all(stream.opened and stream.closed for stream in streams)
    assert all(stream.timeout >= stream.stale_after for stream in streams)


def test_live_relay_recovers_after_deriv_timeout_with_fresh_tick(monkeypatch):
    """A Deriv connect/read timeout must trigger reconnect, then live recovery."""
    epoch = int(time.time())
    recovered = tick(epoch + 120, 12.0)
    streams: list[FakeStream] = []

    def factory(symbol, **kwargs):
        attempt = len(streams)
        if attempt == 0:
            stream = ScriptedStream(
                symbol,
                ticks=[],
                error=deriv_client.DerivError("Provider request timed out."),
                **kwargs,
            )
        else:
            stream = BlockingStream(symbol, first_tick=recovered, **kwargs)
        streams.append(stream)
        return stream

    monkeypatch.setattr(live_api.deriv_client, "DerivTickStream", factory)
    monkeypatch.setattr(live_api, "RECONNECT_DELAYS", (0,))

    with client.websocket_connect("/api/live/ticks?symbol=R50&interval=1m") as websocket:
        frames = []
        while True:
            frame = websocket.receive_json()
            frames.append(frame)
            if frame.get("type") == "tick" and frame["quote"] == 12.0:
                break

    statuses = [frame["status"] for frame in frames if frame["type"] == "status"]
    assert statuses[0] == "connecting"
    assert statuses[1] == "reconnecting"
    assert statuses[-1] == "live"
    tick_frames = [frame for frame in frames if frame["type"] == "tick"]
    assert [frame["quote"] for frame in tick_frames] == [12.0]
    assert deriv_client.live_stream_status()["last_quote"] == 12.0


def test_live_relay_closes_provider_stream_when_browser_disconnects(monkeypatch):
    first = tick(int(time.time()), 42.0)
    created: list[FakeStream] = []

    def factory(symbol, **kwargs):
        stream = BlockingStream(symbol, first_tick=first, **kwargs)
        created.append(stream)
        return stream

    monkeypatch.setattr(live_api.deriv_client, "DerivTickStream", factory)

    with client.websocket_connect("/api/live/ticks?symbol=R50&interval=5m") as websocket:
        frames = []
        while len([frame for frame in frames if frame["type"] == "tick"]) < 1:
            frames.append(websocket.receive_json())

    assert created and created[0].closed
    assert deriv_client.live_stream_status()["connections"] == 0


def test_live_stream_state_reports_inactive_connecting_live_and_stale():
    now = int(time.time())
    with deriv_client._live_lock:
        deriv_client._live_state.update(
            {"connections": 0, "last_tick_epoch": None, "last_error": None}
        )
    assert deriv_client.live_stream_status()["status"] == "inactive"

    with deriv_client._live_lock:
        deriv_client._live_state["connections"] = 1
    assert deriv_client.live_stream_status()["status"] == "connecting"

    deriv_client.record_live_tick(tick(now, 123.5))
    active = deriv_client.live_stream_status()
    assert active["active"] is True
    assert active["status"] == "live"
    assert active["last_quote"] == 123.5

    with deriv_client._live_lock:
        deriv_client._live_state["last_tick_epoch"] = (
            now - deriv_client.LIVE_STALE_AFTER_SECONDS - 1
        )
    stale = deriv_client.live_stream_status()
    assert stale["active"] is False
    assert stale["status"] == "stale"

    deriv_client.record_live_close()
    with deriv_client._live_lock:
        deriv_client._live_state["last_tick_epoch"] = None
    deriv_client.record_live_error(deriv_client.DerivError("Provider network error."))
    failed = deriv_client.live_stream_status()
    assert failed["status"] == "error"
    assert failed["last_error"] == "Provider network error."

    deriv_client.record_live_open("R_50")
    deriv_client.record_live_tick(tick(now, 123.6))
    recovered = deriv_client.live_stream_status()
    assert recovered["status"] == "live"
    assert recovered["last_error"] is None
