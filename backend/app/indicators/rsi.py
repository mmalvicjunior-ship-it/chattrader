"""Wilder's Relative Strength Index."""

from __future__ import annotations

import numpy as np
import pandas as pd


def rsi(values, period: int = 14) -> pd.Series:
    """Return RSI in the 0-100 range.

    Uses Wilder smoothing. Flat series produce 50, uninterrupted gains produce 100,
    and uninterrupted losses produce 0. The first `period` values are undefined.
    """
    if not isinstance(period, int) or isinstance(period, bool) or period < 1:
        raise ValueError("period must be a positive integer.")

    series = values if isinstance(values, pd.Series) else pd.Series(values)
    series = pd.to_numeric(series, errors="coerce").astype("float64")
    if series.empty:
        return series.astype("float64")

    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)

    alpha = 1.0 / period
    avg_gain = gain.ewm(alpha=alpha, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=alpha, adjust=False, min_periods=period).mean()

    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    result = 100.0 - (100.0 / (1.0 + rs))
    result = result.mask((avg_loss == 0.0) & (avg_gain == 0.0), 50.0)
    result = result.mask((avg_loss == 0.0) & (avg_gain > 0.0), 100.0)
    result.iloc[:period] = np.nan
    return result.astype("float64")
