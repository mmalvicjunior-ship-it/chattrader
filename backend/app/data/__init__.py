"""Market-data access layer."""

from .market_data import (
    CANDLE_COMPLETION_TOLERANCE,
    FOREX_SYMBOLS,
    MarketData,
    MarketDataError,
    completed_candle_frame,
    generate_demo_data,
    get_latest_close,
    get_ohlcv,
    latest_candle_is_complete,
    normalize_symbol,
    resolve_provider_symbol,
    sanitize_provider_error,
    validate_interval,
    validate_range,
)

__all__ = [
    "CANDLE_COMPLETION_TOLERANCE",
    "FOREX_SYMBOLS",
    "MarketData",
    "MarketDataError",
    "completed_candle_frame",
    "generate_demo_data",
    "get_latest_close",
    "get_ohlcv",
    "latest_candle_is_complete",
    "normalize_symbol",
    "resolve_provider_symbol",
    "sanitize_provider_error",
    "validate_interval",
    "validate_range",
]
