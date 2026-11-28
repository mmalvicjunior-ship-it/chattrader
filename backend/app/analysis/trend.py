"""Rule-based trend classification with deliberately cautious language."""

from __future__ import annotations

import pandas as pd

from app.indicators import sma

VALID_DIRECTIONS = ("uptrend", "downtrend", "sideways")


def analyze_trend(
    frame: pd.DataFrame, short_window: int = 20, long_window: int = 50
) -> dict:
    """Classify the recent sample as uptrend, downtrend, or sideways."""
    if frame.empty or "close" not in frame or len(frame) < 4:
        return {
            "direction": "sideways",
            "detail": "Not enough history to describe a trend. This is not a forecast.",
        }

    closes = frame["close"].astype(float)
    short = max(2, min(short_window, len(closes) // 3))
    long = max(short + 1, min(long_window, len(closes) - 1))
    if long >= len(closes):
        long = len(closes) - 1

    short_sma = sma(closes, short)
    long_sma = sma(closes, long)
    latest = float(closes.iloc[-1])
    short_value = float(short_sma.iloc[-1])
    long_value = float(long_sma.iloc[-1])

    slope_length = max(2, min(5, short))
    short_slope = short_value - float(short_sma.iloc[-slope_length])
    long_slope = long_value - float(long_sma.iloc[-slope_length])

    if short_value > long_value and short_slope > 0 and latest > short_value:
        direction = "uptrend"
        observation = (
            f"the {short}-period average is above the {long}-period average and rising, "
            "while price is above the shorter average"
        )
    elif short_value < long_value and short_slope < 0 and latest < short_value:
        direction = "downtrend"
        observation = (
            f"the {short}-period average is below the {long}-period average and falling, "
            "while price is below the shorter average"
        )
    else:
        direction = "sideways"
        observation = (
            f"the {short}- and {long}-period averages and recent price do not all agree"
        )

    detail = (
        f"In this historical sample, {observation}. That resembles a {direction}, "
        "but conditions can change and this is not a forecast."
    )
    return {"direction": direction, "detail": detail}


def trend_slope_description(frame: pd.DataFrame, window: int = 20) -> str:
    """Optional helper used by plain-language summaries."""
    if frame.empty or "close" not in frame:
        return "There is not enough price history to describe the slope."
    closes = frame["close"].astype(float)
    effective = max(2, min(window, len(closes) // 3))
    average = sma(closes, effective).dropna()
    if len(average) < 2:
        return "There is not enough price history to describe the slope."
    change = float(average.iloc[-1]) - float(average.iloc[-2])
    verb = "rising" if change > 0 else "falling" if change < 0 else "flat"
    return f"The {effective}-period average is {verb} over the latest bar."
