"""Multi-timeframe analysis built from read-only/demo market-data snapshots.

The approved Phase 4 set is ``1h``, ``4h``, ``1d`` and ``1wk``. ``4h`` candles
are aggregated locally from ``1h`` OHLCV data so no unsupported provider
interval is requested. Every result keeps its own interval label; values from
different intervals are never compared as if they were equivalent.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from app.integrations.trading_app_adapter import (
    AdapterSnapshot,
    DemoMarketDataAdapter,
    ReadOnlyMarketDataAdapter,
)
from app.models.schemas import (
    AgreementLabel,
    MultiTimeframeReport,
    StructuredAnalysisReport,
    TimeframeReport,
)
from app.services.analysis_service import build_analysis
from app.services.evidence_service import build_structured_report

MULTI_TIMEFRAME_INTERVALS: tuple[str, ...] = ("1h", "4h", "1d", "1wk")


def normalize_multi_intervals(intervals: list[str] | tuple[str, ...] | None) -> list[str]:
    """Validate and de-duplicate requested multi-timeframe intervals."""
    if intervals is None:
        return list(MULTI_TIMEFRAME_INTERVALS)

    cleaned: list[str] = []
    for item in intervals:
        value = str(item).strip().lower()
        if value not in MULTI_TIMEFRAME_INTERVALS:
            allowed = ", ".join(MULTI_TIMEFRAME_INTERVALS)
            raise ValueError(f"Unsupported multi-timeframe interval: {item}. Use {allowed}.")
        if value not in cleaned:
            cleaned.append(value)
    if not cleaned:
        raise ValueError("At least one interval is required.")
    return cleaned


def resample_to_four_hours(
    frame: pd.DataFrame, *, completed_only: bool = False
) -> pd.DataFrame:
    """Aggregate 1h OHLCV candles into UTC-aligned 4h candles.

    Buckets are aligned to 00:00/04:00/08:00/12:00/16:00/20:00 UTC. With
    ``completed_only=True``, the final bucket is retained only when it contains
    four distinct hourly observations, so a partial bucket is never presented
    as a confirmed 4h candle. Duplicate hourly timestamps are dropped entirely
    before counting so repeated rows cannot make a partial bucket look complete.
    """
    required = {"open", "high", "low", "close", "volume"}
    if not required.issubset(getattr(frame, "columns", [])):
        raise ValueError("A 4h frame requires open, high, low, close, and volume columns.")
    if frame.empty:
        return frame.copy(deep=True)

    ordered = frame.sort_index()
    if ordered.index.has_duplicates:
        ordered = ordered[~ordered.index.duplicated(keep=False)]
        if ordered.empty:
            empty = frame.iloc[0:0].copy(deep=True)
            empty.index.name = "time"
            return empty
    counts = ordered.resample("4h").size()
    resampled = ordered.resample("4h").agg(
        {
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        }
    )
    resampled = resampled.dropna(subset=["open", "high", "low", "close"])
    if completed_only:
        complete_buckets = counts[counts >= 4].index
        resampled = resampled.loc[resampled.index.isin(complete_buckets)]
    resampled.index.name = "time"
    return resampled


def fetch_snapshot(
    symbol: str,
    interval: str,
    range_: str,
    adapter: ReadOnlyMarketDataAdapter | None = None,
) -> AdapterSnapshot:
    """Fetch one labelled snapshot through the read-only integration boundary."""
    active = adapter or DemoMarketDataAdapter()
    normalized = str(interval).strip().lower()

    if normalized == "4h":
        base = active.get_snapshot(symbol, "1h", range_)
        completed = resample_to_four_hours(base.frame, completed_only=True)
        all_buckets = resample_to_four_hours(base.frame)
        note = "4h candles are aggregated locally from 1h OHLCV data into UTC buckets."
        if len(completed) < len(all_buckets):
            note += " A partial final 4h bucket was excluded from confirmed-candle analysis."
        note += " " + base.note
        return AdapterSnapshot(
            symbol=base.symbol,
            interval="4h",
            range=base.range,
            source=base.source,
            frame=completed,
            note=note,
            provider_status=base.provider_status,
            provider_error=base.provider_error,
            latest_candle_complete=None,
        )

    return active.get_snapshot(symbol, normalized, range_)


def build_single_report(
    symbol: str,
    interval: str,
    range_: str,
    adapter: ReadOnlyMarketDataAdapter | None = None,
) -> StructuredAnalysisReport:
    """Build one grounded structured report for a single interval."""
    snapshot = fetch_snapshot(symbol, interval, range_, adapter=adapter)
    analysis = build_analysis(snapshot.frame, interval=snapshot.interval)
    report = build_structured_report(
        analysis,
        symbol=snapshot.symbol,
        interval=snapshot.interval,
        range_=snapshot.range,
        source=snapshot.source,
        provider_status=snapshot.provider_status,
        provider_error=snapshot.provider_error,
    )
    if snapshot.interval == "4h":
        report.data_notes.append(snapshot.note)
    return report


def classify_lean(report: StructuredAnalysisReport) -> str:
    """Classify one interval's directional leaning from its evidence only."""
    bullish = sum(1 for item in report.evidence if item.category == "bullish")
    bearish = sum(1 for item in report.evidence if item.category == "bearish")
    if bullish and bearish:
        return "mixed"
    if bullish:
        return "bullish"
    if bearish:
        return "bearish"
    return "neutral"


def classify_agreement(leans: list[str]) -> AgreementLabel:
    """Summarise agreement across interval labels without comparing values."""
    has_bullish = "bullish" in leans
    has_bearish = "bearish" in leans
    has_mixed = "mixed" in leans
    if has_mixed or (has_bullish and has_bearish):
        return "mixed"
    if has_bullish:
        return "bullish_leaning"
    if has_bearish:
        return "bearish_leaning"
    return "neutral_or_insufficient"


def build_multi_timeframe_report(
    symbol: str,
    range_: str = "6mo",
    intervals: list[str] | tuple[str, ...] | None = None,
    adapter: ReadOnlyMarketDataAdapter | None = None,
) -> MultiTimeframeReport:
    """Build separate structured reports for the approved interval set."""
    selected = normalize_multi_intervals(intervals)
    timeframe_reports: list[TimeframeReport] = []

    for interval in selected:
        report = build_single_report(symbol, interval, range_, adapter=adapter)
        timeframe_reports.append(
            TimeframeReport(interval=interval, report=report, lean=classify_lean(report))
        )

    leans = [item.lean for item in timeframe_reports]
    agreement = classify_agreement(leans)
    source = (
        "demo"
        if any(item.report.source == "demo" for item in timeframe_reports)
        else "live"
    )
    labels = ", ".join(
        f"{item.interval}: {item.lean.replace('_', ' ')}" for item in timeframe_reports
    )
    summary = (
        f"Multi-timeframe view ({labels}). Each interval is labelled separately; "
        "indicator values and volatility readings from different intervals are "
        "not directly comparable."
    )
    if source == "demo":
        summary += " At least one interval uses simulated demo data, not real market prices."

    return MultiTimeframeReport(
        symbol=str(symbol).strip().upper(),
        range=str(range_).strip().lower(),
        source=source,  # type: ignore[arg-type]
        intervals=selected,
        timeframe_reports=timeframe_reports,
        agreement=agreement,
        summary=summary,
    )
