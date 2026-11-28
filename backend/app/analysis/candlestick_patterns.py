"""Rule-based recognition of common educational candlestick shapes.

Every rule uses only OHLC geometry from the supplied frame. Invalid or incomplete
candles are skipped, context-dependent shapes require prior bars, and every result
carries an explicit non-prediction disclaimer.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np

PATTERN_DISCLAIMER = (
    "Candlestick shapes describe past OHLC geometry only; they do not guarantee "
    "future price movements."
)

METHOD = (
    "Rules use body = |close-open|, span = high-low, upper = high-max(open,close), "
    "lower = min(open,close)-low. Doji: body <= 10% of span from one valid candle. "
    "Hammer/shooting star: body <= 35% of span, dominant shadow >= 2x body, opposite "
    "shadow <= 0.5x body, with two prior closes trending against the shape. "
    "Engulfing/harami use two valid candles; stars use three, with the small middle "
    "body wholly in the lower or upper half of the first body. Invalid, non-finite or "
    "incomplete candles are skipped. Duplicate timestamps keep the last valid candle, "
    "then candles are sorted chronologically. Strength labels come only from "
    "documented body/shadow ratio thresholds."
)

_EPS = 1e-9


@dataclass(frozen=True)
class _Candle:
    time: str
    open: float
    high: float
    low: float
    close: float
    body: float
    span: float
    upper: float
    lower: float

    @property
    def bullish(self) -> bool:
        return self.close > self.open

    @property
    def bearish(self) -> bool:
        return self.close < self.open


def _clean_candles(frame) -> list[_Candle]:
    required = {"open", "high", "low", "close"}
    if frame is None or not required.issubset(getattr(frame, "columns", [])):
        return []

    candles_by_time: dict[str, _Candle] = {}
    for timestamp, row in frame.iterrows():
        try:
            open_price = float(row["open"])
            high = float(row["high"])
            low = float(row["low"])
            close = float(row["close"])
        except (TypeError, ValueError):
            continue

        values = (open_price, high, low, close)
        if not all(np.isfinite(value) for value in values):
            continue
        span = high - low
        if span <= _EPS:
            continue
        if high < max(open_price, close) - _EPS or low > min(open_price, close) + _EPS:
            continue

        try:
            time = datetime.fromisoformat(str(timestamp)).isoformat()
        except ValueError:
            time = str(timestamp)

        candles_by_time[time] = _Candle(
            time=time,
            open=open_price,
            high=high,
            low=low,
            close=close,
            body=abs(close - open_price),
            span=span,
            upper=high - max(open_price, close),
            lower=min(open_price, close) - low,
        )
    return [candles_by_time[key] for key in sorted(candles_by_time)]


def _ratio(value: float, denominator: float) -> float:
    return value / denominator if denominator > _EPS else 0.0


def _strength(value: float, moderate: float, strong: float) -> str:
    if value >= strong:
        return "strong"
    if value >= moderate:
        return "moderate"
    return "weak"


def _record(
    name: str,
    direction: str,
    candle: _Candle,
    rule: str,
    explanation: str,
    strength: str | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "time": candle.time,
        "direction": direction,
        "explanation": f"{explanation} This historical shape does not guarantee future price movements.",
        "strength": strength,
        "rule": rule,
    }


def detect_doji(candles: list[_Candle], index: int) -> dict[str, Any] | None:
    candle = candles[index]
    ratio = _ratio(candle.body, candle.span)
    if ratio > 0.10:
        return None
    if ratio <= 0.03:
        strength = "strong"
    elif ratio <= 0.07:
        strength = "moderate"
    else:
        strength = "weak"
    return _record(
        "Doji",
        "neutral",
        candle,
        "body / span <= 0.10",
        f"The body is only {ratio:.1%} of the candle range, so buying and selling pressure looked balanced during this candle.",
        strength,
    )


def detect_hammer(candles: list[_Candle], index: int) -> dict[str, Any] | None:
    if index < 2:
        return None
    if not (candles[index - 2].close > candles[index - 1].close):
        return None
    candle = candles[index]
    if candle.body <= _EPS:
        return None
    body_ratio = _ratio(candle.body, candle.span)
    lower_ratio = _ratio(candle.lower, candle.body)
    if body_ratio <= 0.35 and lower_ratio >= 2.0 and candle.upper <= 0.5 * candle.body:
        return _record(
            "Hammer",
            "bullish",
            candle,
            "body/span <= 0.35, lower shadow >= 2x body, upper shadow <= 0.5x body, prior two closes down",
            f"After two lower closes, prices traded well below the close and recovered; the body was {body_ratio:.1%} of the range.",
            _strength(lower_ratio, 2.0, 3.0),
        )
    return None


def detect_shooting_star(candles: list[_Candle], index: int) -> dict[str, Any] | None:
    if index < 2:
        return None
    if not (candles[index - 2].close < candles[index - 1].close):
        return None
    candle = candles[index]
    if candle.body <= _EPS:
        return None
    body_ratio = _ratio(candle.body, candle.span)
    upper_ratio = _ratio(candle.upper, candle.body)
    if body_ratio <= 0.35 and upper_ratio >= 2.0 and candle.lower <= 0.5 * candle.body:
        return _record(
            "Shooting star",
            "bearish",
            candle,
            "body/span <= 0.35, upper shadow >= 2x body, lower shadow <= 0.5x body, prior two closes up",
            f"After two higher closes, prices traded well above the close and fell back; the body was {body_ratio:.1%} of the range.",
            _strength(upper_ratio, 2.0, 3.0),
        )
    return None


def detect_bullish_engulfing(candles: list[_Candle], index: int) -> dict[str, Any] | None:
    if index < 1:
        return None
    previous, candle = candles[index - 1], candles[index]
    if previous.body <= _EPS or candle.body <= _EPS:
        return None
    if (
        previous.bearish
        and candle.bullish
        and candle.open <= previous.close + _EPS
        and candle.close >= previous.open - _EPS
        and candle.body > previous.body + _EPS
    ):
        ratio = _ratio(candle.body, previous.body)
        return _record(
            "Bullish engulfing",
            "bullish",
            candle,
            "prior bearish, current bullish, current body fully covers prior body and is larger",
            f"The current positive body is {ratio:.2f}x the prior negative body and covers its full range.",
            _strength(ratio, 1.3, 2.0),
        )
    return None


def detect_bearish_engulfing(candles: list[_Candle], index: int) -> dict[str, Any] | None:
    if index < 1:
        return None
    previous, candle = candles[index - 1], candles[index]
    if previous.body <= _EPS or candle.body <= _EPS:
        return None
    if (
        previous.bullish
        and candle.bearish
        and candle.open >= previous.close - _EPS
        and candle.close <= previous.open + _EPS
        and candle.body > previous.body + _EPS
    ):
        ratio = _ratio(candle.body, previous.body)
        return _record(
            "Bearish engulfing",
            "bearish",
            candle,
            "prior bullish, current bearish, current body fully covers prior body and is larger",
            f"The current negative body is {ratio:.2f}x the prior positive body and covers its full range.",
            _strength(ratio, 1.3, 2.0),
        )
    return None


def detect_bullish_harami(candles: list[_Candle], index: int) -> dict[str, Any] | None:
    if index < 1:
        return None
    previous, candle = candles[index - 1], candles[index]
    if previous.body <= _EPS or candle.body <= _EPS:
        return None
    if (
        previous.bearish
        and candle.bullish
        and candle.open >= previous.close - _EPS
        and candle.close <= previous.open + _EPS
        and candle.body <= 0.5 * previous.body + _EPS
    ):
        ratio = _ratio(previous.body, candle.body)
        return _record(
            "Bullish harami",
            "bullish",
            candle,
            "prior bearish, current bullish body inside prior body and <= 50% of its size",
            f"The current positive body sits inside the prior negative body and is {1 / ratio:.1%} of its size.",
            _strength(ratio, 2.0, 4.0),
        )
    return None


def detect_bearish_harami(candles: list[_Candle], index: int) -> dict[str, Any] | None:
    if index < 1:
        return None
    previous, candle = candles[index - 1], candles[index]
    if previous.body <= _EPS or candle.body <= _EPS:
        return None
    if (
        previous.bullish
        and candle.bearish
        and candle.open <= previous.close + _EPS
        and candle.close >= previous.open - _EPS
        and candle.body <= 0.5 * previous.body + _EPS
    ):
        ratio = _ratio(previous.body, candle.body)
        return _record(
            "Bearish harami",
            "bearish",
            candle,
            "prior bullish, current bearish body inside prior body and <= 50% of its size",
            f"The current negative body sits inside the prior positive body and is {1 / ratio:.1%} of its size.",
            _strength(ratio, 2.0, 4.0),
        )
    return None


def detect_morning_star(candles: list[_Candle], index: int) -> dict[str, Any] | None:
    if index < 2:
        return None
    first, middle, last = candles[index - 2], candles[index - 1], candles[index]
    if not first.bearish or first.body <= _EPS or middle.body > 0.3 * first.body + _EPS:
        return None
    midpoint = (first.open + first.close) / 2.0
    if max(middle.open, middle.close) > midpoint + _EPS:
        return None
    if not last.bullish or last.body <= _EPS or last.close < midpoint - _EPS:
        return None
    ratio = _ratio(last.body, first.body)
    return _record(
        "Morning star",
        "bullish",
        last,
        "three candles: bearish, small middle body in lower half, bullish close >= midpoint of first body",
        f"A small middle candle followed a negative candle and the last close regained {ratio:.0%} of the first body's size.",
        _strength(ratio, 0.5, 0.8),
    )


def detect_evening_star(candles: list[_Candle], index: int) -> dict[str, Any] | None:
    if index < 2:
        return None
    first, middle, last = candles[index - 2], candles[index - 1], candles[index]
    if not first.bullish or first.body <= _EPS or middle.body > 0.3 * first.body + _EPS:
        return None
    midpoint = (first.open + first.close) / 2.0
    if min(middle.open, middle.close) < midpoint - _EPS:
        return None
    if not last.bearish or last.body <= _EPS or last.close > midpoint + _EPS:
        return None
    ratio = _ratio(last.body, first.body)
    return _record(
        "Evening star",
        "bearish",
        last,
        "three candles: bullish, small middle body in upper half, bearish close <= midpoint of first body",
        f"A small middle candle followed a positive candle and the last close gave back {ratio:.0%} of the first body's size.",
        _strength(ratio, 0.5, 0.8),
    )


_DETECTORS = (
    ("Doji", detect_doji, 1),
    ("Hammer", detect_hammer, 3),
    ("Shooting star", detect_shooting_star, 3),
    ("Bullish engulfing", detect_bullish_engulfing, 2),
    ("Bearish engulfing", detect_bearish_engulfing, 2),
    ("Morning star", detect_morning_star, 3),
    ("Evening star", detect_evening_star, 3),
    ("Bullish harami", detect_bullish_harami, 2),
    ("Bearish harami", detect_bearish_harami, 2),
)


def detect_patterns(frame, max_patterns: int = 25) -> dict[str, Any]:
    """Return newest-first pattern detections from a valid OHLC frame."""
    if not isinstance(max_patterns, int) or isinstance(max_patterns, bool) or max_patterns < 1:
        raise ValueError("max_patterns must be a positive integer.")

    candles = _clean_candles(frame)
    detections: list[dict[str, Any]] = []
    for index in range(len(candles)):
        for _name, detector, required in _DETECTORS:
            if index + 1 < required:
                continue
            detection = detector(candles, index)
            if detection is not None:
                detections.append(detection)

    detections.sort(key=lambda item: item["time"], reverse=True)
    returned = detections[:max_patterns]
    return {
        "patterns": returned,
        "count": len(returned),
        "method": METHOD,
        "disclaimer": PATTERN_DISCLAIMER,
    }
