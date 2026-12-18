"""Free, read-only Kraken public market-data client.

Official docs:
  * REST OHLC: https://docs.kraken.com/api/docs/rest-api/get-ohlc-data
  * v2 trades: https://docs.kraken.com/api/docs/websocket-v2/trade

This module uses only public, unauthenticated endpoints. It never sends an API
key, requests a token, reads an account, places an order, or transfers funds.
The WebSocket transport is the same minimal standard-library client used by the
Deriv adapter, so this integration adds no dependency.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import pandas as pd

from .deriv_client import DerivError, _MiniWebSocket

KRAKEN_PUBLIC_REST_URL = "https://api.kraken.com/0/public/OHLC"
KRAKEN_PUBLIC_WS_URL = "wss://ws.kraken.com/v2"
PROBE_SYMBOL = "BTCUSD"
PROBE_INTERVAL = "1d"
PROBE_RANGE = "1d"

SUPPORTED_INTERVALS = {
    "1m": 1,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "1h": 60,
    "4h": 240,
    "1d": 1440,
    # Kraken publishes a rolling 10080-minute candle, not a calendar week.
    "1wk": 10080,
}
# updateLiveCandle only buckets native provider intervals up to one day.
LIVE_TICK_INTERVALS = ("1m", "5m", "15m", "30m", "1h", "4h", "1d")

# Curated Chattrader symbols. BTC uses Kraken's legacy X prefix on REST while
# v2 WebSocket and assetVersion=1 REST responses use the display pair BTC/USD.
KRAKEN_REST_PAIRS: dict[str, str] = {
    "BTCUSD": "XBTUSD",
    "ETHUSD": "ETHUSD",
    "SOLUSD": "SOLUSD",
    "ADAUSD": "ADAUSD",
    "XRPUSD": "XRPUSD",
    "LTCUSD": "LTCUSD",
    "DOTUSD": "DOTUSD",
    "LINKUSD": "LINKUSD",
}
# Explicit v2 trade-channel pairs. The native names are provider metadata, not
# a substring of the Chattrader symbol (LINKUSD is LINK/USD, not LIN/USD).
KRAKEN_WS_SYMBOLS: dict[str, str] = {
    "BTCUSD": "BTC/USD",
    "ETHUSD": "ETH/USD",
    "SOLUSD": "SOL/USD",
    "ADAUSD": "ADA/USD",
    "XRPUSD": "XRP/USD",
    "LTCUSD": "LTC/USD",
    "DOTUSD": "DOT/USD",
    "LINKUSD": "LINK/USD",
}

def accepted_result_keys(symbol: str) -> tuple[str, ...]:
    """Provider response keys that are known to belong to one curated symbol.

    A response key must be matched explicitly. Accepting "whichever single
    non-'last' key came back" silently paired one asset's candles with a
    different symbol (and could mix USD and USDT price bases). The REST pair,
    its slash form and the v2 WebSocket/display pair are the only documented
    aliases for a curated Chattrader symbol.
    """
    normalized = (symbol or "").strip().upper()
    rest_pair = KRAKEN_REST_PAIRS.get(normalized, normalized)
    candidates = [
        KRAKEN_WS_SYMBOLS.get(normalized, ""),
        f"{rest_pair[:3]}/{rest_pair[3:]}" if "/" not in rest_pair else rest_pair,
        rest_pair,
    ]
    keys: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in keys:
            keys.append(candidate)
    return tuple(keys)


def resolve_result_key(symbol: str, result: dict[str, Any]) -> str:
    """Return the one response key that provably belongs to ``symbol``."""
    pairs = [key for key in result if key != "last"]
    if len(pairs) != 1:
        # No pair, or more than one: the response is not an unambiguous
        # answer to a single-symbol request.
        raise KrakenError("Provider response did not match the requested symbol.")
    key = pairs[0]
    if key in accepted_result_keys(symbol):
        return key
    raise KrakenError(
        "Provider response did not match the requested symbol "
        f"({key} is not a known alias for {symbol}). No substitute was used."
    )


RANGE_SECONDS = {
    "1d": 86_400,
    "5d": 432_000,
    "1mo": 2_592_000,
    "3mo": 7_776_000,
    "6mo": 15_552_000,
    "1y": 31_536_000,
    "2y": 63_072_000,
    "5y": 157_680_000,
}

MAX_CANDLES = 720
MIN_CANDLE_COUNT = 30
LIVE_STALE_AFTER_SECONDS = 30
MAX_SEEN_TRADES = 2000
MAX_REQUEST_ATTEMPTS = 2
REQUEST_RETRY_BACKOFF_SECONDS = 0.2
_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9]{3,10}$")

SUPPORTED_MARKETS = ["Crypto"]
SUPPORTED_TIMEFRAMES = list(SUPPORTED_INTERVALS)


class KrakenError(ValueError):
    """A short, non-sensitive public-data failure suitable for the UI."""


@dataclass(frozen=True)
class KrakenCandleResult:
    """Normalised candles plus honest request/receipt counts."""

    frame: pd.DataFrame
    requested_count: int
    received_count: int
    history_note: str


@dataclass(frozen=True)
class LiveTick:
    """One validated public trade from the documented v2 ``trade`` channel."""

    symbol: str
    epoch: int
    quote: float
    bid: float | None
    ask: float | None
    received_at: str
    trade_id: int | None = None
    volume: float | None = None


def _timeout() -> float:
    try:
        return max(2.0, float(os.getenv("MARKET_DATA_TIMEOUT_SECONDS", "10")))
    except ValueError:
        return 10.0


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def safe_error(error: BaseException) -> str:
    """Return a short public reason without URLs, keys, or provider internals."""
    if isinstance(error, KrakenError):
        return str(error)
    if isinstance(error, DerivError):
        return str(error)
    # HTTPError is a subclass of URLError/OSError, so it must be classified
    # before the generic network branch or 429/5xx responses are misreported.
    if isinstance(error, urllib.error.HTTPError):
        code = getattr(error, "code", None)
        if code == 429:
            return "Provider rate limit reached."
        if isinstance(code, int):
            return f"Provider HTTP error ({code})."
        return "Provider HTTP error."
    if isinstance(error, (socket.timeout, TimeoutError)):
        return "Provider request timed out."
    if isinstance(error, (OSError, ssl.SSLError, urllib.error.URLError)):
        return "Provider network error."
    if isinstance(error, (ValueError, TypeError, json.JSONDecodeError, KeyError)):
        return "Provider response could not be parsed."
    return "Provider request failed."


def _error_message(messages: Any) -> str:
    if isinstance(messages, str):
        text = messages
    elif isinstance(messages, (list, tuple)) and messages:
        text = " ".join(str(item) for item in messages)
    else:
        return "Provider rejected the request."
    lowered = text.lower()
    if "ratelimit" in lowered or "rate limit" in lowered or "limit" in lowered:
        return "Provider rate limit reached."
    if "invalid" in lowered or "not found" in lowered or "unknown" in lowered:
        return "Provider does not recognise that symbol."
    return "Provider rejected the request."


_status_lock = threading.Lock()
_status: dict[str, Any] = {
    "last_success_at": None,
    "last_error": None,
    "last_error_at": None,
    "last_symbol": None,
    "last_candle_count": 0,
    "success_count": 0,
}
_live_lock = threading.Lock()
_live_state: dict[str, Any] = {
    "connections": 0,
    "last_tick_epoch": None,
    "last_tick_at": None,
    "last_symbol": None,
    "last_quote": None,
    "last_error": None,
}


def record_success(symbol: str, candle_count: int) -> None:
    with _status_lock:
        _status["last_success_at"] = _timestamp()
        _status["last_error"] = None
        _status["last_error_at"] = None
        _status["last_symbol"] = symbol
        _status["last_candle_count"] = int(candle_count)
        _status["success_count"] += 1


def record_error(error: BaseException) -> None:
    with _status_lock:
        _status["last_error"] = safe_error(error)
        _status["last_error_at"] = _timestamp()


def record_live_open(symbol: str) -> None:
    """Record an active relay without claiming that a tick has arrived."""
    with _live_lock:
        _live_state["connections"] += 1
        _live_state["last_symbol"] = symbol


def record_live_tick(tick: LiveTick) -> None:
    with _live_lock:
        _live_state["last_tick_epoch"] = tick.epoch
        _live_state["last_tick_at"] = tick.received_at
        _live_state["last_symbol"] = tick.symbol
        _live_state["last_quote"] = tick.quote
        _live_state["last_error"] = None


def record_live_error(error: BaseException) -> None:
    with _live_lock:
        _live_state["last_error"] = safe_error(error)


def record_live_close() -> None:
    with _live_lock:
        _live_state["connections"] = max(0, _live_state["connections"] - 1)


def live_stream_status() -> dict[str, Any]:
    with _live_lock:
        state = dict(_live_state)
    age = None
    epoch = state["last_tick_epoch"]
    if isinstance(epoch, int):
        age = max(0.0, time.time() - epoch)
    if state["connections"] > 0 and age is not None and age <= LIVE_STALE_AFTER_SECONDS:
        status = "live"
    elif state["connections"] > 0 and age is not None:
        status = "stale"
    elif state["connections"] > 0:
        status = "connecting"
    elif state["last_error"]:
        status = "error"
    else:
        status = "inactive"
    return {
        "active": status == "live",
        "status": status,
        "connections": state["connections"],
        "last_tick_at": state["last_tick_at"],
        "last_symbol": state["last_symbol"],
        "last_quote": state["last_quote"],
        "last_error": state["last_error"],
        "stale_after_seconds": LIVE_STALE_AFTER_SECONDS,
    }


def status_snapshot() -> dict[str, Any]:
    """Return live connection metadata without implying an unverified success."""
    with _status_lock:
        snapshot = dict(_status)
    last_error_at = snapshot.get("last_error_at")
    error_after_success = bool(
        snapshot.get("last_success_at")
        and last_error_at
        and snapshot["last_success_at"] <= last_error_at
    )
    if snapshot["last_error"] and (
        error_after_success
        or (snapshot.get("last_success_at") and not last_error_at)
    ):
        state = "stale"
        detail = (
            f"Last successful update at {snapshot['last_success_at']}; the most "
            f"recent verification failed: {snapshot['last_error']}. "
            "No account or API key is used; this is a public read-only feed."
        )
    elif snapshot["last_error"]:
        state = "unavailable"
        detail = (
            f"Last verification failed: {snapshot['last_error']}. "
            "No account or API key is used; this is a public read-only feed."
        )
    elif snapshot["last_success_at"]:
        state = "connected"
        detail = (
            "Verified against Kraken's free public OHLC endpoint. No account, "
            "token, or private credential is used."
        )
    else:
        state = "not_tested"
        detail = (
            "The integration is implemented but has not been verified in this "
            "server process. Use Test connection to make a real read-only request."
        )
    return {
        "provider": "Kraken public market data",
        "status": state,
        "detail": detail,
        "last_success_at": snapshot["last_success_at"],
        "last_error": snapshot["last_error"],
        "last_error_at": snapshot.get("last_error_at"),
        "last_symbol": snapshot["last_symbol"],
        "last_candle_count": snapshot["last_candle_count"],
        "success_count": snapshot["success_count"],
        "authentication_required": False,
        "markets": list(SUPPORTED_MARKETS),
        "timeframes": list(SUPPORTED_TIMEFRAMES),
        "max_candles": MAX_CANDLES,
        "rate_limit_note": (
            "Kraken's public OHLC endpoint is documented as unauthenticated. "
            "Chattrader caches results for 10 seconds, bounds each response to 720 "
            "candles, and uses request timeouts."
        ),
        "live_stream": live_stream_status(),
        "documentation": "https://docs.kraken.com/api/docs/rest-api/get-ohlc-data",
    }


def describe_live_stream() -> dict[str, Any]:
    live = live_stream_status()
    return {
        "supported": True,
        "mechanism": "public_websocket",
        "endpoint": KRAKEN_PUBLIC_WS_URL,
        "channel": "trade",
        "message_type": "trade",
        "subscribe_required": True,
        "authentication_required": False,
        "enabled_in_charts": True,
        "intervals": list(LIVE_TICK_INTERVALS),
        "stale_after_seconds": LIVE_STALE_AFTER_SECONDS,
        "active": live["active"],
        "status": live["status"],
        "connections": live["connections"],
        "last_success_at": live["last_tick_at"],
        "last_error": live["last_error"],
        "documentation": "https://docs.kraken.com/api/docs/websocket-v2/trade",
        "note": (
            "Validated public trades update the chart's current candle only. "
            "Indicators continue to use completed historical candles."
        ),
    }


def requested_candle_count(interval: str, range_: str) -> int:
    """Estimate a bounded count; Kraken REST still caps responses at 720."""
    granularity = SUPPORTED_INTERVALS[interval]
    seconds = RANGE_SECONDS.get(range_, RANGE_SECONDS["6mo"])
    needed = math.ceil(seconds / (granularity * 60)) + 10
    return max(MIN_CANDLE_COUNT, min(MAX_CANDLES, needed))


def range_start_epoch(range_: str, *, now: float | None = None) -> int:
    """Inclusive UTC epoch start for a requested history range.

    Kraken's OHLC endpoint otherwise ignores "range" and returns up to 720
    candles regardless of what the caller asked for. Sending ``since`` and
    trimming the response keeps every consumer on the same, labelled window.
    """
    seconds = RANGE_SECONDS.get(range_, RANGE_SECONDS["6mo"])
    reference = time.time() if now is None else float(now)
    # One second of slack keeps the boundary candle that ``since`` excludes.
    return int(reference - seconds - 1)


def candles_to_frame(candles: Any) -> pd.DataFrame:
    """Validate Kraken OHLC rows and convert to Chattrader's frame format."""
    if not isinstance(candles, list) or not candles:
        raise KrakenError("Provider returned no candles.")

    rows: list[dict[str, float]] = []
    epochs: list[int] = []
    for item in candles:
        if not isinstance(item, (list, tuple)) or len(item) < 8:
            raise KrakenError("Provider returned invalid candle data.")
        try:
            epoch = int(item[0])
            values = {
                name: float(item[index])
                for index, name in enumerate(("open", "high", "low", "close"), start=1)
            }
            volume = float(item[6])
        except (TypeError, ValueError, IndexError) as error:
            raise KrakenError("Provider returned invalid candle data.") from error
        if epoch <= 0 or not all(
            math.isfinite(value) and value > 0 for value in values.values()
        ):
            raise KrakenError("Provider returned invalid candle data.")
        if not math.isfinite(volume) or volume < 0:
            raise KrakenError("Provider returned invalid candle data.")
        if not (
            values["high"] >= max(values["open"], values["close"])
            and values["low"] <= min(values["open"], values["close"])
            and values["high"] >= values["low"]
        ):
            raise KrakenError("Provider returned invalid candle data.")
        epochs.append(epoch)
        values["volume"] = volume
        rows.append(values)

    if len(set(epochs)) != len(epochs):
        raise KrakenError("Provider returned duplicate candle timestamps.")
    index = pd.to_datetime(epochs, unit="s", utc=True).tz_convert(None)
    frame = pd.DataFrame(rows, index=index)
    frame.index.name = "time"
    return frame.sort_index()


def request_candles(
    symbol: str,
    interval: str,
    range_: str,
    *,
    timeout: float | None = None,
) -> KrakenCandleResult:
    """Fetch validated public OHLC candles for a curated Chattrader symbol."""
    normalized = (symbol or "").strip().upper()
    if normalized not in KRAKEN_REST_PAIRS:
        raise KrakenError("Provider does not recognise that symbol.")
    if interval not in SUPPORTED_INTERVALS:
        raise KrakenError("Provider does not support that timeframe.")

    pair = KRAKEN_REST_PAIRS[normalized]
    start_epoch = range_start_epoch(range_)
    query = urllib.parse.urlencode(
        {
            "pair": pair,
            "interval": SUPPORTED_INTERVALS[interval],
            "assetVersion": 1,
            # Without ``since`` Kraken ignores the requested range and returns
            # its full 720-candle history, which previously made a "1mo" move
            # display a ~2-year price change.
            "since": start_epoch,
        }
    )
    request = urllib.request.Request(
        f"{KRAKEN_PUBLIC_REST_URL}?{query}",
        headers={
            "User-Agent": "educational-chart-analysis/1.0",
            "Accept": "application/json",
        },
    )
    payload: Any = None
    for attempt in range(MAX_REQUEST_ATTEMPTS):
        try:
            with urllib.request.urlopen(request, timeout=timeout or _timeout()) as response:
                payload = json.loads(response.read().decode("utf-8"))
            break
        except (socket.timeout, TimeoutError) as error:
            if attempt + 1 < MAX_REQUEST_ATTEMPTS:
                time.sleep(REQUEST_RETRY_BACKOFF_SECONDS)
                continue
            raise KrakenError("Provider request timed out.") from error
        except urllib.error.HTTPError as error:
            code = getattr(error, "code", None)
            retryable = code == 429 or (isinstance(code, int) and code >= 500)
            if retryable and attempt + 1 < MAX_REQUEST_ATTEMPTS:
                time.sleep(REQUEST_RETRY_BACKOFF_SECONDS)
                continue
            raise KrakenError(safe_error(error)) from error
        except (OSError, ssl.SSLError, urllib.error.URLError) as error:
            if attempt + 1 < MAX_REQUEST_ATTEMPTS:
                time.sleep(REQUEST_RETRY_BACKOFF_SECONDS)
                continue
            raise KrakenError(safe_error(error)) from error
        except (ValueError, json.JSONDecodeError) as error:
            raise KrakenError("Provider response could not be parsed.") from error

    if not isinstance(payload, dict):
        raise KrakenError("Provider response could not be parsed.")
    if payload.get("error"):
        raise KrakenError(_error_message(payload["error"]))
    result = payload.get("result")
    if not isinstance(result, dict):
        raise KrakenError("Provider response could not be parsed.")

    # Match the response key against the requested symbol explicitly. A
    # silently accepted "single other key" could be a different asset or a
    # different quote currency (USD vs USDT), producing a plausible-looking
    # but meaningless price base.
    key = resolve_result_key(normalized, result)
    candles = result[key]
    frame = candles_to_frame(candles)
    # Defensive trim: a provider change must never silently widen the labelled
    # window again. The frame index is naive UTC (see candles_to_frame).
    start = pd.to_datetime(start_epoch, unit="s", utc=True).tz_localize(None)
    frame = frame.loc[frame.index >= start].copy(deep=True)
    if frame.empty:
        raise KrakenError(
            "Provider returned no candles inside the requested historical window."
        )
    count = requested_candle_count(interval, range_)
    received = len(frame)
    record_success(normalized, received)
    window_start = frame.index[0].isoformat()
    window_end = frame.index[-1].isoformat()
    history_note = (
        f"Kraken OHLC candles from {window_start} to {window_end} UTC for the "
        f"requested {range_} window ({received} candles). The newest row may be "
        "the current, not-yet-committed candle."
    )
    return KrakenCandleResult(
        frame=frame,
        requested_count=count,
        received_count=received,
        history_note=history_note,
    )


def _parse_timestamp(value: Any) -> int:
    """Convert Kraken's RFC3339 trade timestamp to epoch seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        epoch = int(value)
    elif isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as error:
            raise KrakenError("Live trade timestamp was invalid.") from error
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        epoch = int(parsed.timestamp())
    else:
        raise KrakenError("Live trade timestamp was invalid.")
    if epoch <= 0:
        raise KrakenError("Live trade timestamp was invalid.")
    return epoch


class KrakenTickStream:
    """Read-only public trade subscription with validation and safe reconnect.

    One stream owns at most one WebSocket connection. It is opt-in: importing
    this module opens nothing, and every consumer must call ``close``.
    """

    def __init__(
        self,
        symbol: str,
        *,
        timeout: float | None = None,
        stale_after: float = LIVE_STALE_AFTER_SECONDS,
        transport_factory: Any | None = None,
    ) -> None:
        normalized = (symbol or "").strip().upper()
        if normalized in KRAKEN_WS_SYMBOLS:
            self.symbol = normalized
            self.ws_symbol = KRAKEN_WS_SYMBOLS[normalized]
        elif normalized in KRAKEN_WS_SYMBOLS.values():
            # The live relay passes the native v2 pair; accept it as well as the
            # Chattrader-facing code so the adapter boundary stays provider-shaped.
            self.ws_symbol = normalized
            self.symbol = next(
                key for key, value in KRAKEN_WS_SYMBOLS.items() if value == normalized
            )
        else:
            raise KrakenError("Provider does not recognise that symbol.")
        self.timeout = timeout or _timeout()
        self.stale_after = max(1.0, float(stale_after))
        self._factory = transport_factory or (
            lambda: _MiniWebSocket(KRAKEN_PUBLIC_WS_URL, self.timeout, persistent=True)
        )
        self._transport: Any | None = None
        self._seen: deque[Any] = deque(maxlen=MAX_SEEN_TRADES)
        self._seen_set: set[Any] = set()
        # One v2 trade message can contain many trades. read_tick() returns a
        # single validated tick, so the rest of the batch is queued here instead
        # of being silently discarded.
        self._pending: deque[LiveTick] = deque()

    def open(self) -> "KrakenTickStream":
        self.close()
        self._pending.clear()
        transport = self._factory()
        self._transport = transport
        try:
            connect = getattr(transport, "connect", None)
            if callable(connect):
                connect()
            transport.send_json(
                {
                    "method": "subscribe",
                    "params": {
                        "channel": "trade",
                        "symbol": [self.ws_symbol],
                        "snapshot": False,
                    },
                }
            )
            deadline = time.monotonic() + self.timeout
            while time.monotonic() < deadline:
                text = transport.receive_text()
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError as error:
                    raise KrakenError("Provider response could not be parsed.") from error
                if not isinstance(parsed, dict):
                    raise KrakenError("Provider response could not be parsed.")
                if parsed.get("success") is False or parsed.get("error"):
                    raise KrakenError("Provider rejected the subscription.")
                if parsed.get("method") == "subscribe":
                    result = parsed.get("result")
                    if isinstance(result, dict) and result.get("channel") == "trade":
                        if result.get("symbol", self.ws_symbol) != self.ws_symbol:
                            continue
                        if result.get("success") is False or result.get("error"):
                            raise KrakenError("Provider rejected the subscription.")
                        return self
            raise KrakenError("Provider request timed out.")
        except Exception:
            self.close()
            raise

    def read_tick(self) -> LiveTick:
        if self._transport is None:
            raise KrakenError("Live stream is not open.")
        if self._pending:
            return self._pending.popleft()
        while True:
            text = self._transport.receive_text()
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as error:
                raise KrakenError("Provider response could not be parsed.") from error
            if not isinstance(parsed, dict):
                raise KrakenError("Provider response could not be parsed.")
            if parsed.get("error"):
                raise KrakenError("Provider rejected the subscription.")
            if parsed.get("method") == "subscribe" and parsed.get("success") is False:
                raise KrakenError("Provider rejected the subscription.")
            if parsed.get("channel") != "trade" or parsed.get("type") not in {
                "snapshot",
                "update",
            }:
                continue
            data = parsed.get("data")
            if not isinstance(data, list):
                continue

            batch: list[LiveTick] = []
            for item in data:
                if not isinstance(item, dict):
                    continue
                if item.get("symbol", self.ws_symbol) != self.ws_symbol:
                    continue
                try:
                    quote = float(item["price"])
                except (KeyError, TypeError, ValueError) as error:
                    raise KrakenError("Live trade was invalid.") from error
                if not math.isfinite(quote) or quote <= 0:
                    raise KrakenError("Live trade was invalid.")
                epoch = _parse_timestamp(item.get("timestamp"))

                raw_trade_id = item.get("trade_id")
                try:
                    trade_id = int(raw_trade_id) if raw_trade_id is not None else None
                except (TypeError, ValueError):
                    trade_id = None

                raw_volume = item.get("qty")
                try:
                    volume = float(raw_volume) if raw_volume is not None else None
                except (TypeError, ValueError) as error:
                    raise KrakenError("Live trade volume was invalid.") from error
                if volume is not None and (not math.isfinite(volume) or volume < 0):
                    raise KrakenError("Live trade volume was invalid.")

                key: Any = trade_id if trade_id is not None else (epoch, quote)
                if key in self._seen_set:
                    continue
                if time.time() - epoch > self.stale_after:
                    raise KrakenError("Live data is stale.")

                if len(self._seen) == MAX_SEEN_TRADES:
                    self._seen_set.discard(self._seen.popleft())
                self._seen.append(key)
                self._seen_set.add(key)
                batch.append(
                    LiveTick(
                        symbol=self.symbol,
                        epoch=epoch,
                        quote=quote,
                        bid=None,
                        ask=None,
                        received_at=_timestamp(),
                        trade_id=trade_id,
                        volume=volume,
                    )
                )

            if not batch:
                continue
            self._pending.extend(batch[1:])
            return batch[0]

    def reconnect(self) -> "KrakenTickStream":
        """Close and reopen without clearing the de-duplication window."""
        return self.open()

    def close(self) -> None:
        self._pending.clear()
        transport, self._transport = self._transport, None
        if transport is not None:
            try:
                transport.close()
            except Exception:  # noqa: BLE001 - cleanup must never mask a result
                pass


KRAKEN_PRIVATE_BALANCE_URL = "https://api.kraken.com/0/private/Balance"


def _kraken_private_signature(api_secret: str, nonce: str, postdata: str) -> str:
    digest = hashlib.sha256((nonce + postdata).encode("utf-8")).digest()
    message = b"/0/private/Balance" + digest
    signature = hmac.new(
        base64.b64decode(api_secret), message, hashlib.sha512
    ).digest()
    return base64.b64encode(signature).decode("ascii")


def verify_readonly_key(
    api_key: str,
    api_secret: str,
    *,
    opener: Any | None = None,
    nonce: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Verify a user-supplied Kraken key with a signed private Balance call.

    Kraken's documented private authentication is used exactly once, in
    memory only: the key/secret are never logged, persisted or returned.
    Only the returned asset *codes* are kept (balances are discarded
    in-process and never exposed), so the caller can prove the key is a
    genuine read-only credential without Chattrader reading funds. Users
    must create the key with read/query permissions only — no trading,
    funding or withdrawal permission is ever requested by Chattrader.
    """
    key = str(api_key or "").strip()
    secret = str(api_secret or "").strip()
    if (
        not key
        or len(key) > 512
        or any(ch.isspace() or ord(ch) < 0x20 for ch in key)
    ):
        raise KrakenError("Enter a valid Kraken API key.")
    if not secret or len(secret) > 1024 or any(ch.isspace() for ch in secret):
        raise KrakenError("Enter a valid Kraken API secret.")
    try:
        base64.b64decode(secret, validate=True)
    except Exception as error:  # noqa: BLE001 - never echo the secret
        raise KrakenError("Enter a valid Kraken API secret.") from error

    nonce_value = str(nonce or int(time.time() * 1000))
    postdata = urllib.parse.urlencode({"nonce": nonce_value})
    request = urllib.request.Request(
        KRAKEN_PRIVATE_BALANCE_URL,
        data=postdata.encode("utf-8"),
        headers={
            "API-Key": key,
            "API-Sign": _kraken_private_signature(secret, nonce_value, postdata),
            "User-Agent": "educational-chart-analysis/1.0",
            "Accept": "application/json",
        },
        method="POST",
    )
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(request, timeout=timeout or _timeout()) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except KrakenError:
        raise
    except Exception as error:  # noqa: BLE001 - safe public reason only
        reason = safe_error(error)
        if isinstance(error, urllib.error.HTTPError) and error.code in {400, 401, 403}:
            raise KrakenError(
                "Kraken rejected this API key. Create a key with read/query "
                "permissions only (no trading, funding or withdrawals) and "
                "try again."
            ) from error
        raise KrakenError(reason) from error

    if not isinstance(payload, dict):
        raise KrakenError("Provider response could not be parsed.")
    errors = payload.get("error") or []
    if errors:
        raise KrakenError(
            "Kraken rejected this API key. Create a key with read/query "
            "permissions only (no trading, funding or withdrawals) and try again."
        )
    result = payload.get("result")
    if not isinstance(result, dict):
        raise KrakenError("Provider response could not be parsed.")
    asset_codes = sorted(str(code) for code in result.keys())[:50]
    return {"asset_codes": asset_codes, "asset_count": len(result)}


def probe_connection() -> dict[str, Any]:
    """Make one genuine read-only request for the Connections page test action."""
    try:
        request_candles(PROBE_SYMBOL, PROBE_INTERVAL, PROBE_RANGE, timeout=_timeout())
    except Exception as error:  # noqa: BLE001 - all failures become public status
        record_error(error)
    return status_snapshot()
