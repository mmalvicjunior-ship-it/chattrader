"""Volume-based indicator calculations.

All functions coerce non-numeric values and non-finite numbers to NaN so the API
can represent them as JSON ``null``. Zero denominators never produce a division
result; they become NaN and are reported as unavailable by the analysis layer.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from .moving_average import sma


def _as_float_series(values) -> pd.Series:
    series = values if isinstance(values, pd.Series) else pd.Series(values)
    numeric = pd.to_numeric(series, errors="coerce").astype("float64")
    return numeric.replace([np.inf, -np.inf], np.nan)


def _check_window(window: int, name: str = "window") -> None:
    if not isinstance(window, int) or isinstance(window, bool) or window < 1:
        raise ValueError(f"{name} must be a positive integer.")


def volume_sma(values, window: int = 20) -> pd.Series:
    """Simple moving average of volume; first ``window - 1`` values are undefined."""
    _check_window(window)
    return sma(_as_float_series(values), window)


def relative_volume(values, window: int = 20) -> pd.Series:
    """Volume divided by its own moving average; zero averages yield NaN."""
    _check_window(window)
    volume = _as_float_series(values)
    average = sma(volume, window)
    return volume / average.replace(0.0, np.nan)
