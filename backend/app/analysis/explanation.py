"""Plain-language descriptions of indicator observations.

Wording is intentionally cautious: observations about past data are never framed
as certain predictions or as instructions to trade.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from app.indicators import MacdResult


def _last(series: pd.Series | None) -> float | None:
    if series is None or len(series) == 0:
        return None
    value = series.iloc[-1]
    return None if pd.isna(value) else float(value)


def _format(value: float | None) -> str:
    return "unavailable" if value is None else f"{value:.2f}"


def describe_moving_averages(moving_averages: dict[str, pd.Series]) -> str:
    summary_parts = []
    for name, series in moving_averages.items():
        summary_parts.append(f"{name} is {_format(_last(series))}")
    if len(moving_averages) >= 2:
        values = list(moving_averages.values())
        short_last, long_last = _last(values[0]), _last(values[1])
        if short_last is not None and long_last is not None:
            relation = "above" if short_last > long_last else "below" if short_last < long_last else "equal to"
            summary_parts.append(
                f"the shorter average is {relation} the longer one, which describes the recent path of price"
            )
    return "; ".join(summary_parts) + ". Averages smooth past prices and do not guarantee what comes next."


def describe_rsi(value: float | None) -> str:
    if value is None:
        return "RSI is unavailable because there is not enough price history."
    if value >= 70:
        interpretation = "often called overbought, meaning recent gains were strong"
    elif value <= 30:
        interpretation = "often called oversold, meaning recent losses were strong"
    else:
        interpretation = "in the middle range, suggesting neither extreme recently"
    return f"RSI is {value:.1f}, {interpretation}. Extreme readings can persist and do not imply an immediate reversal."


def describe_macd(result: MacdResult) -> str:
    line, signal, histogram = _last(result.macd), _last(result.signal), _last(result.histogram)
    if histogram is None:
        return "MACD is unavailable because there is not enough price history."
    if histogram > 0:
        observation = "the MACD line is above its signal line"
    elif histogram < 0:
        observation = "the MACD line is below its signal line"
    else:
        observation = "the MACD line and its signal line are nearly equal"
    return (
        f"MACD is {_format(line)}, its signal line is {_format(signal)}, and the histogram is "
        f"{histogram:.4f}; {observation}. This describes recent momentum, not a certain buy or sell signal."
    )


def describe_levels(support_resistance: dict[str, Any]) -> str:
    supports = support_resistance.get("supports") or []
    resistances = support_resistance.get("resistances") or []
    if not supports and not resistances:
        return "No clear swing-based levels were found in this short sample."
    parts = []
    if supports:
        parts.append("possible support zones near " + ", ".join(f"{level:.2f}" for level in supports))
    if resistances:
        parts.append("possible resistance zones near " + ", ".join(f"{level:.2f}" for level in resistances))
    return "Clustered past swing points suggest " + " and ".join(parts) + ". These are observation zones, not guaranteed barriers."


def describe_patterns(pattern_data: dict[str, Any] | None) -> str:
    data = pattern_data or {}
    patterns = data.get("patterns") or []
    if not patterns:
        return "No candlestick patterns met the documented rules in this sample."
    names = [str(pattern.get("name", "unnamed")) for pattern in patterns[:3]]
    summary = ", ".join(names)
    if len(patterns) > 3:
        summary += f" and {len(patterns) - 3} more"
    return (
        f"Detected {len(patterns)} candlestick shape(s): {summary}. "
        "These are historical shapes and do not guarantee future price movements."
    )


def describe_volume(volume: dict[str, Any] | None) -> str:
    data = volume or {}
    detail = str(data.get("detail") or "")
    if data.get("observation") == "unavailable" or not detail:
        return detail or "Volume analysis is unavailable because volume is missing, zero, or non-finite."
    return detail


def describe_volatility(volatility: dict[str, Any] | None) -> str:
    data = volatility or {}
    detail = str(data.get("detail") or "")
    if data.get("classification") == "insufficient" or not detail:
        return detail or "Volatility is unclassified because there is not enough reliable history for this interval."
    return detail


def build_synthesis(
    moving_averages: dict[str, pd.Series],
    rsi_series: pd.Series,
    macd_result: MacdResult,
    trend: dict[str, Any],
    patterns: dict[str, Any] | None,
    volume: dict[str, Any] | None,
    volatility: dict[str, Any] | None,
) -> dict[str, str]:
    """Separate observations, leaning evidence, conflicts and data limitations."""
    direction = str(trend.get("direction", "sideways"))
    observations = [f"Trend in this sample is {direction.replace('_', ' ')}."]
    observations.append(f"RSI is {_format(_last(rsi_series))}.")
    histogram = _last(macd_result.histogram)
    observations.append(f"MACD histogram is {_format(histogram)}.")

    bullish: list[str] = []
    bearish: list[str] = []
    if direction == "uptrend":
        bullish.append("the shorter average is above the longer one and price is above it in past data")
    elif direction == "downtrend":
        bearish.append("the shorter average is below the longer one and price is below it in past data")

    if histogram is not None and histogram > 0:
        bullish.append("MACD line is above its signal line")
    elif histogram is not None and histogram < 0:
        bearish.append("MACD line is below its signal line")

    for pattern in (patterns or {}).get("patterns") or []:
        name = str(pattern.get("name", "unnamed pattern"))
        if pattern.get("direction") == "bullish":
            bullish.append(name)
        elif pattern.get("direction") == "bearish":
            bearish.append(name)

    volume_data = volume or {}
    observation = volume_data.get("observation")
    relation = str(volume_data.get("price_relation") or "")
    if observation in ("unusually_high", "above_average"):
        if "rose" in relation:
            bullish.append("price rose with above-average volume")
        elif "fell" in relation:
            bearish.append("price fell with above-average volume")
    if observation in ("unusually_low", "below_average"):
        observations.append("Participation was lighter than usual in the latest volume reading.")

    volatility_data = volatility or {}
    classification = volatility_data.get("classification")
    if classification != "insufficient":
        observations.append(
            f"Volatility on {volatility_data.get('interval', 'this interval')} candles is {classification}."
        )

    if bullish and bearish:
        conflicting = (
            "Bullish-leaning and bearish-leaning observations both appear, so the readings are "
            "mixed rather than conclusive."
        )
    else:
        conflicting = "No clear conflict between the main observations in this sample."

    data_quality: list[str] = []
    if len(rsi_series) < 15:
        data_quality.append("RSI has a short price history.")
    if observation == "unavailable":
        data_quality.append("Volume data is unavailable for this sample.")
    if classification == "insufficient":
        data_quality.append("Volatility is unclassified for this interval.")
    if not data_quality:
        data_quality.append("No major data gaps were detected, though short samples remain less reliable.")

    return {
        "observations": " ".join(observations),
        "bullish_evidence": (
            "; ".join(dict.fromkeys(bullish)) + ". These are past observations, not instructions."
            if bullish
            else "No clear bullish-leaning observations in this sample."
        ),
        "bearish_evidence": (
            "; ".join(dict.fromkeys(bearish)) + ". These are past observations, not instructions."
            if bearish
            else "No clear bearish-leaning observations in this sample."
        ),
        "conflicting_signals": conflicting,
        "data_quality": " ".join(data_quality),
    }


def build_explanations(
    moving_averages: dict[str, pd.Series],
    rsi_series: pd.Series,
    macd_result: MacdResult,
    support_resistance: dict[str, Any],
    trend: dict[str, Any],
    patterns: dict[str, Any] | None = None,
    volume: dict[str, Any] | None = None,
    volatility: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Build the explanation map returned by the analysis API."""
    explanations = {
        "moving_averages": describe_moving_averages(moving_averages),
        "rsi": describe_rsi(_last(rsi_series)),
        "macd": describe_macd(macd_result),
        "support_resistance": describe_levels(support_resistance),
        "trend": trend.get(
            "detail", "There is not enough price history to describe a trend."
        ),
        "patterns": describe_patterns(patterns),
        "volume": describe_volume(volume),
        "volatility": describe_volatility(volatility),
    }
    explanations.update(
        build_synthesis(
            moving_averages,
            rsi_series,
            macd_result,
            trend,
            patterns,
            volume,
            volatility,
        )
    )
    explanations["summary"] = (
        "These readings summarise historical price behaviour only, including volume, "
        "volatility and candlestick shapes. They may help you ask better questions and "
        "manage risk, but they are not guaranteed predictions and are not financial advice."
    )
    return explanations
