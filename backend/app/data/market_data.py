"""Free OHLCV data access.

Primary source: Yahoo Finance's public chart endpoint (no key, no subscription).
Fallback: deterministic simulated demo data, always labelled as such.

The fallback exists so the educational UI and calculations keep working offline.
It is never presented as real market data.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

VALID_INTERVALS = ("1m", "5m", "15m", "30m", "1h", "1d", "1wk", "1mo")
VALID_RANGES = ("1d", "5d", "1mo", "3mo", "6mo", "1y", "2y", "5y")

# Application-facing forex symbols intentionally omit Yahoo's ``=X`` suffix.
# The display symbol stays stable in API responses and the UI; only the provider
# request uses the translated symbol.
FOREX_SYMBOLS: dict[str, str] = {
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "USDJPY": "USDJPY=X",
    "AUDUSD": "AUDUSD=X",
    "USDCHF": "USDCHF=X",
    "USDCAD": "USDCAD=X",
    "NZDUSD": "NZDUSD=X",
}
_FOREX_CURRENCIES = frozenset({"EUR", "USD", "GBP", "JPY", "AUD", "CHF", "CAD", "NZD"})

# The provider does not expose a candle-completion flag. Bot-eligible candles use
# a conservative nominal-duration check with this small tolerance so harmless
# clock differences do not reject otherwise valid completed bars.
CANDLE_COMPLETION_TOLERANCE = timedelta(minutes=2)
_CANDLE_DURATIONS = {
    "1m": timedelta(minutes=1),
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "30m": timedelta(minutes=30),
    "1h": timedelta(hours=1),
    "1d": timedelta(days=1),
    "1wk": timedelta(days=7),
    "1mo": timedelta(days=31),
}

# Short-lived in-process cache shared by the market and analysis endpoints.
# Entries expire quickly so the UI stays consistent without retaining stale data.
MARKET_DATA_CACHE_SECONDS = 10.0
_market_cache: dict[tuple[str, str, str], tuple[float, "MarketData"]] = {}
_cache_inflight: dict[tuple[str, str, str], threading.Event] = {}
_cache_lock = threading.Lock()
_now = time.monotonic

_DEMO_FREQUENCY = {
    "1m": "min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "1h": "h",
    "1d": "D",
    "1wk": "W",
    "1mo": "MS",
}

_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,19}$")


class MarketDataError(ValueError):
    """Raised for invalid symbol/interval/range inputs."""


@dataclass(frozen=True)
class MarketData:
    """A frame of candles plus explicit provenance and provider-status metadata."""

    frame: pd.DataFrame
    source: str  # "live" or "demo"
    symbol: str = ""
    provider_symbol: str = ""
    provider_status: str = "ok"  # "ok" or "fallback"
    provider_error: str | None = None
    completeness_known: bool = False
    note: str = ""

    @property
    def latest_close(self) -> float:
        return float(self.frame["close"].iloc[-1])


def sanitize_provider_error(error: BaseException) -> str:
    """Return a short, non-sensitive reason suitable for API responses."""
    if isinstance(error, urllib.error.HTTPError):
        code = getattr(error, "code", None)
        if code == 429:
            return "Provider rate limit (HTTP 429)."
        if isinstance(code, int):
            return f"Provider HTTP error ({code})."
        return "Provider HTTP error."
    if isinstance(error, (socket.timeout, TimeoutError)):
        return "Provider request timed out."
    if isinstance(error, urllib.error.URLError):
        return "Provider network error."
    if isinstance(error, MarketDataError):
        known = str(error)
        if known in {
            "Provider returned no chart result.",
            "Provider returned no candles.",
            "Provider candles were empty after cleaning.",
        }:
            return known
        return "Provider response could not be used."
    if isinstance(error, (ValueError, json.JSONDecodeError)):
        return "Provider response could not be parsed."
    return "Provider request failed."


def _is_unsupported_forex_symbol(symbol: str) -> bool:
    """Identify a currency-like pair that is not in the approved mapping."""
    if len(symbol) != 6 or symbol in FOREX_SYMBOLS:
        return False
    return symbol[:3] in _FOREX_CURRENCIES and symbol[3:] in _FOREX_CURRENCIES


def normalize_symbol(symbol: str) -> str:
    """Validate an application-facing symbol before any provider request."""
    cleaned = (symbol or "").strip().upper()
    if not _SYMBOL_PATTERN.fullmatch(cleaned):
        raise MarketDataError(
            "Symbol must be 1-20 letters/digits with optional '.' or '-' (e.g. AAPL, EURUSD). "
            "Provider suffixes such as '=X' are not accepted."
        )
    if _is_unsupported_forex_symbol(cleaned):
        raise MarketDataError(
            f"Unsupported forex pair: {cleaned}. Supported pairs: "
            + ", ".join(FOREX_SYMBOLS)
            + "."
        )
    return cleaned


def resolve_provider_symbol(symbol: str) -> tuple[str, str]:
    """Return ``(display_symbol, provider_symbol)`` for an application symbol."""
    display = normalize_symbol(symbol)
    return display, FOREX_SYMBOLS.get(display, display)


def validate_interval(interval: str) -> str:
    value = (interval or "").strip().lower()
    if value not in VALID_INTERVALS:
        raise MarketDataError(f"Interval must be one of: {', '.join(VALID_INTERVALS)}.")
    return value


def validate_range(range_: str) -> str:
    value = (range_ or "").strip().lower()
    if value not in VALID_RANGES:
        raise MarketDataError(f"Range must be one of: {', '.join(VALID_RANGES)}.")
    return value


def _timeout() -> float:
    try:
        return max(1.0, float(os.getenv("MARKET_DATA_TIMEOUT_SECONDS", "10")))
    except ValueError:
        return 10.0


def _fetch_yahoo(symbol: str, interval: str, range_: str) -> pd.DataFrame:
    """Fetch public chart data with the standard library (no extra dependency)."""
    query = urllib.parse.urlencode(
        {
            "range": range_,
            "interval": interval,
            "includePrePost": "false",
            "events": "div,splits",
        }
    )
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?{query}"
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; educational-chart-analysis/1.0)",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=_timeout()) as response:
        payload = json.loads(response.read().decode("utf-8"))

    chart = payload.get("chart") or {}
    if chart.get("error") or not chart.get("result"):
        raise MarketDataError("Provider returned no chart result.")
    result = chart["result"][0]

    timestamps = result.get("timestamp") or []
    quotes = (result.get("indicators") or {}).get("quote") or []
    if not timestamps or not quotes:
        raise MarketDataError("Provider returned no candles.")

    quote = quotes[0]
    frame = pd.DataFrame(
        {
            "open": pd.to_numeric(quote.get("open"), errors="coerce"),
            "high": pd.to_numeric(quote.get("high"), errors="coerce"),
            "low": pd.to_numeric(quote.get("low"), errors="coerce"),
            "close": pd.to_numeric(quote.get("close"), errors="coerce"),
            "volume": pd.to_numeric(quote.get("volume"), errors="coerce"),
        },
        index=pd.to_datetime(timestamps, unit="s", utc=True),
    )
    frame.index = frame.index.tz_convert(None)
    frame.index.name = "time"
    frame = frame.dropna(subset=["open", "high", "low", "close"])
    frame["volume"] = frame["volume"].fillna(0)
    if frame.empty:
        raise MarketDataError("Provider candles were empty after cleaning.")
    return frame.sort_index()


def generate_demo_data(
    symbol: str, interval: str = "1d", range_: str = "6mo", count: int = 240
) -> pd.DataFrame:
    """Generate a stable synthetic price series for offline education/testing."""
    seed_material = f"{symbol}|{interval}|{range_}".encode("utf-8")
    seed = int.from_bytes(hashlib.sha256(seed_material).digest()[:8], "big")
    rng = np.random.default_rng(seed)

    periods = max(30, min(1000, int(count)))
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    index = pd.date_range(
        end=end,
        periods=periods,
        freq=_DEMO_FREQUENCY.get(interval, "D"),
        tz="UTC",
    ).tz_convert(None)

    start_price = 80.0 + (seed % 120)
    steps = rng.normal(0.0002, 0.011, periods)
    trend = np.linspace(-0.0001, 0.0004, periods)
    close = start_price * np.exp(np.cumsum(steps + trend))
    previous_close = np.r_[close[0], close[:-1]]
    open_ = previous_close * (1 + rng.normal(0, 0.002, periods))
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.004, periods)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.004, periods)))
    volume = rng.integers(5_000, 250_000, periods).astype(float)

    frame = pd.DataFrame(
        {
            "open": np.round(open_, 2),
            "high": np.round(high, 2),
            "low": np.round(low, 2),
            "close": np.round(close, 2),
            "volume": volume,
        },
        index=index,
    )
    frame.index.name = "time"
    return frame


def latest_candle_is_complete(
    frame: pd.DataFrame,
    interval: str,
    *,
    now: datetime | None = None,
    tolerance: timedelta = CANDLE_COMPLETION_TOLERANCE,
) -> bool:
    """Conservatively check whether the newest candle can be treated as closed.

    Yahoo does not provide an explicit completion flag. This helper uses a
    nominal duration from the candle's start timestamp plus a small tolerance.
    When in doubt it returns ``False`` so bot evaluation waits rather than
    assuming an in-progress candle is confirmed.
    """
    if frame is None or getattr(frame, "empty", True):
        return False
    duration = _CANDLE_DURATIONS.get(interval)
    if duration is None:
        return False
    try:
        latest = pd.Timestamp(frame.index[-1])
    except (TypeError, ValueError, IndexError):
        return False
    if pd.isna(latest):
        return False
    if latest.tzinfo is None:
        latest = latest.tz_localize(timezone.utc)
    else:
        latest = latest.tz_convert(timezone.utc)

    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    return reference >= latest.to_pydatetime() + duration + tolerance


def completed_candle_frame(
    frame: pd.DataFrame,
    interval: str,
    *,
    now: datetime | None = None,
) -> pd.DataFrame:
    """Return only candles that are conservatively complete for bot decisions."""
    if frame is None:
        return pd.DataFrame()
    if latest_candle_is_complete(frame, interval, now=now):
        return frame
    if getattr(frame, "empty", True):
        return frame.copy(deep=True)
    return frame.iloc[:-1].copy()


def _cache_key(symbol: str, interval: str, range_: str) -> tuple[str, str, str]:
    return symbol.strip().upper(), interval.strip().lower(), range_.strip().lower()


def _isolated_copy(data: MarketData) -> MarketData:
    """Return a deep frame copy so callers cannot mutate cached data."""
    return MarketData(
        frame=data.frame.copy(deep=True),
        source=data.source,
        symbol=data.symbol,
        provider_symbol=data.provider_symbol,
        provider_status=data.provider_status,
        provider_error=data.provider_error,
        completeness_known=data.completeness_known,
        note=data.note,
    )


def _load_market_data(
    display_symbol: str,
    provider_symbol: str,
    interval: str,
    range_: str,
    *,
    allow_demo: bool,
) -> MarketData:
    try:
        frame = _fetch_yahoo(provider_symbol, interval, range_)
    except Exception as error:  # network/provider problems must not break the learning UI
        reason = sanitize_provider_error(error)
        if not allow_demo:
            raise MarketDataError(f"Market data unavailable: {reason}") from error
        return MarketData(
            frame=generate_demo_data(display_symbol, interval, range_),
            source="demo",
            symbol=display_symbol,
            provider_symbol=provider_symbol,
            provider_status="fallback",
            provider_error=reason,
            completeness_known=False,
            note=(
                "Public market data was unavailable; showing labelled demo data. "
                f"Reason: {reason}"
            ),
        )

    return MarketData(
        frame=frame,
        source="live",
        symbol=display_symbol,
        provider_symbol=provider_symbol,
        provider_status="ok",
        provider_error=None,
        completeness_known=True,
        note="Public market data from Yahoo Finance; values may be delayed.",
    )


def get_ohlcv(
    symbol: str = "AAPL",
    interval: str = "1d",
    range_: str = "6mo",
    *,
    allow_demo: bool = True,
) -> MarketData:
    """Return validated OHLCV data from a short-lived shared cache.

    The cache key is normalized after validation. Concurrent identical requests
    share one provider load, while every caller receives an isolated DataFrame
    copy. Both live and demo results are cached for ``MARKET_DATA_CACHE_SECONDS``.
    """
    display_symbol, provider_symbol = resolve_provider_symbol(symbol)
    validated_interval = validate_interval(interval)
    validated_range = validate_range(range_)
    key = _cache_key(display_symbol, validated_interval, validated_range)

    while True:
        with _cache_lock:
            cached = _market_cache.get(key)
            if cached and _now() - cached[0] < MARKET_DATA_CACHE_SECONDS:
                # A caller that forbids demo data must never receive a cached
                # demo frame; live cached data remains valid for both modes.
                if allow_demo or cached[1].source == "live":
                    return _isolated_copy(cached[1])

            event = _cache_inflight.get(key)
            if event is None:
                event = threading.Event()
                _cache_inflight[key] = event
                leader = True
            else:
                leader = False

        if not leader:
            event.wait()
            continue

        try:
            data = _load_market_data(
                display_symbol,
                provider_symbol,
                validated_interval,
                validated_range,
                allow_demo=allow_demo,
            )
            with _cache_lock:
                _market_cache[key] = (_now(), data)
        finally:
            with _cache_lock:
                _cache_inflight.pop(key, None)
                event.set()

        return _isolated_copy(data)


def get_latest_close(symbol: str = "AAPL", *, allow_demo: bool = True) -> tuple[float, str]:
    """Convenience helper for simulated trade pricing."""
    data = get_ohlcv(symbol, "1d", "5d", allow_demo=allow_demo)
    return data.latest_close, data.source
