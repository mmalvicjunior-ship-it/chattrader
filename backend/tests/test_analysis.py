"""Tests for analysis calculations and service orchestration."""

import numpy as np
import pandas as pd
import pytest

from app.analysis import analyze_trend, build_explanations, find_support_resistance
from app.data import generate_demo_data
from app.services.analysis_service import build_analysis


def make_frame(values: list[float] | np.ndarray) -> pd.DataFrame:
    closes = np.asarray(values, dtype=float)
    index = pd.date_range("2026-01-01", periods=len(closes), freq="D")
    return pd.DataFrame(
        {
            "open": closes - 0.5,
            "high": closes + 2.0,
            "low": closes - 2.0,
            "close": closes,
            "volume": np.full(len(closes), 1000.0),
        },
        index=index,
    )


def test_support_resistance_returns_clustered_levels():
    frame = make_frame([100, 105, 95, 108, 98, 110, 100, 106, 96, 109])
    result = find_support_resistance(frame)
    assert set(result) == {"supports", "resistances", "method"}
    last_close = frame["close"].iloc[-1]
    assert all(level < last_close for level in result["supports"])
    assert all(level > last_close for level in result["resistances"])
    assert len(result["supports"]) <= 3 and len(result["resistances"]) <= 3


def test_support_resistance_handles_short_frame():
    result = find_support_resistance(make_frame([100, 101]))
    assert result["supports"] == [] and result["resistances"] == []


def test_trend_classification_on_clear_series():
    up = analyze_trend(make_frame(np.linspace(100, 160, 120)))
    down = analyze_trend(make_frame(np.linspace(160, 100, 120)))
    assert up["direction"] == "uptrend"
    assert down["direction"] == "downtrend"
    assert "not a forecast" in up["detail"]


def test_explanations_are_cautious_and_complete():
    frame = generate_demo_data("TEST", "1d", "6mo", count=120)
    analysis = build_analysis(frame)
    assert set(analysis["explanations"]) >= {
        "moving_averages",
        "rsi",
        "macd",
        "support_resistance",
        "trend",
        "patterns",
        "volume",
        "volatility",
        "observations",
        "bullish_evidence",
        "bearish_evidence",
        "conflicting_signals",
        "data_quality",
        "summary",
    }
    assert "not guaranteed predictions" in analysis["explanations"]["summary"]
    assert "not a forecast" in analysis["explanations"]["trend"]


def test_service_output_lengths_match_price_history():
    frame = generate_demo_data("TEST", "1d", "6mo", count=150)
    result = build_analysis(frame)
    expected = len(frame)
    assert len(result["rsi"]) == expected
    assert len(result["macd"]["macd"]) == expected
    assert all(len(points) == expected for points in result["moving_averages"].values())
    assert result["trend"]["direction"] in ("uptrend", "downtrend", "sideways")


def test_service_handles_very_short_history():
    result = build_analysis(make_frame([100, 101, 102, 103]))
    assert result["trend"]["direction"] in ("uptrend", "downtrend", "sideways")
    assert all(len(points) == 4 for points in result["moving_averages"].values())


@pytest.mark.parametrize("length", [10, 30, 120])
def test_analysis_never_emits_nan(length):
    frame = generate_demo_data("NANTEST", "1d", "1mo", count=length)
    result = build_analysis(frame)
    points = (
        result["rsi"]
        + result["macd"]["macd"]
        + result["macd"]["signal"]
        + result["macd"]["histogram"]
        + [point for series in result["moving_averages"].values() for point in series]
    )
    assert all(point["value"] is None or np.isfinite(point["value"]) for point in points)


def test_service_preserves_existing_fields_and_adds_phase_three_fields():
    frame = generate_demo_data("TEST", "1d", "6mo", count=120)
    result = build_analysis(frame)
    assert {
        "moving_averages",
        "rsi",
        "macd",
        "support_resistance",
        "trend",
        "explanations",
        "summary",
    } <= set(result)
    assert {
        "patterns",
        "volume",
        "volatility",
        "volume_ma",
        "relative_volume",
        "atr",
        "historical_volatility",
    } <= set(result)
    assert result["patterns"]["count"] == len(result["patterns"]["patterns"])
    assert result["patterns"]["count"] <= 25
    assert result["volume"]["observation"] in (
        "unusually_high",
        "above_average",
        "normal",
        "below_average",
        "unusually_low",
        "unavailable",
    )
    assert result["volatility"]["interval"] == "1d"
    assert "not directly comparable" in result["volatility"]["method"]


def test_new_service_series_match_history_and_are_finite():
    frame = generate_demo_data("TEST", "1d", "6mo", count=150)
    result = build_analysis(frame)
    expected = len(frame)
    for key in ("volume_ma", "relative_volume", "atr", "historical_volatility"):
        assert len(result[key]) == expected
        assert all(
            point["value"] is None or np.isfinite(point["value"]) for point in result[key]
        )


def test_service_volatility_uses_interval_specific_annualization():
    frame = generate_demo_data("TEST", "1d", "6mo", count=120)
    daily = build_analysis(frame, interval="1d")
    weekly = build_analysis(frame, interval="1wk")
    assert daily["volatility"]["annualization_periods"] == 252
    assert weekly["volatility"]["annualization_periods"] == 52
    assert daily["volatility"]["historical_volatility"] != weekly["volatility"]["historical_volatility"]
    assert daily["volatility"]["interval"] == "1d"
    assert weekly["volatility"]["interval"] == "1wk"


def test_service_reports_unavailable_volume_without_non_finite_points():
    frame = make_frame(np.linspace(100, 130, 80))
    frame.loc[frame.index[-1], "volume"] = np.inf
    result = build_analysis(frame)
    assert result["volume"]["observation"] == "unavailable"
    assert result["volume"]["relative_volume"] is None
    for key in ("volume_ma", "relative_volume"):
        assert all(
            point["value"] is None or np.isfinite(point["value"]) for point in result[key]
        )
