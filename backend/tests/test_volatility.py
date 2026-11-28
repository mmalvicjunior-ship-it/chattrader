"""Deterministic tests for timeframe-aware volatility calculations."""

import numpy as np
import pandas as pd
import pytest

from app.analysis import analyze_volatility, classify_atr_percent, periods_for_interval
from app.indicators import atr, historical_volatility, true_range
import app.indicators.volatility as volatility_module


def price_frame(count: int = 60) -> pd.DataFrame:
    index = pd.date_range("2026-01-01", periods=count, freq="D")
    close = 100.0 + np.arange(count, dtype=float) * 0.4 + np.sin(np.arange(count)) * 1.5
    return pd.DataFrame(
        {
            "open": close - 0.2,
            "high": close + 1.2,
            "low": close - 1.4,
            "close": close,
        },
        index=index,
    )


def test_true_range_uses_high_low_and_gaps():
    frame = pd.DataFrame(
        {
            "high": [101.0, 103.0, 102.0],
            "low": [99.0, 101.0, 99.5],
            "close": [100.0, 102.0, 101.0],
        }
    )
    result = true_range(frame)
    assert result.iloc[:3].tolist() == pytest.approx([2.0, 3.0, 2.5])


def test_true_range_requires_ohlc_columns():
    with pytest.raises(ValueError):
        true_range(pd.DataFrame({"high": [1], "low": [0]}))


def test_atr_uses_wilder_minimum_period():
    result = atr(price_frame(30), period=14)
    assert np.isnan(result.iloc[:13]).all()
    assert np.isfinite(result.iloc[13:]).all()


def test_atr_uses_sma_seed_and_wilder_recursion():
    frame = pd.DataFrame(
        {
            "open": [100.0, 101.0, 100.0, 102.0, 101.0],
            "high": [103.0, 106.0, 104.0, 110.0, 107.0],
            "low": [98.0, 99.0, 98.0, 100.0, 99.0],
            "close": [102.0, 99.0, 103.0, 104.0, 106.0],
        },
        index=pd.date_range("2026-04-01", periods=5, freq="D"),
    )
    result = atr(frame, period=3)

    assert result.iloc[:2].isna().all()
    assert result.iloc[2] == pytest.approx(6.0)
    assert result.iloc[3] == pytest.approx((6.0 * 2 + 10.0) / 3)
    assert result.iloc[4] == pytest.approx((((6.0 * 2 + 10.0) / 3) * 2 + 8.0) / 3)


def test_atr_is_undefined_with_insufficient_history():
    result = atr(price_frame(2), period=3)
    assert result.isna().all()


def test_atr_handles_missing_ranges_and_reseeds(monkeypatch):
    frame = price_frame(7)
    ranges = pd.Series(
        [4.0, 6.0, 8.0, np.nan, 10.0, 12.0, 14.0],
        index=frame.index,
    )
    monkeypatch.setattr(volatility_module, "true_range", lambda _frame: ranges)
    result = atr(frame, period=3)

    assert result.iloc[2] == pytest.approx(6.0)
    assert result.iloc[3:6].isna().all()
    assert result.iloc[6] == pytest.approx(12.0)


def test_historical_volatility_annualization_uses_interval_basis():
    close = price_frame(45)["close"]
    per_bar = historical_volatility(close, window=20)
    daily = historical_volatility(close, window=20, periods_per_year=252)
    assert np.isnan(per_bar.iloc[:19]).all()
    assert daily.iloc[-1] == pytest.approx(per_bar.iloc[-1] * np.sqrt(252))


def test_historical_volatility_rejects_non_positive_and_non_finite_prices():
    close = [100.0, 0.0, -5.0, np.nan, np.inf] + [100.0 + i for i in range(20)]
    result = historical_volatility(close, window=20, periods_per_year=252)
    assert np.isnan(result.iloc[-1])


@pytest.mark.parametrize(
    ("interval", "expected"),
    [
        ("1m", 98_280),
        ("5m", 19_656),
        ("15m", 6_552),
        ("30m", 3_276),
        ("1h", 1_638),
        ("1D", 252),
        ("1wk", 52),
        ("1mo", 12),
        ("3s", None),
    ],
)
def test_interval_annualization_map(interval, expected):
    assert periods_for_interval(interval) == expected


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (list(range(30, 0, -1)), "low"),
        (list(range(0, 15)) + list(range(16, 30)) + [15], "moderate"),
        (list(range(30)), "high"),
        (list(range(29)), "insufficient"),
        (list(range(30)) + [np.nan], "insufficient"),
    ],
)
def test_atr_percent_classification_uses_same_interval_history(values, expected):
    assert classify_atr_percent(values) == expected


def test_volatility_summary_is_timeframe_aware_and_not_comparable():
    frame = price_frame()
    close = frame["close"]
    atr_series = atr(frame, 14)
    daily = analyze_volatility(frame, atr_series, historical_volatility(close, 20, 252), "1d")
    hourly = analyze_volatility(frame, atr_series, historical_volatility(close, 20, 1638), "1h")

    assert daily["interval"] == "1d"
    assert daily["annualization_periods"] == 252
    assert hourly["interval"] == "1h"
    assert hourly["annualization_periods"] == 1_638
    assert daily["classification"] in ("low", "moderate", "high")
    assert hourly["historical_volatility"] == pytest.approx(
        daily["historical_volatility"] * np.sqrt(1638 / 252), rel=1e-4
    )
    assert "different intervals are not directly comparable" in daily["method"]
    assert "On 1d candles" in daily["detail"]
    assert "On 1h candles" in hourly["detail"]
    assert "not a direction" in daily["detail"]


def test_volatility_is_insufficient_with_few_atr_samples():
    frame = price_frame()
    sparse_atr = pd.Series([np.nan] * (len(frame) - 1) + [2.0], index=frame.index)
    result = analyze_volatility(
        frame, sparse_atr, historical_volatility(frame["close"], 20, 252), "1wk"
    )
    assert result["classification"] == "insufficient"
    assert "fewer than 30 valid ATR%" in result["detail"]
    assert result["atr"] == pytest.approx(2.0)


def test_non_finite_latest_data_is_reported_as_unavailable():
    frame = price_frame()
    atr_series = atr(frame, 14)
    hv_series = historical_volatility(frame["close"], 20, 252)

    bad_close = frame.copy()
    bad_close.iloc[-1, bad_close.columns.get_loc("close")] = np.inf
    close_result = analyze_volatility(bad_close, atr_series, hv_series, "1d")
    assert close_result["classification"] == "insufficient"
    assert close_result["atr"] is None
    assert "unavailable" in close_result["detail"]

    bad_atr = atr_series.copy()
    bad_atr.iloc[-1] = np.inf
    atr_result = analyze_volatility(frame, bad_atr, hv_series, "1d")
    assert atr_result["classification"] == "insufficient"
    assert atr_result["atr"] is None


def test_analyze_volatility_accepts_none_frame():
    result = analyze_volatility(None, None, None, "1d")
    assert result["classification"] == "insufficient"
    assert result["annualization_periods"] == 252
