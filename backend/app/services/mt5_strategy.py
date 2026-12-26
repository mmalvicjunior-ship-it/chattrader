"""Transparent, rule-based signals from completed broker candles.

No profit is guaranteed and no result is fabricated. Every signal carries the
indicator values and a human-readable explanation so it can be audited against
the broker's own confirmed candle history.
"""

from __future__ import annotations

import hashlib
from typing import Any

import pandas as pd

from app.services.mt5_trading import MT5TradingError, TradingSettings


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False, min_periods=period).mean()


def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta.clip(upper=0.0))
    avg_gain = gain.rolling(period, min_periods=period).mean()
    avg_loss = loss.rolling(period, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0.0, pd.NA)
    return 100.0 - (100.0 / (1.0 + rs)).fillna(50.0)


def atr(frame: pd.DataFrame, period: int = 14) -> float:
    high = frame["high"].astype(float)
    low = frame["low"].astype(float)
    close = frame["close"].astype(float)
    prev_close = close.shift(1)
    tr = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1
    ).max(axis=1)
    value = tr.rolling(period, min_periods=period).mean().iloc[-1]
    return float(value) if pd.notna(value) and float(value) > 0 else 0.0


def indicator_snapshot(frame: pd.DataFrame) -> dict[str, float | int | None]:
    close = frame["close"].astype(float)
    fast = ema(close, 9)
    slow = ema(close, 21)
    rsi_value = rsi(close, 14)
    return {
        "ema_fast": round(float(fast.iloc[-1]), 6) if pd.notna(fast.iloc[-1]) else None,
        "ema_slow": round(float(slow.iloc[-1]), 6) if pd.notna(slow.iloc[-1]) else None,
        "rsi": round(float(rsi_value.iloc[-1]), 2) if pd.notna(rsi_value.iloc[-1]) else None,
        "atr": round(atr(frame), 6),
        "close": round(float(close.iloc[-1]), 6),
        "candle_count": int(len(frame)),
    }


def generate_signal(
    frame: pd.DataFrame,
    *,
    symbol: str,
    timeframe: str,
    mode: str,
    settings: TradingSettings,
) -> dict[str, Any] | None:
    """Return one explained signal from closed candles, or ``None`` to wait."""
    if len(frame) < 30:
        raise MT5TradingError("insufficient_data", "At least 30 completed candles are required.")
    values = indicator_snapshot(frame)
    if any(values[key] is None for key in ("ema_fast", "ema_slow", "rsi")) or not values["atr"]:
        return None

    lookback = frame.iloc[-12:-1]
    swing_high = float(lookback["high"].max())
    swing_low = float(lookback["low"].min())
    last_close = float(frame.iloc[-1]["close"])
    last_high = float(frame.iloc[-1]["high"])
    last_low = float(frame.iloc[-1]["low"])
    rsi_value = float(values["rsi"])  # type: ignore[arg-type]
    ema_fast = float(values["ema_fast"])  # type: ignore[arg-type]
    ema_slow = float(values["ema_slow"])  # type: ignore[arg-type]
    candle_time = str(pd.to_datetime(int(frame.iloc[-1]["time"]), unit="s", utc=True).isoformat())

    direction = ""
    reasons: list[str] = []
    if ema_fast > ema_slow and 45.0 <= rsi_value <= 72.0 and last_close > swing_high:
        direction = "buy"
        reasons = [
            "EMA9 above EMA21 (short-term trend up)",
            f"RSI14 {rsi_value:.1f} in 45-72 momentum band",
            f"completed close {last_close:.5f} broke prior 11-candle swing high {swing_high:.5f}",
            f"ATR14 {values['atr']} supports a defined stop/target",
        ]
    elif ema_fast < ema_slow and 28.0 <= rsi_value <= 55.0 and last_close < swing_low:
        direction = "sell"
        reasons = [
            "EMA9 below EMA21 (short-term trend down)",
            f"RSI14 {rsi_value:.1f} in 28-55 momentum band",
            f"completed close {last_close:.5f} broke prior 11-candle swing low {swing_low:.5f}",
            f"ATR14 {values['atr']} supports a defined stop/target",
        ]
    if not direction:
        return None
    # Structural sanity: do not enter on a candle wick that failed to hold.
    if direction == "buy" and last_close < (last_high + last_low) / 2:
        return None
    if direction == "sell" and last_close > (last_high + last_low) / 2:
        return None

    signal_key = hashlib.sha256(
        "|".join(
            [str(settings.magic), symbol, timeframe, candle_time, direction]
        ).encode("utf-8")
    ).hexdigest()[:40]
    values.update({"swing_high": round(swing_high, 6), "swing_low": round(swing_low, 6)})
    return {
        "signal_key": signal_key,
        "symbol": symbol,
        "timeframe": timeframe,
        "direction": direction,
        "candle_time": candle_time,
        "reason": "; ".join(reasons),
        "indicators": values,
        "mode": mode,
    }


def exit_reason(position: dict[str, Any], frame: pd.DataFrame) -> str | None:
    """Optional managed exit when a broker position lacks protective stops."""
    if float(position.get("sl") or 0) > 0 and float(position.get("tp") or 0) > 0:
        return None  # Broker-managed protective exits are already in place.
    values = indicator_snapshot(frame)
    if any(values[key] is None for key in ("ema_fast", "ema_slow", "rsi")):
        return None
    is_buy = int(position.get("type", 0)) == 0
    if is_buy and float(values["rsi"]) >= 78:
        return "RSI14 overbought (>=78) on completed candle; managed exit."
    if not is_buy and float(values["rsi"]) <= 22:
        return "RSI14 oversold (<=22) on completed candle; managed exit."
    return None
