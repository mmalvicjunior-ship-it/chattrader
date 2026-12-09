"""Convert grounded analysis output into cautious, categorised evidence.

Every item points back to a field from :func:`build_analysis`. This service does
not invent signals, predict prices, or recommend trades.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from app.models.schemas import (
    EDUCATIONAL_DISCLAIMER,
    DataQualityLabel,
    EvidenceCategory,
    EvidenceItem,
    StructuredAnalysisReport,
    UncertaintyLevel,
)


def source_label(source: str, *, data_stale: bool = False) -> str:
    """Return an explicit human-readable provenance label."""
    if source == "live" and data_stale:
        return (
            "Stale historical public chart snapshot; not current market data. "
            "Live ticks are shown separately on the chart."
        )
    return (
        "Historical public chart snapshot; values may be delayed. Live ticks are "
        "shown separately on the chart."
        if source == "live"
        else "Simulated demo data (offline fallback); not real market prices."
    )


def normalize_fetched_at(fetched_at: Any) -> str | None:
    """Return an ISO string for API responses regardless of adapter timestamp type."""
    if fetched_at is None:
        return None
    if isinstance(fetched_at, datetime):
        value = fetched_at
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    text = str(fetched_at).strip()
    return text or None


def freshness_seconds(observed_at: str | None) -> float | None:
    """Compute candle observation age without trusting future timestamps."""
    if not observed_at:
        return None
    try:
        parsed = datetime.fromisoformat(str(observed_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - parsed).total_seconds())


def _last_value(points: list[dict[str, Any]] | None) -> float | None:
    """Read only the latest point; a missing latest value stays unavailable."""
    if not points:
        return None
    try:
        value = points[-1].get("value")
    except AttributeError:
        return None
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _item(
    category: EvidenceCategory,
    label: str,
    detail: str,
    source_field: str,
    interval: str,
) -> EvidenceItem:
    return EvidenceItem(
        category=category,
        label=label,
        detail=detail,
        source_field=source_field,
        interval=interval,
    )


def build_evidence_items(
    analysis: dict[str, Any], interval: str, max_items: int = 12
) -> list[EvidenceItem]:
    """Build a compact evidence list from one interval's analysis result."""
    items: list[EvidenceItem] = []

    trend = analysis.get("trend") or {}
    direction = str(trend.get("direction", "sideways"))
    if direction == "uptrend":
        items.append(
            _item(
                "bullish",
                "Trend",
                "The shorter average is above the longer one and price is above it in past data. This describes the sample, not a forecast.",
                "trend.direction",
                interval,
            )
        )
    elif direction == "downtrend":
        items.append(
            _item(
                "bearish",
                "Trend",
                "The shorter average is below the longer one and price is below it in past data. This describes the sample, not a forecast.",
                "trend.direction",
                interval,
            )
        )
    else:
        items.append(
            _item(
                "neutral",
                "Trend",
                "The averages and recent price do not all agree, so the sample is classified as sideways.",
                "trend.direction",
                interval,
            )
        )

    rsi_value = _last_value(analysis.get("rsi"))
    if rsi_value is None:
        items.append(
            _item(
                "informational",
                "RSI",
                "RSI is unavailable because there is not enough reliable price history.",
                "rsi.latest",
                interval,
            )
        )
    elif rsi_value >= 70:
        items.append(
            _item(
                "informational",
                "RSI",
                f"RSI is {rsi_value:.1f}, often called overbought because recent gains were strong. Extreme readings can persist and do not imply an immediate reversal.",
                "rsi.latest",
                interval,
            )
        )
    elif rsi_value <= 30:
        items.append(
            _item(
                "informational",
                "RSI",
                f"RSI is {rsi_value:.1f}, often called oversold because recent losses were strong. Extreme readings can persist and do not imply an immediate reversal.",
                "rsi.latest",
                interval,
            )
        )
    else:
        items.append(
            _item(
                "neutral",
                "RSI",
                f"RSI is {rsi_value:.1f}, in the middle range rather than at an extreme.",
                "rsi.latest",
                interval,
            )
        )

    histogram = _last_value((analysis.get("macd") or {}).get("histogram"))
    if histogram is None:
        items.append(
            _item(
                "informational",
                "MACD histogram",
                "The MACD histogram is unavailable for this sample.",
                "macd.histogram",
                interval,
            )
        )
    elif histogram > 0:
        items.append(
            _item(
                "bullish",
                "MACD histogram",
                "The MACD line is above its signal line in the latest reading, which describes recent momentum only.",
                "macd.histogram",
                interval,
            )
        )
    elif histogram < 0:
        items.append(
            _item(
                "bearish",
                "MACD histogram",
                "The MACD line is below its signal line in the latest reading, which describes recent momentum only.",
                "macd.histogram",
                interval,
            )
        )
    else:
        items.append(
            _item(
                "neutral",
                "MACD histogram",
                "The MACD line and its signal line are nearly equal in the latest reading.",
                "macd.histogram",
                interval,
            )
        )

    ma_series = analysis.get("moving_averages") or {}
    ma_names = list(ma_series)[:2]
    if len(ma_names) == 2:
        short_value = _last_value(ma_series[ma_names[0]])
        long_value = _last_value(ma_series[ma_names[1]])
        if short_value is not None and long_value is not None:
            if short_value > long_value:
                items.append(
                    _item(
                        "bullish",
                        "Moving averages",
                        f"{ma_names[0]} is above {ma_names[1]} in the latest reading; averages smooth past prices and do not guarantee what comes next.",
                        "moving_averages",
                        interval,
                    )
                )
            elif short_value < long_value:
                items.append(
                    _item(
                        "bearish",
                        "Moving averages",
                        f"{ma_names[0]} is below {ma_names[1]} in the latest reading; averages smooth past prices and do not guarantee what comes next.",
                        "moving_averages",
                        interval,
                    )
                )
            else:
                items.append(
                    _item(
                        "neutral",
                        "Moving averages",
                        f"{ma_names[0]} and {ma_names[1]} are equal in the latest reading.",
                        "moving_averages",
                        interval,
                    )
                )

    for pattern in (analysis.get("patterns") or {}).get("patterns") or []:
        name = str(pattern.get("name", "unnamed pattern"))
        direction = str(pattern.get("direction", "neutral"))
        category: EvidenceCategory = (
            direction
            if direction in ("bullish", "bearish", "neutral")
            else "informational"
        )
        explanation = str(
            pattern.get("explanation", "Historical candle shape; details unavailable.")
        )
        items.append(
            _item(
                category,
                f"{name} pattern",
                explanation,
                "patterns.patterns",
                interval,
            )
        )
        if sum(1 for item in items if item.source_field == "patterns.patterns") >= 3:
            break

    volume = analysis.get("volume") or {}
    observation = str(volume.get("observation", "unavailable"))
    relation = str(volume.get("price_relation", ""))
    if observation in ("unusually_high", "above_average"):
        if "rose" in relation:
            items.append(
                _item(
                    "bullish",
                    "Volume",
                    "Price rose with above-average volume in this sample; participation confirms past movement, not the next move.",
                    "volume.observation",
                    interval,
                )
            )
        elif "fell" in relation:
            items.append(
                _item(
                    "bearish",
                    "Volume",
                    "Price fell with above-average volume in this sample; participation confirms past movement, not the next move.",
                    "volume.observation",
                    interval,
                )
            )
        else:
            items.append(
                _item(
                    "informational",
                    "Volume",
                    "Volume was above average while price was flat; no directional lean is inferred.",
                    "volume.observation",
                    interval,
                )
            )
    elif observation == "normal":
        items.append(
            _item(
                "neutral",
                "Volume",
                "Volume was near its moving average, so the latest reading adds little directional evidence.",
                "volume.observation",
                interval,
            )
        )
    elif observation in ("below_average", "unusually_low"):
        items.append(
            _item(
                "informational",
                "Volume",
                "Volume was below average, suggesting lighter participation in this sample; no direction is inferred.",
                "volume.observation",
                interval,
            )
        )
    else:
        items.append(
            _item(
                "informational",
                "Volume",
                "Volume data is unavailable, so no volume-based evidence is claimed.",
                "volume.observation",
                interval,
            )
        )

    volatility = analysis.get("volatility") or {}
    classification = str(volatility.get("classification", "insufficient"))
    if classification == "insufficient":
        items.append(
            _item(
                "informational",
                "Volatility",
                f"Volatility on {interval} candles is not classified because there are too few reliable readings.",
                "volatility.classification",
                interval,
            )
        )
    else:
        items.append(
            _item(
                "informational",
                "Volatility",
                f"Volatility on {interval} candles is {classification} relative to that interval's own history. Wider ranges mean greater uncertainty, not a direction.",
                "volatility.classification",
                interval,
            )
        )

    levels = analysis.get("support_resistance") or {}
    supports = levels.get("supports") or []
    resistances = levels.get("resistances") or []
    if supports or resistances:
        items.append(
            _item(
                "informational",
                "Support & resistance",
                "Past swing clusters suggest observation zones only; they are not guaranteed barriers.",
                "support_resistance",
                interval,
            )
        )

    has_bullish = any(item.category == "bullish" for item in items)
    has_bearish = any(item.category == "bearish" for item in items)
    conflict_item = _item(
        "conflicting" if has_bullish and has_bearish else "neutral",
        "Evidence agreement",
        (
            "Bullish-leaning and bearish-leaning observations both appear, so the evidence is mixed rather than conclusive."
            if has_bullish and has_bearish
            else "No clear conflict between the main observations in this sample."
        ),
        "evidence.combined",
        interval,
    )

    ordered = [conflict_item] + items
    if len(ordered) > max_items:
        keep = [item for item in ordered if item.category == "conflicting"]
        others = [item for item in ordered if item.category != "conflicting"]
        ordered = keep + others[: max_items - len(keep)]
    return ordered


def build_structured_report(
    analysis: dict[str, Any],
    symbol: str,
    interval: str,
    range_: str,
    source: str,
    *,
    provider: str = "Yahoo Finance",
    provider_status: str = "ok",
    provider_error: str | None = None,
    fetched_at: str | None = None,
    latest_candle_time: str | None = None,
    data_stale: bool = False,
    data_mode: str = "historical_snapshot",
    connection_type: str = "public_https",
    latest_candle_complete: bool | None = None,
) -> StructuredAnalysisReport:
    """Attach provenance, uncertainty, data quality, and evidence to an analysis."""
    evidence = build_evidence_items(analysis, interval)
    notes: list[str] = []

    if source != "live":
        notes.append("The current reading uses simulated demo data, not real market prices.")
    else:
        notes.append(
            "Indicators use the historical snapshot; public live ticks update only "
            "the chart's current candle."
        )
    if data_stale:
        notes.append(
            "The latest historical candle is stale; this analysis is not a current market observation."
        )
    if latest_candle_complete is False:
        notes.append("The newest candle is incomplete and is not used for bot decisions.")
    if provider_status == "fallback":
        notes.append(
            f"The primary provider failed; {provider} supplied the available data. "
            f"Reason: {provider_error or 'unspecified problem'}."
        )
    volume = analysis.get("volume") or {}
    if provider == "Deriv public market data" and volume.get("observation") != "unavailable":
        notes.append("Deriv candles do not include volume, so volume readings are unavailable.")
    if volume.get("observation") == "unavailable":
        notes.append("Volume metrics are unavailable for this sample.")

    volatility = analysis.get("volatility") or {}
    if volatility.get("classification") == "insufficient":
        notes.append(
            f"Volatility is unclassified on {interval} candles because reliable readings are limited."
        )

    rsi_points = analysis.get("rsi") or []
    rsi_readings = sum(
        1 for point in rsi_points if isinstance(point, dict) and point.get("value") is not None
    )
    if rsi_readings < 15:
        notes.append("RSI has a short price history in this sample.")

    if not notes:
        notes.append("No major data gaps were detected, though short samples remain less reliable.")

    gap_count = sum(
        1
        for note in notes
        if "unavailable" in note or "unclassified" in note or "short price history" in note
    )
    if data_stale or source != "live" or gap_count >= 2:
        uncertainty = "high"
    elif gap_count == 1:
        uncertainty = "moderate"
    else:
        uncertainty = "low"

    if data_stale:
        data_quality = "limited"
    elif gap_count >= 2:
        data_quality = "unavailable"
    elif gap_count == 1 or source != "live":
        data_quality = "limited"
    else:
        data_quality = "complete"

    fetched_at_text = normalize_fetched_at(fetched_at)
    latest_candle_time_text = normalize_fetched_at(latest_candle_time)
    return StructuredAnalysisReport(
        symbol=symbol,
        interval=interval,
        range=range_,
        source="live" if source == "live" else "demo",
        source_label=source_label(source, data_stale=data_stale),
        provider=provider,
        evidence=evidence,
        uncertainty=uncertainty,
        data_quality=data_quality,
        data_notes=notes,
        provider_status="fallback" if provider_status == "fallback" else "ok",
        provider_error=provider_error,
        fetched_at=fetched_at_text,
        freshness_seconds=freshness_seconds(latest_candle_time_text or fetched_at_text),
        data_stale=data_stale,
        data_mode=data_mode,
        connection_type=connection_type,
        latest_candle_complete=latest_candle_complete,
        disclaimer=EDUCATIONAL_DISCLAIMER,
    )


def summarize_evidence(evidence: list[EvidenceItem]) -> str:
    """Create a short plain-language summary from evidence items."""
    grouped: dict[str, list[str]] = {
        "bullish": [],
        "bearish": [],
        "neutral": [],
        "conflicting": [],
        "informational": [],
    }
    for item in evidence:
        labels = grouped.setdefault(item.category, [])
        if item.label not in labels:
            labels.append(item.label)

    parts: list[str] = []
    if grouped["bullish"]:
        parts.append("Bullish-leaning evidence: " + ", ".join(grouped["bullish"]) + ".")
    if grouped["bearish"]:
        parts.append("Bearish-leaning evidence: " + ", ".join(grouped["bearish"]) + ".")
    if grouped["conflicting"]:
        parts.append("The evidence is conflicting/mixed rather than conclusive.")
    elif not grouped["bullish"] and not grouped["bearish"]:
        parts.append("The evidence is neutral or informational rather than directional.")
    if grouped["informational"]:
        parts.append(
            "Context comes from " + ", ".join(grouped["informational"][:3]) + "."
        )
    return " ".join(parts)
