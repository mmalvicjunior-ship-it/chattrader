"""Volatility indicator calculations: true range, ATR and historical volatility.

Historical volatility can be annualized with a caller-supplied ``periods_per_year``.
The analysis layer maps each chart interval to its own approximation, so results
from different intervals are never treated as equivalent.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def _as_float_series(values) -> pd.Series:
    series = values if isinstance(values, pd.Series) else pd.Series(values)
    numeric = pd.to_numeric(series, errors="coerce").astype("float64")
    return numeric.replace([np.inf, -np.inf], np.nan)


def _check_positive_int(value: int, name: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"{name} must be a positive integer.")


def true_range(frame: pd.DataFrame) -> pd.Series:
    """Return max(high-low, |high-prev_close|, |low-prev_close|) per candle."""
    required = {"high", "low", "close"}
    if not required.issubset(frame.columns):
        missing = ", ".join(sorted(required - set(frame.columns)))
        raise ValueError(f"true_range requires columns: {missing}.")

    high = _as_float_series(frame["high"])
    low = _as_float_series(frame["low"])
    close = _as_float_series(frame["close"])
    previous_close = close.shift(1)

    candidates = pd.concat(
        [
            high - low,
            (high - previous_close).abs(),
            (low - previous_close).abs(),
        ],
        axis=1,
    )
    return candidates.max(axis=1, skipna=True).replace([np.inf, -np.inf], np.nan)


def atr(frame: pd.DataFrame, period: int = 14) -> pd.Series:
    """Average True Range using standard Wilder smoothing.

    The first ATR is seeded with the SMA of the first ``period`` finite true-range
    values. Later values use Wilder's recursion. A missing or non-finite true
    range produces ``NaN`` and resets the seed, so a new seed is only calculated
    after another full window of finite true ranges is available.
    """
    _check_positive_int(period, "period")
    ranges = true_range(frame)
    values = np.full(len(ranges), np.nan, dtype=float)

    valid_in_window = 0
    seeded = False
    for position, value in enumerate(ranges.to_numpy()):
        if not np.isfinite(value):
            valid_in_window = 0
            seeded = False
            continue

        if not seeded:
            valid_in_window += 1
            if valid_in_window == period:
                start = position - period + 1
                values[position] = float(np.mean(ranges.iloc[start : position + 1].to_numpy()))
                seeded = True
            continue

        values[position] = (
            (values[position - 1] * (period - 1)) + float(value)
        ) / period

    return pd.Series(values, index=ranges.index)


def historical_volatility(
    values,
    window: int = 20,
    periods_per_year: float | None = None,
) -> pd.Series:
    """Rolling sample standard deviation of log returns.

    With ``periods_per_year`` supplied, the per-bar result is multiplied by
    ``sqrt(periods_per_year)``. The caller must state the interval basis because
    annualized values from different intervals are not directly comparable.
    """
    _check_positive_int(window, "window")
    if periods_per_year is not None:
        try:
            annualization = float(periods_per_year)
        except (TypeError, ValueError) as error:
            raise ValueError("periods_per_year must be a positive finite number.") from error
        if not np.isfinite(annualization) or annualization <= 0:
            raise ValueError("periods_per_year must be a positive finite number.")
    else:
        annualization = None

    close = _as_float_series(values)
    positive_close = close.where(close > 0)
    log_return = np.log(positive_close / positive_close.shift(1))
    result = log_return.rolling(window=window, min_periods=window).std(ddof=1)
    if annualization is not None:
        result = result * np.sqrt(annualization)
    return result.replace([np.inf, -np.inf], np.nan)
