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

VALID_INTERVALS = ("1m", "5m", "15m", "30m", "1h", "4h", "1d", "1wk", "1mo")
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
    "4h": timedelta(hours=4),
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
    """Return only candles that are conservatively complete for bot decisions.

    A provider can return more than one in-progress or future-dated row. Keeping
    only rows whose start plus the nominal duration and tolerance is not newer
    than ``now`` drops every such trailing candle instead of just the newest.
    """
    if frame is None:
        return pd.DataFrame()
    if getattr(frame, "empty", True):
        return frame.copy(deep=True)
    duration = _CANDLE_DURATIONS.get(interval)
    if duration is None:
        return frame.copy(deep=True)

    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    cutoff = reference - duration - CANDLE_COMPLETION_TOLERANCE

    keep: list[bool] = []
    for raw in frame.index:
        try:
            timestamp = pd.Timestamp(raw)
        except (TypeError, ValueError):
            keep.append(False)
            continue
        if pd.isna(timestamp):
            keep.append(False)
            continue
        if timestamp.tzinfo is None:
            timestamp = timestamp.tz_localize(timezone.utc)
        else:
            timestamp = timestamp.tz_convert(timezone.utc)
        keep.append(timestamp.to_pydatetime() <= cutoff)

    return frame.loc[keep].copy(deep=True)


def resample_to_four_hours(
    frame: pd.DataFrame, *, completed_only: bool = False
) -> pd.DataFrame:
    """Aggregate 1h OHLCV candles into UTC-aligned 4h candles.

    Buckets are aligned to 00:00/04:00/08:00/12:00/16:00/20:00 UTC. Duplicate
    hourly timestamps are dropped entirely before counting. With
    ``completed_only=True`` a bucket is retained only when it contains four
    consecutive hourly observations, so a missing hour cannot make a partial
    bucket look complete.
    """
    required = {"open", "high", "low", "close", "volume"}
    if not required.issubset(getattr(frame, "columns", [])):
        raise ValueError("A 4h frame requires open, high, low, close, and volume columns.")
    if frame.empty:
        return frame.copy(deep=True)

    ordered = frame.sort_index()
    if ordered.index.has_duplicates:
        ordered = ordered[~ordered.index.duplicated(keep=False)]
        if ordered.empty:
            empty = frame.iloc[0:0].copy(deep=True)
            empty.index.name = "time"
            return empty

    timestamps: list[pd.Timestamp] = []
    for raw in ordered.index:
        try:
            timestamp = pd.Timestamp(raw)
        except (TypeError, ValueError) as error:
            raise ValueError("A 4h frame requires valid candle timestamps.") from error
        if pd.isna(timestamp):
            raise ValueError("A 4h frame requires valid candle timestamps.")
        if timestamp.tzinfo is None:
            timestamp = timestamp.tz_localize(timezone.utc)
        else:
            timestamp = timestamp.tz_convert(timezone.utc)
        timestamps.append(timestamp)

    utc_frame = ordered.copy(deep=True)
    utc_frame.index = pd.DatetimeIndex(timestamps, name="time")
    counts = utc_frame.resample("4h").size()
    resampled = utc_frame.resample("4h").agg(
        {
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        }
    )
    resampled = resampled.dropna(subset=["open", "high", "low", "close"])
    if completed_only:
        complete_buckets: list[pd.Timestamp] = []
        for bucket, group in utc_frame.groupby(utc_frame.index.floor("4h")):
            expected_hours = {
                (bucket + pd.Timedelta(hours=offset)).hour for offset in range(4)
            }
            observed_hours = {timestamp.hour for timestamp in group.index}
            if len(group) == 4 and observed_hours == expected_hours:
                complete_buckets.append(bucket)
        keep = resampled.index.isin(complete_buckets) & (counts.reindex(resampled.index) == 4)
        resampled = resampled.loc[keep]
    resampled.index.name = "time"
    return resampled


def four_hour_note(
    base_note: str, completed_count: int, all_bucket_count: int
) -> str:
    """Return one consistent provenance/completeness note for aggregated 4h data."""
    note = (
        "4h candles are aggregated locally from 1h OHLCV data into UTC-aligned "
        "buckets. Completeness is verified locally, not provider-confirmed, from "
        "four consecutive complete 1h candles; the provider does not issue 4h candles."
    )
    if completed_count < all_bucket_count:
        note += (
            " Buckets without four complete 1h candles, including any partial final "
            "bucket, were excluded."
        )
    if base_note:
        note += " " + base_note.strip()
    return note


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


def _aggregated_four_hour_data(
    display_symbol: str,
    range_: str,
    *,
    allow_demo: bool,
) -> MarketData:
    """Build confirmed 4h candles with the existing local 1h aggregation.

    Yahoo does not expose 4h candles directly, so the provider is still only
    asked for 1h data. The shared resampler keeps every bucket UTC-aligned and
    retains only four consecutive completed hourly candles.
    ``completeness_known=False`` still records that completion was verified
    locally rather than by the provider.
    """
    base = get_ohlcv(display_symbol, "1h", range_, allow_demo=allow_demo)
    # Drop every in-progress/future 1h candle before bucketing; otherwise a
    # trailing row could complete an otherwise-partial 4h bucket.
    hourly = completed_candle_frame(base.frame, "1h")
    completed = resample_to_four_hours(hourly, completed_only=True)
    all_buckets = resample_to_four_hours(hourly)
    return MarketData(
        frame=completed,
        source=base.source,
        symbol=base.symbol,
        provider_symbol=base.provider_symbol,
        provider_status=base.provider_status,
        provider_error=base.provider_error,
        completeness_known=False,
        note=four_hour_note(base.note, len(completed), len(all_buckets)),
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
    if validated_interval == "4h":
        return _aggregated_four_hour_data(
            display_symbol, validated_range, allow_demo=allow_demo
        )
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
