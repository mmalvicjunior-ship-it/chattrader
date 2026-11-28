"""Deterministic tests for educational candlestick shape recognition."""

import pandas as pd
import pytest

from app.analysis import detect_patterns


def bar(
    open_price: float,
    close: float,
    high_pad: float = 0.5,
    low_pad: float | None = None,
) -> dict[str, float]:
    lower_pad = high_pad if low_pad is None else low_pad
    return {
        "open": open_price,
        "high": max(open_price, close) + high_pad,
        "low": min(open_price, close) - lower_pad,
        "close": close,
    }


def frame(*rows: dict[str, float]) -> pd.DataFrame:
    index = pd.date_range("2026-01-01", periods=len(rows), freq="D")
    return pd.DataFrame(list(rows), columns=["open", "high", "low", "close"], index=index)


def doji_frame() -> pd.DataFrame:
    return frame(bar(100, 101), bar(101, 100.5), {"open": 100, "high": 101, "low": 99, "close": 100.1})


def hammer_frame() -> pd.DataFrame:
    return frame(
        bar(99, 100),
        bar(100, 95),
        {"open": 95.2, "high": 95.6, "low": 90.0, "close": 95.5},
    )


def shooting_star_frame() -> pd.DataFrame:
    return frame(
        bar(94, 95),
        bar(95, 100),
        {"open": 100.2, "high": 106.0, "low": 99.9, "close": 100.0},
    )


def bullish_engulfing_frame() -> pd.DataFrame:
    return frame(
        bar(99, 100),
        {"open": 103, "high": 103.5, "low": 100.5, "close": 101},
        {"open": 100.8, "high": 104.5, "low": 100.5, "close": 104},
    )


def bearish_engulfing_frame() -> pd.DataFrame:
    return frame(
        bar(102, 101),
        {"open": 99, "high": 101.5, "low": 98.5, "close": 101},
        {"open": 101.2, "high": 101.5, "low": 98.0, "close": 98.5},
    )


def morning_star_frame() -> pd.DataFrame:
    return frame(
        {"open": 110, "high": 110.5, "low": 99.5, "close": 100},
        {"open": 101, "high": 101.3, "low": 100.3, "close": 100.5},
        {"open": 101, "high": 106.2, "low": 100.8, "close": 106},
    )


def evening_star_frame() -> pd.DataFrame:
    return frame(
        {"open": 100, "high": 110.5, "low": 99.5, "close": 110},
        {"open": 106, "high": 106.5, "low": 105.7, "close": 106.5},
        {"open": 106, "high": 106.2, "low": 103.8, "close": 104},
    )


def bullish_harami_frame() -> pd.DataFrame:
    return frame(
        bar(106, 105),
        {"open": 105, "high": 105.5, "low": 99.5, "close": 100},
        {"open": 100.2, "high": 102.3, "low": 100.0, "close": 102},
    )


def bearish_harami_frame() -> pd.DataFrame:
    return frame(
        bar(99, 100),
        {"open": 100, "high": 105.5, "low": 99.5, "close": 105},
        {"open": 104.5, "high": 104.8, "low": 101.8, "close": 102},
    )


@pytest.mark.parametrize(
    ("builder", "expected"),
    [
        (doji_frame, "Doji"),
        (hammer_frame, "Hammer"),
        (shooting_star_frame, "Shooting star"),
        (bullish_engulfing_frame, "Bullish engulfing"),
        (bearish_engulfing_frame, "Bearish engulfing"),
        (morning_star_frame, "Morning star"),
        (evening_star_frame, "Evening star"),
        (bullish_harami_frame, "Bullish harami"),
        (bearish_harami_frame, "Bearish harami"),
    ],
)
def test_every_documented_shape_is_detected(builder, expected):
    result = detect_patterns(builder())
    names = {pattern["name"] for pattern in result["patterns"]}
    assert expected in names


def test_detection_records_include_rules_and_cautious_explanations():
    result = detect_patterns(doji_frame())
    assert set(result) == {"patterns", "count", "method", "disclaimer"}
    assert result["count"] == len(result["patterns"])
    assert "body <= 10% of span" in result["method"]
    assert "do not guarantee" in result["disclaimer"]
    doji = next(pattern for pattern in result["patterns"] if pattern["name"] == "Doji")
    assert set(doji) == {"name", "time", "direction", "explanation", "strength", "rule"}
    assert doji["direction"] == "neutral"
    assert doji["strength"] in ("weak", "moderate", "strong")
    assert "does not guarantee" in doji["explanation"]


def test_strength_labels_follow_documented_thresholds():
    hammer = next(
        pattern for pattern in detect_patterns(hammer_frame())["patterns"]
        if pattern["name"] == "Hammer"
    )
    # Lower shadow is far more than 3x the body in this fixed fixture.
    assert hammer["strength"] == "strong"


def test_ordinary_candles_do_not_create_false_patterns():
    result = detect_patterns(frame(bar(100, 101, 0.4, 0.4), bar(101, 102, 0.4, 0.4), bar(102, 103, 0.4, 0.4)))
    assert result["count"] == 0
    assert result["patterns"] == []


def test_invalid_and_incomplete_candles_are_skipped():
    mixed = frame(
        {"open": 100.0, "high": float("inf"), "low": 99.0, "close": 101.0},
        {"open": "bad", "high": 102.0, "low": 99.0, "close": 101.0},
        {"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0},
        {"open": 102.0, "high": 99.0, "low": 98.0, "close": 101.0},
        bar(100, 101),
        bar(101, 102),
    )
    result = detect_patterns(mixed)
    assert result["patterns"] == []


def test_insufficient_frames_return_empty_results():
    assert detect_patterns(None)["patterns"] == []
    assert detect_patterns(pd.DataFrame(columns=["open", "high", "low"]))["patterns"] == []
    assert detect_patterns(pd.DataFrame(columns=["open", "high", "low", "close"]))["patterns"] == []


def test_pattern_cap_keeps_newest_detections():
    candles = [
        {"open": 100 + i, "high": 101 + i, "low": 99 + i, "close": 100.1 + i}
        for i in range(6)
    ]
    capped = detect_patterns(frame(*candles), max_patterns=2)
    assert capped["count"] == 2
    assert [pattern["name"] for pattern in capped["patterns"]] == ["Doji", "Doji"]
    assert capped["patterns"][0]["time"] > capped["patterns"][1]["time"]


def test_doji_is_detected_from_a_single_valid_candle():
    single = frame({"open": 100.0, "high": 100.6, "low": 99.5, "close": 100.05})
    result = detect_patterns(single)
    assert [pattern["name"] for pattern in result["patterns"]] == ["Doji"]


def test_duplicate_timestamps_keep_last_candle_and_do_not_duplicate_detections():
    duplicate_frame = pd.DataFrame(
        [
            {"open": 100.0, "high": 101.0, "low": 99.5, "close": 101.0},
            {"open": 101.0, "high": 102.0, "low": 100.5, "close": 102.0},
            {"open": 100.0, "high": 100.6, "low": 99.5, "close": 100.05},
            {"open": 100.0, "high": 100.7, "low": 99.4, "close": 100.02},
        ],
        index=pd.to_datetime(
            ["2026-05-01", "2026-05-02", "2026-05-03", "2026-05-03"]
        ),
    )
    result = detect_patterns(duplicate_frame)

    assert result["count"] == 1
    assert result["patterns"][0]["time"].startswith("2026-05-03")
    assert "last valid candle" in result["method"]


def test_star_middle_body_must_not_straddle_the_first_body_midpoint():
    morning = frame(
        {"open": 110.0, "high": 110.5, "low": 99.5, "close": 100.0},
        {"open": 104.0, "high": 106.3, "low": 103.7, "close": 106.0},
        {"open": 105.0, "high": 108.0, "low": 104.8, "close": 107.0},
    )
    evening = frame(
        {"open": 100.0, "high": 110.5, "low": 99.5, "close": 110.0},
        {"open": 106.0, "high": 106.3, "low": 103.7, "close": 104.0},
        {"open": 105.0, "high": 105.2, "low": 102.0, "close": 103.0},
    )

    assert "Morning star" not in {
        pattern["name"] for pattern in detect_patterns(morning)["patterns"]
    }
    assert "Evening star" not in {
        pattern["name"] for pattern in detect_patterns(evening)["patterns"]
    }


def test_invalid_pattern_limit_raises():
    with pytest.raises(ValueError):
        detect_patterns(doji_frame(), max_patterns=0)
