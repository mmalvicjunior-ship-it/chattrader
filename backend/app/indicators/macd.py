"""Moving Average Convergence Divergence."""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from .moving_average import ema


@dataclass(frozen=True)
class MacdResult:
    macd: pd.Series
    signal: pd.Series
    histogram: pd.Series


def macd(values, fast: int = 12, slow: int = 26, signal: int = 9) -> MacdResult:
    """Compute the MACD line, signal line, and histogram."""
    for name, window in (("fast", fast), ("slow", slow), ("signal", signal)):
        if not isinstance(window, int) or isinstance(window, bool) or window < 1:
            raise ValueError(f"{name} must be a positive integer.")
    if fast >= slow:
        raise ValueError("fast window must be smaller than slow window.")

    series = values if isinstance(values, pd.Series) else pd.Series(values)
    series = pd.to_numeric(series, errors="coerce").astype("float64")

    macd_line = ema(series, fast) - ema(series, slow)
    signal_line = ema(macd_line, signal)
    return MacdResult(
        macd=macd_line,
        signal=signal_line,
        histogram=macd_line - signal_line,
    )
