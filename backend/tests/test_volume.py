"""Deterministic tests for volume indicators and educational volume analysis."""

import numpy as np
import pandas as pd
import pytest

from app.analysis import analyze_volume
from app.analysis.volume_analysis import METHOD, _classify
from app.indicators import relative_volume, volume_sma


def volume_frame(volumes, closes=None) -> pd.DataFrame:
    count = len(volumes)
    index = pd.date_range("2026-01-01", periods=count, freq="D")
    close_values = np.linspace(100.0, 101.0, count) if closes is None else closes
    return pd.DataFrame(
        {
            "open": close_values,
            "high": np.asarray(close_values, dtype=float) + 1.0,
            "low": np.asarray(close_values, dtype=float) - 1.0,
            "close": close_values,
            "volume": volumes,
        },
        index=index,
    )


def test_volume_sma_uses_documented_window():
    result = volume_sma([100, 200, 300, 400], window=2)
    assert np.isnan(result.iloc[0])
    assert result.iloc[1:].tolist() == pytest.approx([150.0, 250.0, 350.0])


def test_relative_volume_handles_zero_average():
    result = relative_volume([0, 0, 100, 100], window=2)
    assert np.isnan(result.iloc[:2]).all()
    assert result.iloc[2:].tolist() == pytest.approx([2.0, 1.0])


def test_volume_indicators_coerce_missing_and_non_finite_values():
    values = [100, float("inf"), "bad", 200]
    average = volume_sma(values, window=2)
    relative = relative_volume(values, window=2)
    assert np.isnan(average.to_numpy()).all()
    assert np.isnan(relative.to_numpy()).all()


@pytest.mark.parametrize("window", [0, -1, 2.5])
def test_invalid_volume_windows_raise(window):
    with pytest.raises(ValueError):
        volume_sma([1, 2, 3], window=window)


def test_analyze_volume_describes_normal_volume():
    frame = volume_frame([1000.0] * 30)
    result = analyze_volume(frame, volume_sma(frame["volume"], 20), relative_volume(frame["volume"], 20))
    assert result["observation"] == "normal"
    assert result["volume_ma"] == pytest.approx(1000.0)
    assert result["relative_volume"] == pytest.approx(1.0)
    assert result["trend"] == "sideways"
    assert "near its average" in result["detail"]
    assert "does not predict" in result["detail"]
    assert "volume / volume MA" in result["method"]


def test_analyze_volume_classifies_high_and_low_participation():
    high = volume_frame([1000.0] * 19 + [3000.0])
    low = volume_frame([1000.0] * 19 + [100.0], closes=np.linspace(101.0, 100.0, 20))
    high_result = analyze_volume(high, volume_sma(high["volume"], 20), relative_volume(high["volume"], 20))
    low_result = analyze_volume(low, volume_sma(low["volume"], 20), relative_volume(low["volume"], 20))
    assert high_result["observation"] == "unusually_high"
    assert high_result["relative_volume"] > 2.0
    assert low_result["observation"] == "unusually_low"
    assert low_result["relative_volume"] < 0.5
    assert "rose with above-average volume" in high_result["price_relation"]
    assert "fell with below-average volume" in low_result["price_relation"]


@pytest.mark.parametrize(
    "frame",
    [
        pd.DataFrame({"close": [100.0, 101.0]}),
        volume_frame([1000.0] * 19 + [0.0]),
        volume_frame([1000.0] * 19 + [float("nan")]),
        volume_frame([1000.0] * 19 + [float("inf")]),
        volume_frame([1000.0, 1000.0]),
    ],
)
def test_unavailable_volume_is_never_turning_into_a_ratio(frame):
    result = analyze_volume(frame)
    assert result["observation"] == "unavailable"
    assert result["trend"] == "unavailable"
    assert result["volume_ma"] is None
    assert result["relative_volume"] is None
    assert "no direction is implied" in result["detail"].lower()


def test_analyze_volume_accepts_none_frame():
    result = analyze_volume(None)
    assert result["observation"] == "unavailable"


@pytest.mark.parametrize(
    ("relative", "expected"),
    [
        (2.0, "unusually_high"),
        (1.2, "above_average"),
        (0.8, "normal"),
        (0.500001, "below_average"),
        (0.5, "unusually_low"),
    ],
)
def test_relative_volume_boundaries_match_documented_method(relative, expected):
    assert _classify(relative) == expected
    assert ">= 0.8 normal" in METHOD
    assert "<= 0.8 below average" not in METHOD
