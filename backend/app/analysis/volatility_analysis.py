"""Timeframe-aware volatility classification with deliberately cautious wording."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

# Approximate regular-session bars per year. These are documentation constants,
# not market data; they prevent different chart intervals from being treated alike.
PERIODS_PER_YEAR = {
    "1m": 98_280,   # 252 sessions x 390 minutes
    "5m": 19_656,   # 252 x 78
    "15m": 6_552,   # 252 x 26
    "30m": 3_276,   # 252 x 13
    "1h": 1_638,    # 252 x 6.5
    "4h": 409,      # 252 x 6.5 / 4, rounded; used for locally aggregated 4h candles
    "1d": 252,
    "1wk": 52,
    "1mo": 12,
}

MIN_CLASSIFICATION_SAMPLES = 30


def periods_for_interval(interval: str) -> int | None:
    """Return the annualization basis documented for a chart interval."""
    return PERIODS_PER_YEAR.get(str(interval).strip().lower())


def _method(interval: str, annualization: int | None) -> str:
    annual_text = (
        f"annualized with {annualization:,} {interval} bars per year (an approximation)"
        if annualization
        else "left unannualized because this interval basis is unknown"
    )
    return (
        "ATR = Wilder-smoothed max(high-low, |high-prev_close|, |low-prev_close|), "
        "seeded with the SMA of the first valid true-range window; missing or invalid "
        "ranges delay or restart the seed. "
        "ATR% = ATR / close x 100. Classification compares the latest ATR% with "
        "percentile ranks from this same interval's history: <= 33rd percentile is low, "
        "<= 66th is moderate, above that is high. At least "
        f"{MIN_CLASSIFICATION_SAMPLES} valid ATR% readings are required. "
        f"Historical volatility is the rolling sample standard deviation of log returns, {annual_text}. "
        "Values from different intervals are not directly comparable."
    )


def _as_float_series(values) -> pd.Series:
    series = values if isinstance(values, pd.Series) else pd.Series(values)
    numeric = pd.to_numeric(series, errors="coerce").astype("float64")
    return numeric.replace([np.inf, -np.inf], np.nan)


def _aligned_series(values, index) -> pd.Series:
    if isinstance(values, pd.Series) and len(values) == len(index):
        series = values.copy()
        series.index = index
    else:
        series = pd.Series(values, index=index)
    return _as_float_series(series)


def _last_value(series: pd.Series) -> float | None:
    """Read the latest position only; never substitute an older finite value."""
    if series.empty:
        return None
    value = float(series.iloc[-1])
    return value if np.isfinite(value) else None


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(float(value), 6)


def classify_atr_percent(series) -> str:
    """Classify the latest ATR% using percentile ranks within the supplied sample."""
    numeric = _as_float_series(series)
    latest = _last_value(numeric)
    clean = numeric.dropna()
    if latest is None or len(clean) < MIN_CLASSIFICATION_SAMPLES:
        return "insufficient"
    low_cut, high_cut = np.percentile(clean.to_numpy(), [33, 66])
    if latest <= low_cut:
        return "low"
    if latest <= high_cut:
        return "moderate"
    return "high"


def analyze_volatility(
    frame,
    atr_series,
    historical_volatility_series,
    interval: str = "1d",
) -> dict[str, Any]:
    """Summarise volatility for one interval without implying market direction."""
    normalized_interval = str(interval).strip().lower()
    annualization = periods_for_interval(normalized_interval)
    method = _method(normalized_interval, annualization)
    unavailable = {
        "interval": normalized_interval,
        "annualization_periods": annualization,
        "classification": "insufficient",
        "atr": None,
        "atr_percent": None,
        "historical_volatility": None,
        "method": method,
        "detail": (
            f"Volatility is unavailable for {normalized_interval} candles because price or ATR "
            "data is missing or invalid. Treat uncertainty as unclassified rather than low."
        ),
    }
    if frame is None or "close" not in getattr(frame, "columns", []):
        return unavailable

    index = frame.index
    close = _as_float_series(frame["close"])
    if close.empty:
        return unavailable
    last_close = _last_value(close)
    if last_close is None or last_close <= 0:
        return unavailable

    atr = _aligned_series(atr_series, index)
    atr_value = _last_value(atr)
    if atr_value is None or not np.isfinite(atr_value):
        return unavailable

    atr_percent = (atr / close.where(close > 0)) * 100.0
    atr_percent = atr_percent.replace([np.inf, -np.inf], np.nan)
    classification = classify_atr_percent(atr_percent)
    atr_percent_value = _last_value(atr_percent)
    hv_value = _last_value(_aligned_series(historical_volatility_series, index))

    if classification == "insufficient":
        detail = (
            f"On {normalized_interval} candles, ATR is {atr_value:.4f} but there are fewer than "
            f"{MIN_CLASSIFICATION_SAMPLES} valid ATR% readings, so volatility is not classified. "
            "Higher volatility would mean wider recent ranges and greater uncertainty, not a direction."
        )
    else:
        if hv_value is not None:
            hv_text = (
                f"{hv_value * 100:.2f}% annualized"
                if annualization
                else f"{hv_value:.4f} per bar"
            )
        else:
            hv_text = "unavailable"
        detail = (
            f"On {normalized_interval} candles, ATR is {atr_value:.4f} "
            f"({atr_percent_value:.2f}% of price) and historical volatility is {hv_text}. "
            f"That falls in the {classification} part of this interval's own ATR% history. "
            "Higher volatility means wider recent ranges and greater uncertainty, not a direction."
        )

    return {
        "interval": normalized_interval,
        "annualization_periods": annualization,
        "classification": classification,
        "atr": _rounded(atr_value),
        "atr_percent": _rounded(atr_percent_value),
        "historical_volatility": _rounded(hv_value),
        "method": method,
        "detail": detail,
    }
