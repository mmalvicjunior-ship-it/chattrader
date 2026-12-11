"""Free OHLCV data access.

Read-only live providers:
  * Deriv public WebSocket market data for approved Deriv symbols (no key/account).
  * Kraken public REST OHLC for curated crypto pairs, with public v2 trade ticks.
  * Yahoo Finance public chart endpoint for stocks, forex and other existing symbols.

Deriv remains the default so Phase 4 behaviour is unchanged; Kraken is opt-in via
an explicit provider selection. Yahoo Finance remains the fallback for default
Deriv symbols that support it; otherwise deterministic simulated demo data is
used and is always labelled as such. Demo data is never presented as real market
prices.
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
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from . import deriv_client, kraken_client, mt4_client, mt5_client

VALID_INTERVALS = ("1m", "5m", "15m", "30m", "1h", "4h", "1d", "1wk", "1mo")
VALID_RANGES = ("1d", "5d", "1mo", "3mo", "6mo", "1y", "2y", "5y")

# Provider display labels and provider request IDs are different namespaces. The
# labels are returned in MarketData for the UI; the IDs are what get_ohlcv()
# accepts. Never pass a label into a provider-id parameter.
DERIV_PROVIDER_ID = "deriv"
KRAKEN_PROVIDER_ID = "kraken"
YAHOO_PROVIDER_ID = "yahoo-finance"
MT5_PROVIDER_ID = "metatrader-5"
MT4_PROVIDER_ID = "metatrader-4"
TERMINAL_PROVIDER_IDS = (MT5_PROVIDER_ID, MT4_PROVIDER_ID)

DERIV_PROVIDER = "Deriv public market data"
KRAKEN_PROVIDER = "Kraken public market data"
YAHOO_PROVIDER = "Yahoo Finance"
MT5_PROVIDER = mt5_client.PROVIDER_NAME
MT4_PROVIDER = mt4_client.PROVIDER_NAME
DEMO_PROVIDER = "Demo data"

PROVIDER_IDS = (
    DERIV_PROVIDER_ID,
    KRAKEN_PROVIDER_ID,
    YAHOO_PROVIDER_ID,
    MT5_PROVIDER_ID,
    MT4_PROVIDER_ID,
)

PROVIDER_CONNECTION_TYPES = {
    DERIV_PROVIDER: "public_websocket",
    KRAKEN_PROVIDER: "public_https",
    YAHOO_PROVIDER: "public_https",
    MT5_PROVIDER: "local_terminal_api",
    MT4_PROVIDER: "local_terminal_bridge",
    DEMO_PROVIDER: "local_simulation",
}

# Chattrader-facing Kraken symbols map to the documented v2 WebSocket pair names.
# Kraken REST uses a different pair code for BTC, kept inside kraken_client.
KRAKEN_SYMBOLS: dict[str, str] = dict(kraken_client.KRAKEN_WS_SYMBOLS)
KRAKEN_HISTORICAL_INTERVALS = tuple(kraken_client.SUPPORTED_INTERVALS)
KRAKEN_LIVE_INTERVALS = tuple(kraken_client.LIVE_TICK_INTERVALS)

# Chattrader-facing symbols are deliberately explicit. Existing stock and forex
# symbols keep their established Yahoo behaviour; only these curated symbols use
# Deriv's public WebSocket feed. Values are Deriv ``underlying_symbol`` codes.
DERIV_SYMBOLS: dict[str, str] = {
    "R25": "R_25",
    "R50": "R_50",
    "R75": "R_75",
    "R100": "R_100",
    "BOOM500": "BOOM500",
    "CRASH500": "CRASH500",
    "XAUUSD": "frxXAUUSD",
    "BTCUSD": "cryBTCUSD",
    "ETHUSD": "cryETHUSD",
    "DJI": "OTC_DJI",
}

# Yahoo can cover some of the same asset classes, but these instruments are not
# identical contracts. Fallback notes always say which provider supplied the data.
DERIV_YAHOO_FALLBACK: dict[str, str] = {
    "XAUUSD": "GC=F",
    "BTCUSD": "BTC-USD",
    "ETHUSD": "ETH-USD",
    "DJI": "^DJI",
}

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

# Curated, validated public chart instruments. These are real symbols from the
# existing unauthenticated Yahoo chart endpoint; the map is the single backend
# source for their asset classes and provider-native codes. The endpoint is
# delayed and has no live tick stream, so it is never presented as such.
PUBLIC_CHART_SYMBOLS: dict[str, dict[str, str]] = {
    "AAPL": {"native_symbol": "AAPL", "asset_class": "Stocks"},
    "MSFT": {"native_symbol": "MSFT", "asset_class": "Stocks"},
    "NVDA": {"native_symbol": "NVDA", "asset_class": "Stocks"},
    "TSLA": {"native_symbol": "TSLA", "asset_class": "Stocks"},
    "GOOGL": {"native_symbol": "GOOGL", "asset_class": "Stocks"},
    "AMZN": {"native_symbol": "AMZN", "asset_class": "Stocks"},
    "EURUSD": {"native_symbol": "EURUSD=X", "asset_class": "Forex"},
    "GBPUSD": {"native_symbol": "GBPUSD=X", "asset_class": "Forex"},
    "USDJPY": {"native_symbol": "USDJPY=X", "asset_class": "Forex"},
    "SPX": {"native_symbol": "^GSPC", "asset_class": "Indices"},
    "DJI": {"native_symbol": "^DJI", "asset_class": "Indices"},
    "NDX": {"native_symbol": "^IXIC", "asset_class": "Indices"},
    "XAUUSD": {"native_symbol": "GC=F", "asset_class": "Commodities"},
    "WTI": {"native_symbol": "CL=F", "asset_class": "Commodities"},
    "BTCUSD": {"native_symbol": "BTC-USD", "asset_class": "Crypto"},
    "ETHUSD": {"native_symbol": "ETH-USD", "asset_class": "Crypto"},
}

DERIV_ASSET_CLASSES: dict[str, str] = {
    "R25": "Synthetic indices",
    "R50": "Synthetic indices",
    "R75": "Synthetic indices",
    "R100": "Synthetic indices",
    "BOOM500": "Synthetic indices",
    "CRASH500": "Synthetic indices",
    "XAUUSD": "Commodities",
    "BTCUSD": "Crypto",
    "ETHUSD": "Crypto",
    "DJI": "Indices",
}

KRAKEN_ASSET_CLASSES: dict[str, str] = {
    symbol: "Crypto" for symbol in KRAKEN_SYMBOLS
}

PUBLIC_CHART_ASSET_CLASSES: dict[str, str] = {
    symbol: details["asset_class"] for symbol, details in PUBLIC_CHART_SYMBOLS.items()
}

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
MAX_CANDLE_AGE = {
    "1m": timedelta(minutes=10),
    "5m": timedelta(minutes=30),
    "15m": timedelta(hours=1),
    "30m": timedelta(hours=2),
    "1h": timedelta(hours=4),
    "4h": timedelta(hours=16),
    "1d": timedelta(days=3),
    "1wk": timedelta(days=10),
    "1mo": timedelta(days=45),
}

# Short-lived in-process cache shared by the market and analysis endpoints.
# Entries expire quickly so the UI stays consistent without retaining stale data.
MARKET_DATA_CACHE_SECONDS = 10.0
# Shared provider attempt budget. It is the deadline a live provider attempt (and
# any fallback inside the same load) resolves against, and it must stay below the
# frontend's own abort deadline (API_TIMEOUT_MS = 8s) so backend fallbacks resolve
# inside the request the browser is still willing to serve. The value is deliberately
# above the shortest plausible public-provider latency so genuine live fetches are
# not spuriously truncated into labelled demo fallbacks.
MARKET_DATA_REQUEST_BUDGET_SECONDS = 7.5
_market_cache: dict[tuple[str, str, str, str], tuple[float, "MarketData"]] = {}
_cache_inflight: dict[tuple[str, str, str, str], threading.Event] = {}
_cache_lock = threading.Lock()
_now = time.monotonic
_provider_request_deadline: ContextVar[float | None] = ContextVar(
    "market_data_provider_request_deadline",
    default=None,
)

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

_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9#][A-Z0-9._#+\-]{0,63}$")


class MarketDataError(ValueError):
    """Raised for invalid symbol/interval/range inputs."""


def _utc_timestamp() -> datetime:
    """Return an aware UTC timestamp for provenance fields."""
    return datetime.now(timezone.utc)


class LatestClose(tuple[float, str]):
    """Two-item ``(price, source)`` tuple with optional valuation provenance.

    Subclassing tuple keeps every existing caller that unpacks or indexes the
    result working, while price-marking callers can read timestamp metadata when
    the data layer supplies it.

    Note: this deliberately does not declare ``__slots__``. Python rejects a
    non-empty ``__slots__`` on subtypes of variable-length builtins such as
    ``tuple`` (allowed only from Python 3.15), and the deployment runtime is
    Python 3.12, so provenance attributes live in the instance ``__dict__``.
    """

    def __new__(
        cls,
        price: float,
        source: str,
        *,
        provider: str | None = None,
        symbol: str = "",
        provider_symbol: str = "",
        fetched_at_iso: str | None = None,
        freshness_seconds: float | None = None,
        price_timestamp_iso: str | None = None,
        price_age_seconds: float | None = None,
    ) -> "LatestClose":
        instance = super().__new__(cls, (float(price), str(source)))
        instance.provider = provider
        instance.symbol = symbol
        instance.provider_symbol = provider_symbol
        instance.fetched_at_iso = fetched_at_iso
        instance.freshness_seconds = freshness_seconds
        instance.price_timestamp_iso = price_timestamp_iso
        instance.price_age_seconds = price_age_seconds
        return instance

    @property
    def price(self) -> float:
        return self[0]

    @property
    def source(self) -> str:
        return self[1]


@dataclass(frozen=True)
class MarketData:
    """A frame of candles plus explicit provenance and provider-status metadata."""

    frame: pd.DataFrame
    source: str  # "live" or "demo"
    provider: str = YAHOO_PROVIDER
    symbol: str = ""
    provider_symbol: str = ""
    provider_status: str = "ok"  # "ok" or "fallback"
    provider_error: str | None = None
    completeness_known: bool = False
    note: str = ""
    fetched_at: datetime | None = None
    data_mode: str = "historical_snapshot"
    connection_type: str = "public_https"

    @property
    def latest_close(self) -> float:
        return float(self.frame["close"].iloc[-1])

    @property
    def latest_candle_timestamp(self) -> datetime | None:
        if self.frame.empty:
            return None
        try:
            value = pd.Timestamp(self.frame.index[-1])
        except (TypeError, ValueError, IndexError):
            return None
        if pd.isna(value):
            return None
        if value.tzinfo is None:
            value = value.tz_localize(timezone.utc)
        else:
            value = value.tz_convert(timezone.utc)
        return value.to_pydatetime()

    @property
    def latest_candle_at_iso(self) -> str | None:
        value = self.latest_candle_timestamp
        return value.isoformat().replace("+00:00", "Z") if value else None

    @property
    def latest_candle_age_seconds(self) -> float | None:
        value = self.latest_candle_timestamp
        return max(0.0, (_utc_timestamp() - value).total_seconds()) if value else None

    @property
    def fetched_at_iso(self) -> str | None:
        if self.fetched_at is None:
            return None
        value = self.fetched_at
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    @property
    def freshness_seconds(self) -> float | None:
        return self.latest_candle_age_seconds


def sanitize_provider_error(error: BaseException) -> str:
    """Return a short, non-sensitive reason suitable for API responses."""
    if isinstance(error, (deriv_client.DerivError, kraken_client.KrakenError)):
        return str(error)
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
            "Symbol must be 1-64 letters/digits with optional '.', '-', '_', '#' "
            "or '+' (e.g. AAPL, EURUSD, EURUSD.a). Provider suffixes such as "
            "'=X' are not accepted."
        )
    if _is_unsupported_forex_symbol(cleaned):
        raise MarketDataError(
            f"Unsupported forex pair: {cleaned}. Supported pairs: "
            + ", ".join(FOREX_SYMBOLS)
            + "."
        )
    return cleaned


def resolve_provider_symbol(
    symbol: str, provider: str | None = None
) -> tuple[str, str]:
    """Return ``(display_symbol, provider_symbol)`` for an application symbol.

    Local MetaTrader providers use broker-native symbol names, so they keep the
    caller's symbol instead of applying the public-provider mappings.
    """
    normalized_provider = (provider or "").strip().lower()
    if normalized_provider in TERMINAL_PROVIDER_IDS:
        if normalized_provider == MT5_PROVIDER_ID:
            display = mt5_client.normalize_symbol(symbol)
        else:
            display = mt4_client.normalize_symbol(symbol)
        return display, display
    display = normalize_symbol(symbol)
    if display in FOREX_SYMBOLS:
        return display, FOREX_SYMBOLS[display]
    curated = PUBLIC_CHART_SYMBOLS.get(display)
    if curated:
        return display, curated["native_symbol"]
    return display, display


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


def normalize_provider(provider: str | None) -> str:
    """Return an explicit provider id. Deriv stays the default for compatibility."""
    value = (provider or "").strip().lower()
    if value in {"", "deriv"}:
        return "deriv"
    if value in {"kraken", "yahoo-finance", MT5_PROVIDER_ID, MT4_PROVIDER_ID}:
        return value
    raise MarketDataError(f"Provider must be one of: {', '.join(PROVIDER_IDS)}.")


def _configured_timeout() -> float:
    try:
        return max(1.0, float(os.getenv("MARKET_DATA_TIMEOUT_SECONDS", "10")))
    except ValueError:
        return 10.0


def _timeout() -> float:
    """Keep fallback provider attempts inside the original request budget."""
    configured = _configured_timeout()
    deadline = _provider_request_deadline.get()
    if deadline is None:
        return configured
    return max(0.05, min(configured, deadline - time.monotonic()))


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

    Public candle providers do not provide an explicit completion flag. This helper uses a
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


def latest_candle_is_stale(
    frame: pd.DataFrame,
    interval: str,
    *,
    now: datetime | None = None,
    skew: timedelta = CANDLE_COMPLETION_TOLERANCE,
) -> bool:
    """Reject missing, future-dated, or over-age observations for this interval."""
    if frame is None or getattr(frame, "empty", True):
        return True
    max_age = MAX_CANDLE_AGE.get(interval)
    if max_age is None:
        return True
    try:
        latest = pd.Timestamp(frame.index[-1])
    except (TypeError, ValueError, IndexError):
        return True
    if pd.isna(latest):
        return True
    if latest.tzinfo is None:
        latest = latest.tz_localize(timezone.utc)
    else:
        latest = latest.tz_convert(timezone.utc)

    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    age = reference - latest.to_pydatetime()
    return age < -skew or age > max_age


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


def _cache_key(
    provider_id: str, symbol: str, interval: str, range_: str
) -> tuple[str, str, str, str]:
    return (
        provider_id,
        symbol.strip().upper(),
        interval.strip().lower(),
        range_.strip().lower(),
    )


@dataclass(frozen=True)
class _ProviderFrame:
    """Intermediate provider result before cache-facing MarketData is built."""

    frame: pd.DataFrame
    provider: str
    status: str
    error: str | None
    note: str
    completeness_known: bool


def _isolated_copy(data: MarketData) -> MarketData:
    """Return a deep frame copy so callers cannot mutate cached data."""
    return MarketData(
        frame=data.frame.copy(deep=True),
        source=data.source,
        provider=data.provider,
        symbol=data.symbol,
        provider_symbol=data.provider_symbol,
        provider_status=data.provider_status,
        provider_error=data.provider_error,
        completeness_known=data.completeness_known,
        note=data.note,
        fetched_at=data.fetched_at,
        data_mode=data.data_mode,
        connection_type=data.connection_type,
    )


def _market_data_from_result(
    display_symbol: str,
    provider_symbol: str,
    result: _ProviderFrame,
) -> MarketData:
    return MarketData(
        frame=result.frame,
        source="live" if result.provider != DEMO_PROVIDER else "demo",
        provider=result.provider,
        symbol=display_symbol,
        provider_symbol=provider_symbol,
        provider_status=result.status,
        provider_error=result.error,
        completeness_known=result.completeness_known,
        note=result.note,
        fetched_at=_utc_timestamp(),
        data_mode="demo" if result.provider == DEMO_PROVIDER else "historical_snapshot",
        connection_type=PROVIDER_CONNECTION_TYPES.get(
            result.provider, "public_https"
        ),
    )


def _demo_result(
    display_symbol: str,
    interval: str,
    range_: str,
    reason: str,
) -> _ProviderFrame:
    return _ProviderFrame(
        frame=generate_demo_data(display_symbol, interval, range_),
        provider=DEMO_PROVIDER,
        status="fallback",
        error=reason,
        note=(
            "Public market data was unavailable; showing labelled demo data. "
            f"Reason: {reason} Not real market prices."
        ),
        completeness_known=False,
    )


def _load_yahoo_chain(
    display_symbol: str,
    provider_symbol: str,
    interval: str,
    range_: str,
    *,
    allow_demo: bool,
    primary_provider: str | None = None,
    primary_error: str | None = None,
) -> _ProviderFrame:
    """Use Yahoo as a primary source or as a fallback after Deriv fails."""
    try:
        frame = _fetch_yahoo(provider_symbol, interval, range_)
    except Exception as error:  # network/provider problems must not break the learning UI
        reason = sanitize_provider_error(error)
        if primary_error:
            reason = f"{primary_error} {YAHOO_PROVIDER}: {reason}"
        if not allow_demo:
            raise MarketDataError(f"Market data unavailable: {reason}") from error
        return _demo_result(display_symbol, interval, range_, reason)

    if primary_error:
        return _ProviderFrame(
            frame=frame,
            provider=YAHOO_PROVIDER,
            status="fallback",
            error=primary_error,
            note=(
                f"{primary_provider or 'Public provider'} was unavailable "
                f"({primary_error}); showing {YAHOO_PROVIDER} public market data fallback. "
                "Values may be delayed."
            ),
            completeness_known=True,
        )
    return _ProviderFrame(
        frame=frame,
        provider=YAHOO_PROVIDER,
        status="ok",
        error=None,
        note=f"Public market data from {YAHOO_PROVIDER}; values may be delayed.",
        completeness_known=True,
    )


def _aggregate_deriv_daily(frame: pd.DataFrame, interval: str) -> pd.DataFrame:
    """Aggregate complete Deriv daily candles into local weekly/monthly bars."""
    frequency = "W" if interval == "1wk" else "MS"
    completed = completed_candle_frame(frame, "1d")
    if completed.empty:
        raise deriv_client.DerivError("Provider returned no candles.")
    aggregated = completed.resample(frequency).agg(
        {
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        }
    )
    aggregated = aggregated.dropna(subset=["open", "high", "low", "close"])
    if aggregated.empty:
        raise deriv_client.DerivError("Provider returned no candles.")
    aggregated["volume"] = 0.0
    aggregated.index.name = "time"
    return aggregated.sort_index()


def _load_deriv_chain(
    display_symbol: str,
    deriv_symbol: str,
    interval: str,
    range_: str,
    *,
    allow_demo: bool,
) -> _ProviderFrame:
    """Try Deriv public data first, then Yahoo (where compatible), then demo."""
    aggregate = interval in {"1wk", "1mo"}
    fetch_interval = "1d" if aggregate else interval
    fallback_symbol = DERIV_YAHOO_FALLBACK.get(display_symbol)

    try:
        result = deriv_client.request_candles(
            deriv_symbol,
            fetch_interval,
            range_,
            timeout=_timeout(),
        )
        if aggregate:
            frame = _aggregate_deriv_daily(result.frame, interval)
            note = (
                f"{interval} candles are aggregated locally from complete daily "
                f"{DERIV_PROVIDER} candles. Completeness is verified locally, not "
                "provider-confirmed. Deriv candles do not include volume, so volume-based "
                "indicators are unavailable."
            )
            completeness_known = False
        else:
            frame = result.frame
            note = (
                f"Public market data from {DERIV_PROVIDER}; values may be delayed. "
                "Deriv candles do not include volume, so volume-based indicators are unavailable."
            )
            completeness_known = True
    except Exception as error:  # noqa: BLE001 - every failure becomes a labelled fallback
        reason = deriv_client.safe_error(error)
        deriv_client.record_error(error)
        if fallback_symbol:
            return _load_yahoo_chain(
                display_symbol,
                fallback_symbol,
                interval,
                range_,
                allow_demo=allow_demo,
                primary_provider=DERIV_PROVIDER,
                primary_error=reason,
            )
        if not allow_demo:
            raise MarketDataError(f"Market data unavailable: {reason}") from error
        return _demo_result(display_symbol, interval, range_, reason)

    return _ProviderFrame(
        frame=frame,
        provider=DERIV_PROVIDER,
        status="ok",
        error=None,
        note=note,
        completeness_known=completeness_known,
    )


def _load_kraken_chain(
    display_symbol: str,
    interval: str,
    range_: str,
) -> _ProviderFrame:
    """Use Kraken's public REST OHLC endpoint only for curated crypto pairs."""
    if interval not in KRAKEN_HISTORICAL_INTERVALS:
        if interval == "1mo":
            reason = (
                "Kraken does not offer calendar-month candles; choose 1wk or shorter."
            )
        else:
            reason = f"Kraken does not support the {interval} timeframe."
        raise MarketDataError(reason)
    if display_symbol not in KRAKEN_SYMBOLS:
        raise MarketDataError(
            "Kraken adapter supports only curated symbols: "
            + ", ".join(KRAKEN_SYMBOLS)
            + "."
        )

    try:
        result = kraken_client.request_candles(
            display_symbol,
            interval,
            range_,
            timeout=_timeout(),
        )
    except Exception as error:  # noqa: BLE001 - explicit Kraken never silently substitutes
        reason = kraken_client.safe_error(error)
        kraken_client.record_error(error)
        raise MarketDataError(f"Kraken market data unavailable: {reason}") from error

    note = (
        f"Public market data from {KRAKEN_PROVIDER}; values may be delayed. "
        f"{result.history_note}"
    )
    if interval == "1wk":
        note += (
            " Kraken's 1wk candle is a rolling 10080-minute interval, not a "
            "calendar-aligned week."
        )
    note += " Volume is supplied by Kraken."
    return _ProviderFrame(
        frame=result.frame,
        provider=KRAKEN_PROVIDER,
        status="ok",
        error=None,
        note=note,
        completeness_known=True,
    )


def _load_mt5_chain(
    display_symbol: str,
    interval: str,
    range_: str,
) -> _ProviderFrame:
    """Read native rates from the local MT5 terminal; never substitute a source."""
    try:
        result = mt5_client.request_candles(
            display_symbol,
            interval,
            range_,
            timeout=_timeout(),
        )
    except Exception as error:  # noqa: BLE001 - explicit provider never falls back
        reason = mt5_client.safe_error(error)
        mt5_client.record_error(error)
        raise MarketDataError(
            f"MetaTrader 5 market data unavailable: {reason}"
        ) from error
    return _ProviderFrame(
        frame=result.frame,
        provider=MT5_PROVIDER,
        status="ok",
        error=None,
        note=result.note,
        completeness_known=True,
    )


def _load_mt4_chain(
    display_symbol: str,
    interval: str,
    range_: str,
) -> _ProviderFrame:
    """Read MT4 rates through the local read-only EA bridge."""
    try:
        result = mt4_client.request_candles(
            display_symbol,
            interval,
            range_,
            timeout=_timeout(),
        )
    except Exception as error:  # noqa: BLE001 - explicit provider never falls back
        reason = mt4_client.safe_error(error)
        mt4_client.record_error(error)
        raise MarketDataError(
            f"MetaTrader 4 market data unavailable: {reason}"
        ) from error
    return _ProviderFrame(
        frame=result.frame,
        provider=MT4_PROVIDER,
        status="ok",
        error=None,
        note=result.note,
        completeness_known=True,
    )


def _load_market_data(
    display_symbol: str,
    provider_symbol: str,
    interval: str,
    range_: str,
    *,
    allow_demo: bool,
    provider_id: str = "deriv",
) -> MarketData:
    if provider_id == "kraken":
        result = _load_kraken_chain(display_symbol, interval, range_)
        return _market_data_from_result(
            display_symbol, KRAKEN_SYMBOLS[display_symbol], result
        )

    if provider_id == MT5_PROVIDER_ID:
        result = _load_mt5_chain(display_symbol, interval, range_)
        return _market_data_from_result(display_symbol, provider_symbol, result)

    if provider_id == MT4_PROVIDER_ID:
        result = _load_mt4_chain(display_symbol, interval, range_)
        return _market_data_from_result(display_symbol, provider_symbol, result)

    if provider_id == "yahoo-finance":
        if display_symbol not in PUBLIC_CHART_SYMBOLS:
            raise MarketDataError(
                "Public chart data supports only curated symbols: "
                + ", ".join(PUBLIC_CHART_SYMBOLS)
                + "."
            )
        result = _load_yahoo_chain(
            display_symbol,
            provider_symbol,
            interval,
            range_,
            allow_demo=allow_demo,
        )
        return _market_data_from_result(display_symbol, provider_symbol, result)

    deriv_symbol = DERIV_SYMBOLS.get(display_symbol)
    if deriv_symbol:
        result = _load_deriv_chain(
            display_symbol,
            deriv_symbol,
            interval,
            range_,
            allow_demo=allow_demo,
        )
        result_provider_symbol = (
            DERIV_YAHOO_FALLBACK.get(display_symbol, deriv_symbol)
            if result.provider == YAHOO_PROVIDER
            else deriv_symbol
        )
        return _market_data_from_result(display_symbol, result_provider_symbol, result)

    result = _load_yahoo_chain(
        display_symbol,
        provider_symbol,
        interval,
        range_,
        allow_demo=allow_demo,
    )
    return _market_data_from_result(display_symbol, provider_symbol, result)


def _aggregated_four_hour_data(
    display_symbol: str,
    range_: str,
    *,
    allow_demo: bool,
    provider_id: str = "deriv",
) -> MarketData:
    """Build confirmed 4h candles with the existing local 1h aggregation.

    Yahoo does not expose 4h candles directly, so the provider is still only
    asked for 1h data. The shared resampler keeps every bucket UTC-aligned and
    retains only four consecutive completed hourly candles.
    ``completeness_known=False`` still records that completion was verified
    locally rather than by the provider.
    """
    base = get_ohlcv(
        display_symbol, "1h", range_, allow_demo=allow_demo, provider=provider_id
    )
    # Drop every in-progress/future 1h candle before bucketing; otherwise a
    # trailing row could complete an otherwise-partial 4h bucket.
    hourly = completed_candle_frame(base.frame, "1h")
    completed = resample_to_four_hours(hourly, completed_only=True)
    all_buckets = resample_to_four_hours(hourly)
    return MarketData(
        frame=completed,
        source=base.source,
        provider=base.provider,
        symbol=base.symbol,
        provider_symbol=base.provider_symbol,
        provider_status=base.provider_status,
        provider_error=base.provider_error,
        completeness_known=False,
        note=four_hour_note(base.note, len(completed), len(all_buckets)),
        fetched_at=base.fetched_at,
        data_mode=base.data_mode,
        connection_type=base.connection_type,
    )


def get_ohlcv(
    symbol: str = "AAPL",
    interval: str = "1d",
    range_: str = "6mo",
    *,
    allow_demo: bool = True,
    provider: str = "deriv",
) -> MarketData:
    """Return validated OHLCV data from a short-lived shared cache.

    The cache key includes the explicit provider id after validation. Concurrent
    identical requests share one provider load, while every caller receives an
    isolated DataFrame copy. Deriv remains the default; Kraken is opt-in and is
    never substituted silently for another provider.
    """
    normalized_provider = normalize_provider(provider)
    display_symbol, provider_symbol = resolve_provider_symbol(
        symbol, normalized_provider
    )
    validated_interval = validate_interval(interval)
    validated_range = validate_range(range_)
    # Deriv and Kraken issue native 4h candles. Yahoo does not, so existing
    # default-provider symbols keep the established local 1h aggregation path.
    if (
        validated_interval == "4h"
        and normalized_provider == "deriv"
        and display_symbol not in DERIV_SYMBOLS
    ):
        return _aggregated_four_hour_data(
            display_symbol,
            validated_range,
            allow_demo=allow_demo,
            provider_id=normalized_provider,
        )
    key = _cache_key(
        normalized_provider, display_symbol, validated_interval, validated_range
    )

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
            request_budget = min(
                _configured_timeout(),
                MARKET_DATA_REQUEST_BUDGET_SECONDS,
            )
            deadline_token = _provider_request_deadline.set(
                time.monotonic() + request_budget
            )
            try:
                data = _load_market_data(
                    display_symbol,
                    provider_symbol,
                    validated_interval,
                    validated_range,
                    allow_demo=allow_demo,
                    provider_id=normalized_provider,
                )
            finally:
                _provider_request_deadline.reset(deadline_token)
            with _cache_lock:
                _market_cache[key] = (_now(), data)
        finally:
            with _cache_lock:
                _cache_inflight.pop(key, None)
                event.set()

        return _isolated_copy(data)


def get_latest_close(symbol: str = "AAPL", *, allow_demo: bool = True) -> LatestClose:
    """Convenience helper for simulated trade pricing.

    The returned value remains a two-item ``(price, source)`` tuple for backward
    compatibility. It also carries fetch provenance for valuation freshness checks.
    """
    data = get_ohlcv(symbol, "1d", "5d", allow_demo=allow_demo)
    return LatestClose(
        data.latest_close,
        data.source,
        provider=data.provider,
        symbol=data.symbol,
        provider_symbol=data.provider_symbol,
        fetched_at_iso=data.fetched_at_iso,
        freshness_seconds=data.freshness_seconds,
        price_timestamp_iso=data.latest_candle_at_iso,
        price_age_seconds=data.latest_candle_age_seconds,
    )


def _terminal_mark(symbol: str, provider_id: str) -> LatestClose:
    """Build a price mark from a read-only local terminal snapshot."""
    if provider_id == MT5_PROVIDER_ID:
        tick = mt5_client.latest_tick(symbol)
        provider_name = MT5_PROVIDER
    else:
        tick = mt4_client.latest_tick(symbol)
        provider_name = MT4_PROVIDER
    now = _utc_timestamp()
    return LatestClose(
        tick.price,
        "live",
        provider=provider_name,
        symbol=symbol,
        provider_symbol=symbol,
        fetched_at_iso=now.isoformat().replace("+00:00", "Z"),
        freshness_seconds=0.0,
        price_timestamp_iso=now.isoformat().replace("+00:00", "Z"),
        price_age_seconds=0.0,
    )


def get_latest_market_mark(
    symbol: str, *, provider: str | None = None
) -> LatestClose:
    """Fetch a recent public/terminal mark for read-only position valuation."""
    normalized_symbol = normalize_symbol(symbol)
    if provider:
        provider_id = normalize_provider(provider)
        if provider_id in TERMINAL_PROVIDER_IDS:
            return _terminal_mark(normalized_symbol, provider_id)
    else:
        # Local MetaTrader paper positions are stored by symbol only. Prefer a
        # terminal that can actually serve the symbol before trying public feeds.
        if mt5_client.symbol_known(normalized_symbol):
            return _terminal_mark(normalized_symbol, MT5_PROVIDER_ID)
        if mt4_client.symbol_known(normalized_symbol):
            return _terminal_mark(normalized_symbol, MT4_PROVIDER_ID)

    preferred_provider = (
        KRAKEN_PROVIDER_ID
        if normalized_symbol in KRAKEN_SYMBOLS
        else DERIV_PROVIDER_ID
    )
    data = get_ohlcv(
        normalized_symbol,
        "1m",
        "1d",
        allow_demo=False,
        provider=preferred_provider,
    )
    if data.source != "live" or data.frame.empty:
        raise MarketDataError("No current public market price is available.")
    return LatestClose(
        data.latest_close,
        data.source,
        provider=data.provider,
        symbol=data.symbol,
        provider_symbol=data.provider_symbol,
        fetched_at_iso=data.fetched_at_iso,
        freshness_seconds=data.freshness_seconds,
        price_timestamp_iso=data.latest_candle_at_iso,
        price_age_seconds=data.latest_candle_age_seconds,
    )
