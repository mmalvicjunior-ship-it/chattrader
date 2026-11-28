"""Higher-level analysis built from indicator primitives."""

from .candlestick_patterns import detect_patterns
from .explanation import build_explanations
from .support_resistance import find_support_resistance
from .trend import analyze_trend
from .volatility_analysis import analyze_volatility, classify_atr_percent, periods_for_interval
from .volume_analysis import analyze_volume

__all__ = [
    "analyze_trend",
    "analyze_volatility",
    "analyze_volume",
    "build_explanations",
    "classify_atr_percent",
    "detect_patterns",
    "find_support_resistance",
    "periods_for_interval",
]
