"""Educational interpretation of volume moving averages and relative volume."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from app.indicators import sma

METHOD = (
    "Volume MA is a simple moving average. Relative volume is volume / volume MA. "
    "Latest relative volume >= 2.0 is unusually high, >= 1.2 above average, "
    ">= 0.8 normal, > 0.5 below average, and <= 0.5 unusually low. Volume trend "
    "compares a short volume SMA with a longer one and the short SMA slope. Missing, "
    "zero or non-finite volume is reported as unavailable instead of producing a ratio."
)


def _series(values) -> pd.Series:
    series = values if isinstance(values, pd.Series) else pd.Series(values)
    numeric = pd.to_numeric(series, errors="coerce").astype("float64")
    return numeric.replace([np.inf, -np.inf], np.nan)


def _last_value(series: pd.Series) -> float | None:
    """Read the latest position only; never substitute an older finite value."""
    clean = _series(series)
    if clean.empty:
        return None
    value = float(clean.iloc[-1])
    return value if np.isfinite(value) else None


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(float(value), 6)


def _classify(relative: float) -> str:
    if relative >= 2.0:
        return "unusually_high"
    if relative >= 1.2:
        return "above_average"
    if relative >= 0.8:
        return "normal"
    if relative > 0.5:
        return "below_average"
    return "unusually_low"


def _volume_trend(volume: pd.Series) -> str:
    clean = _series(volume).dropna()
    if len(clean) < 4:
        return "insufficient"
    short_window = max(2, min(5, len(clean) // 3))
    long_window = max(short_window + 1, min(20, len(clean) // 2))
    if long_window >= len(clean):
        return "insufficient"

    short = sma(clean, short_window)
    long = sma(clean, long_window)
    short_last = _last_value(short)
    long_last = _last_value(long)
    short_previous = _last_value(short.iloc[:-1]) if len(short) > 1 else None
    if short_last is None or long_last is None or short_previous is None:
        return "insufficient"

    slope = short_last - short_previous
    if short_last > long_last and slope > 0:
        return "rising"
    if short_last < long_last and slope < 0:
        return "falling"
    return "sideways"


def _price_relation(frame, observation: str) -> str:
    if observation == "unavailable" or "close" not in getattr(frame, "columns", []):
        return "Price-volume relationship unavailable."
    closes = _series(frame["close"])
    if len(closes) < 2:
        return "Price-volume relationship unavailable."
    latest, previous = closes.iloc[-1], closes.iloc[-2]
    if not (np.isfinite(latest) and np.isfinite(previous)):
        return "Price-volume relationship unavailable."

    change = latest - previous
    direction = "rose" if change > 0 else "fell" if change < 0 else "was flat"
    if observation in ("unusually_high", "above_average"):
        participation = "above-average"
    elif observation in ("unusually_low", "below_average"):
        participation = "below-average"
    else:
        participation = "near-average"
    return f"Price {direction} with {participation} volume in this sample."


def analyze_volume(
    frame,
    volume_sma_series=None,
    relative_volume_series=None,
) -> dict[str, Any]:
    """Summarise the latest volume state without treating volume as a forecast."""
    unavailable = {
        "observation": "unavailable",
        "volume_ma": None,
        "relative_volume": None,
        "trend": "unavailable",
        "price_relation": "Price-volume relationship unavailable.",
        "method": METHOD,
        "detail": (
            "Volume is missing, zero, or non-finite in the available sample, so no ratio is "
            "calculated. No direction is implied."
        ),
    }
    if frame is None or "volume" not in getattr(frame, "columns", []):
        return unavailable

    volume = _series(frame["volume"])
    if volume.empty:
        return unavailable

    latest_volume = _last_value(volume)
    latest_average = _last_value(volume_sma_series)
    latest_relative = _last_value(relative_volume_series)
    if latest_volume is None or latest_volume <= 0:
        return unavailable
    if latest_average is None or latest_average <= 0:
        return unavailable
    if latest_relative is None:
        latest_relative = latest_volume / latest_average
    if not np.isfinite(latest_relative):
        return unavailable

    observation = _classify(latest_relative)
    trend = _volume_trend(volume)
    relation = _price_relation(frame, observation)
    labels = {
        "unusually_high": "unusually high",
        "above_average": "above average",
        "normal": "near its average",
        "below_average": "below average",
        "unusually_low": "unusually low",
    }
    detail = (
        f"Latest volume is {latest_volume:,.0f} against a {latest_average:,.0f} average "
        f"({latest_relative:.2f}x), which is {labels[observation]}. The volume trend is {trend}. "
        f"{relation} Volume confirms participation in past moves; it does not predict the next move."
    )
    return {
        "observation": observation,
        "volume_ma": _rounded(latest_average),
        "relative_volume": _rounded(latest_relative),
        "trend": trend,
        "price_relation": relation,
        "method": METHOD,
        "detail": detail,
    }
