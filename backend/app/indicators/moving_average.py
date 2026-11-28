"""Simple and exponential moving averages."""

from __future__ import annotations

import pandas as pd


def _as_float_series(values) -> pd.Series:
    series = values if isinstance(values, pd.Series) else pd.Series(values)
    return pd.to_numeric(series, errors="coerce").astype("float64")


def _check_window(window: int, name: str = "window") -> None:
    if not isinstance(window, int) or isinstance(window, bool) or window < 1:
        raise ValueError(f"{name} must be a positive integer.")


def sma(values, window: int = 20) -> pd.Series:
    """Simple moving average; the first `window - 1` values are undefined."""
    _check_window(window)
    return _as_float_series(values).rolling(window=window, min_periods=window).mean()


def ema(values, window: int = 12) -> pd.Series:
    """Exponential moving average using adjust=False (standard charting convention)."""
    _check_window(window)
    return _as_float_series(values).ewm(span=window, adjust=False, min_periods=1).mean()
