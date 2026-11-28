"""Orchestration of indicator and analysis calculations for the API."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd

from app.analysis import (
    analyze_trend,
    analyze_volatility,
    analyze_volume,
    build_explanations,
    detect_patterns,
    find_support_resistance,
    periods_for_interval,
)
from app.indicators import (
    atr,
    ema,
    historical_volatility,
    macd,
    relative_volume,
    rsi,
    sma,
    volume_sma,
)


def series_to_points(series: pd.Series, index: pd.Index | None = None) -> list[dict[str, Any]]:
    """Convert a Pandas series to JSON-ready {time, value} points."""
    source_index = index if index is not None else series.index
    points: list[dict[str, Any]] = []
    for timestamp, value in zip(source_index, series):
        numeric = float(value)
        points.append(
            {
                "time": datetime.fromisoformat(str(timestamp)).isoformat(),
                "value": round(numeric, 6) if np.isfinite(numeric) else None,
            }
        )
    return points


def build_analysis(frame: pd.DataFrame, interval: str = "1d") -> dict[str, Any]:
    """Compute all educational analysis outputs for one OHLCV frame."""
    close = frame["close"].astype(float)
    length = len(close)

    short_window = min(20, max(5, length // 4))
    long_window = min(50, max(short_window + 1, length // 2))
    rsi_period = min(14, max(2, length // 4))
    fast, slow, signal = (12, 26, 9) if length >= 30 else (5, 12, 3)
    volume_window = min(20, max(5, length // 4))
    atr_period = min(14, max(5, length // 4))
    hv_window = min(20, max(5, length // 4))
    annualization = periods_for_interval(interval)

    volume = (
        frame["volume"].astype(float)
        if "volume" in frame.columns
        else pd.Series([0.0] * length, index=frame.index)
    )

    ma_series = {
        f"SMA {short_window}": sma(close, short_window),
        f"SMA {long_window}": sma(close, long_window),
        f"EMA {short_window}": ema(close, short_window),
    }
    rsi_series = rsi(close, rsi_period)
    macd_result = macd(close, fast=fast, slow=slow, signal=signal)
    levels = find_support_resistance(frame)
    trend = analyze_trend(frame, short_window=short_window, long_window=long_window)

    volume_sma_series = volume_sma(volume, volume_window)
    relative_volume_series = relative_volume(volume, volume_window)
    atr_series = atr(frame, atr_period)
    historical_volatility_series = historical_volatility(
        close, hv_window, periods_per_year=annualization
    )
    patterns = detect_patterns(frame)
    volume_info = analyze_volume(frame, volume_sma_series, relative_volume_series)
    volatility_info = analyze_volatility(
        frame, atr_series, historical_volatility_series, interval
    )

    explanations = build_explanations(
        ma_series,
        rsi_series,
        macd_result,
        levels,
        trend,
        patterns,
        volume_info,
        volatility_info,
    )

    return {
        "moving_averages": {
            name: series_to_points(series) for name, series in ma_series.items()
        },
        "rsi": series_to_points(rsi_series),
        "macd": {
            "macd": series_to_points(macd_result.macd),
            "signal": series_to_points(macd_result.signal),
            "histogram": series_to_points(macd_result.histogram),
        },
        "support_resistance": levels,
        "trend": trend,
        "patterns": patterns,
        "volume": volume_info,
        "volatility": volatility_info,
        "volume_ma": series_to_points(volume_sma_series),
        "relative_volume": series_to_points(relative_volume_series),
        "atr": series_to_points(atr_series),
        "historical_volatility": series_to_points(historical_volatility_series),
        "explanations": explanations,
        "summary": explanations["summary"],
    }
