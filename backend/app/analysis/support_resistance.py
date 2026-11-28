"""Simple swing-point clustering for potential support/resistance zones.

These are observed historical price levels, not guaranteed barriers or targets.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

METHOD = (
    "Recent swing highs and lows are grouped into clusters within 1% of the last "
    "close; clusters below price are labelled support and above price resistance."
)


def _cluster_levels(levels: list[float], tolerance: float) -> list[float]:
    clusters: list[list[float]] = []
    for level in sorted(levels):
        if clusters and abs(level - clusters[-1][-1]) <= tolerance:
            clusters[-1].append(level)
        else:
            clusters.append([level])
    return [float(np.mean(cluster)) for cluster in clusters]


def find_support_resistance(
    frame: pd.DataFrame,
    window: int = 5,
    tolerance_pct: float = 1.0,
    max_levels: int = 3,
) -> dict:
    """Return clustered support and resistance levels from swing points."""
    if frame.empty or "high" not in frame or "low" not in frame:
        return {"supports": [], "resistances": [], "method": METHOD}

    highs = frame["high"].astype(float)
    lows = frame["low"].astype(float)
    closes = frame["close"].astype(float)
    last_close = float(closes.iloc[-1])

    if len(frame) < 7:
        return {"supports": [], "resistances": [], "method": METHOD}

    effective_window = max(2, min(window, max(2, len(frame) // 6)))
    rolling_high = highs.rolling(effective_window, center=True, min_periods=1).max()
    rolling_low = lows.rolling(effective_window, center=True, min_periods=1).min()

    swing_highs = highs[np.isclose(highs, rolling_high, rtol=0.0, atol=1e-6)].tolist()
    swing_lows = lows[np.isclose(lows, rolling_low, rtol=0.0, atol=1e-6)].tolist()

    tolerance = max(last_close * (tolerance_pct / 100.0), 1e-6)
    all_supports = _cluster_levels([level for level in swing_lows if level < last_close], tolerance)
    all_resistances = _cluster_levels(
        [level for level in swing_highs if level > last_close], tolerance
    )

    supports = sorted(all_supports, reverse=True)[:max_levels]
    resistances = sorted(all_resistances)[:max_levels]
    return {
        "supports": [round(level, 4) for level in supports],
        "resistances": [round(level, 4) for level in resistances],
        "method": METHOD,
    }
