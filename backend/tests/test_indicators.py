"""Unit tests for indicator maths."""

import numpy as np
import pandas as pd
import pytest

from app.indicators import ema, macd, rsi, sma


def test_sma_uses_rolling_window():
    result = sma(pd.Series([1.0, 2.0, 3.0, 4.0]), window=2)
    assert np.isnan(result.iloc[0])
    assert result.iloc[1:].tolist() == pytest.approx([1.5, 2.5, 3.5])


def test_ema_starts_at_first_value():
    result = ema(pd.Series([10.0, 20.0, 30.0]), window=3)
    assert result.iloc[0] == pytest.approx(10.0)
    assert result.iloc[1] > result.iloc[0]
    assert result.iloc[2] > result.iloc[1]


def test_rsi_is_100_for_constant_gains():
    result = rsi(pd.Series(np.arange(1, 41, dtype=float)), period=14)
    assert np.isnan(result.iloc[:14]).all()
    assert result.iloc[-1] == pytest.approx(100.0)


def test_rsi_is_0_for_constant_losses():
    result = rsi(pd.Series(np.arange(40, 0, -1, dtype=float)), period=14)
    assert result.iloc[-1] == pytest.approx(0.0)


def test_rsi_is_50_for_flat_series():
    result = rsi(pd.Series([50.0] * 30), period=14)
    assert result.iloc[-1] == pytest.approx(50.0)


def test_macd_components_are_consistent():
    values = pd.Series(np.linspace(100, 130, 80))
    result = macd(values, fast=5, slow=12, signal=3)
    assert len(result.macd) == len(values)
    assert np.allclose(
        result.histogram.dropna(),
        (result.macd - result.signal).dropna(),
    )


@pytest.mark.parametrize(
    "call",
    [
        lambda: sma([1, 2], window=0),
        lambda: ema([1, 2], window=-1),
        lambda: rsi([1, 2], period=0),
        lambda: macd([1, 2], fast=26, slow=12),
    ],
)
def test_invalid_parameters_raise(call):
    with pytest.raises(ValueError):
        call()
