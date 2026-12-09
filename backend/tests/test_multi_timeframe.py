"""Tests for multi-timeframe aggregation and evidence classification."""

from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

import app.data.market_data as market_data
from app.data import four_hour_note as shared_four_hour_note
from app.data import resample_to_four_hours as shared_resample_to_four_hours
from app.integrations import AdapterSnapshot, DemoMarketDataAdapter
from app.models.schemas import StructuredAnalysisReport
from app.services import multi_timeframe_service
from app.services.evidence_service import build_evidence_items, build_structured_report
from app.services.multi_timeframe_service import (
    MULTI_TIMEFRAME_INTERVALS,
    build_multi_timeframe_report,
    build_single_report,
    classify_agreement,
    fetch_snapshot,
    resample_to_four_hours,
)


@pytest.fixture(autouse=True)
def clear_market_cache():
    market_data._market_cache.clear()
    market_data._cache_inflight.clear()
    yield
    market_data._market_cache.clear()
    market_data._cache_inflight.clear()


def force_demo(monkeypatch):
    def offline(*_args, **_kwargs):
        raise RuntimeError("offline for test")

    monkeypatch.setattr("app.data.market_data._fetch_yahoo", offline)


def make_hourly_frame() -> pd.DataFrame:
    index = pd.date_range("2026-01-01", periods=10, freq="h")
    return pd.DataFrame(
        {
            "open": np.arange(10, dtype=float) + 100,
            "high": np.arange(10, dtype=float) + 102,
            "low": np.arange(10, dtype=float) + 98,
            "close": np.arange(10, dtype=float) + 101,
            "volume": np.full(10, 100.0),
        },
        index=index,
    )


def test_four_hour_resampling_aggregates_ohlcv():
    resampled = resample_to_four_hours(make_hourly_frame())
    assert len(resampled) == 3
    assert resampled["open"].iloc[0] == 100.0
    assert resampled["high"].iloc[0] == 105.0
    assert resampled["low"].iloc[0] == 98.0
    assert resampled["close"].iloc[0] == 104.0
    assert resampled["volume"].iloc[0] == 400.0
    assert resampled.index.name == "time"


def test_partial_four_hour_bucket_is_excluded_for_completed_only():
    frame = make_hourly_frame()  # 10 hourly candles -> 4 + 4 + 2 buckets
    all_buckets = resample_to_four_hours(frame)
    completed = resample_to_four_hours(frame, completed_only=True)

    assert len(all_buckets) == 3
    assert len(completed) == 2
    assert completed.index[-1] == all_buckets.index[1]

    utc_frame = frame.copy(deep=True)
    utc_frame.index = utc_frame.index.tz_localize("UTC")
    utc_completed = resample_to_four_hours(utc_frame, completed_only=True)
    assert {timestamp.hour for timestamp in utc_completed.index} <= {0, 4, 8, 12, 16, 20}


def test_duplicate_hourly_rows_cannot_make_a_partial_bucket_complete():
    frame = make_hourly_frame().iloc[:3]  # three distinct hours, not four
    frame = pd.concat([frame, frame.iloc[[1]].copy(deep=True)])
    assert frame.index.has_duplicates

    assert len(resample_to_four_hours(frame)) == 1
    completed = resample_to_four_hours(frame, completed_only=True)
    assert completed.empty
    assert completed.index.name == "time"


def test_missing_hour_cannot_make_a_four_hour_bucket_complete():
    # Four rows spread over two buckets: the 03:00 hour is absent, so neither
    # bucket contains four consecutive hourly candles.
    frame = make_hourly_frame().iloc[[0, 1, 2, 4]]

    assert len(resample_to_four_hours(frame)) == 2
    completed = resample_to_four_hours(frame, completed_only=True)
    assert completed.empty
    assert completed.index.name == "time"


def test_complete_four_hour_buckets_are_retained():
    frame = make_hourly_frame().iloc[:8]  # exactly two complete UTC buckets
    all_buckets = resample_to_four_hours(frame)
    completed = resample_to_four_hours(frame, completed_only=True)

    assert len(completed) == 2
    assert completed.equals(all_buckets)


def test_multi_timeframe_reuses_shared_four_hour_helpers():
    assert multi_timeframe_service.resample_to_four_hours is shared_resample_to_four_hours
    assert multi_timeframe_service.four_hour_note is shared_four_hour_note


def test_four_hour_snapshot_preserves_source_and_reports_exclusion():
    class StaticAdapter:
        def get_snapshot(self, symbol, interval, range_):
            assert interval == "1h"
            return AdapterSnapshot(
                symbol=symbol,
                interval="1h",
                range=range_,
                source="demo",
                frame=make_hourly_frame().copy(deep=True),
                note="Provider rate limit (HTTP 429).",
                provider_status="fallback",
                provider_error="Provider rate limit (HTTP 429).",
            )

    snapshot = fetch_snapshot("EURUSD", "4h", "1mo", adapter=StaticAdapter())

    assert snapshot.source == "demo"
    assert snapshot.provider_status == "fallback"
    assert snapshot.provider_error == "Provider rate limit (HTTP 429)."
    assert "UTC-aligned buckets" in snapshot.note
    assert "Buckets without four complete 1h candles" in snapshot.note
    assert len(snapshot.frame) == 2


def test_four_hour_snapshot_drops_bucket_with_incomplete_hourly_candle():
    # A bucket two full intervals behind the current one is always complete as
    # an hourly series, but has only three bars so the 4h bucket is incomplete.
    # This keeps the test independent of the time of day.
    bucket_start = pd.Timestamp.now(tz="UTC").floor("4h") - pd.Timedelta(hours=8)
    index = pd.date_range(start=bucket_start, periods=3, freq="h")
    frame = pd.DataFrame(
        {
            "open": np.full(3, 100.0),
            "high": np.full(3, 101.0),
            "low": np.full(3, 99.0),
            "close": np.full(3, 100.0),
            "volume": np.full(3, 100.0),
        },
        index=index,
    )

    class StaticAdapter:
        def get_snapshot(self, symbol, interval, range_):
            return AdapterSnapshot(
                symbol=symbol,
                interval="1h",
                range=range_,
                source="demo",
                frame=frame.copy(deep=True),
                note="static hourly frame",
            )

    snapshot = fetch_snapshot("AAPL", "4h", "6mo", adapter=StaticAdapter())
    assert snapshot.frame.empty
    assert snapshot.latest_candle_complete is None
    assert "Buckets without four complete 1h candles" in snapshot.note


def test_four_hour_report_downgrades_quality_and_keeps_base_note(monkeypatch):
    class StaticAdapter:
        def get_snapshot(self, symbol, interval, range_):
            assert interval == "1h"
            return AdapterSnapshot(
                symbol=symbol,
                interval="1h",
                range=range_,
                source="live",
                frame=make_hourly_frame().copy(deep=True),
                note="Base provider note.",
                provider_status="ok",
            )

    def fake_structured_report(*_args, **kwargs):
        return StructuredAnalysisReport(
            symbol=kwargs["symbol"],
            interval=kwargs["interval"],
            range=kwargs["range_"],
            source=kwargs["source"],
            source_label="live public data",
            evidence=[],
            uncertainty="low",
            data_quality="complete",
            data_notes=[],
            provider_status=kwargs.get("provider_status", "ok"),
        )

    monkeypatch.setattr(
        multi_timeframe_service, "build_analysis", lambda frame, interval: mixed_analysis()
    )
    monkeypatch.setattr(multi_timeframe_service, "build_structured_report", fake_structured_report)

    report = build_single_report("AAPL", "4h", "6mo", adapter=StaticAdapter())

    assert report.data_quality == "limited"
    assert report.uncertainty == "moderate"
    assert len(report.data_notes) == 1
    note = report.data_notes[0]
    assert "Completeness is verified locally, not provider-confirmed" in note
    assert "four consecutive complete 1h candles" in note
    assert "Base provider note." in note


def test_multi_timeframe_uses_approved_intervals(monkeypatch):
    force_demo(monkeypatch)
    report = build_multi_timeframe_report("AAPL", "6mo")
    assert report.intervals == list(MULTI_TIMEFRAME_INTERVALS)
    assert report.intervals == ["1h", "4h", "1d", "1wk"]
    assert len(report.timeframe_reports) == 4
    for item in report.timeframe_reports:
        assert item.interval == item.report.interval
        assert item.report.source == "demo"
        assert item.report.evidence
        assert item.report.source_label


def test_multi_timeframe_summary_labels_and_uncertainty(monkeypatch):
    force_demo(monkeypatch)
    report = build_multi_timeframe_report("MSFT", "1mo")
    assert "1h" in report.summary
    assert "4h" in report.summary
    assert "1d" in report.summary
    assert "1wk" in report.summary
    assert "not directly comparable" in report.summary
    assert "demo" in report.summary.lower()
    assert all(
        item.report.uncertainty in ("low", "moderate", "high")
        for item in report.timeframe_reports
    )


def test_classify_agreement():
    assert classify_agreement(["bullish", "neutral"]) == "bullish_leaning"
    assert classify_agreement(["bearish", "neutral"]) == "bearish_leaning"
    assert classify_agreement(["bullish", "bearish"]) == "mixed"
    assert classify_agreement(["mixed", "neutral"]) == "mixed"
    assert classify_agreement(["neutral"]) == "neutral_or_insufficient"


def mixed_analysis() -> dict:
    return {
        "trend": {"direction": "uptrend"},
        "rsi": [{"time": "2026-01-01T00:00:00", "value": 50.0}],
        "macd": {"histogram": [{"time": "2026-01-01T00:00:00", "value": -0.8}]},
        "moving_averages": {
            "SMA short": [{"time": "2026-01-01T00:00:00", "value": 110.0}],
            "SMA long": [{"time": "2026-01-01T00:00:00", "value": 100.0}],
        },
        "patterns": {
            "patterns": [
                {
                    "name": "Bearish engulfing",
                    "direction": "bearish",
                    "explanation": "Historical negative shape.",
                    "time": "2026-01-01T00:00:00",
                }
            ]
        },
        "volume": {
            "observation": "unavailable",
            "price_relation": "Price-volume relationship unavailable.",
        },
        "volatility": {"classification": "insufficient"},
        "support_resistance": {"supports": [], "resistances": []},
    }


def test_evidence_includes_all_categories_when_signals_conflict():
    evidence = build_evidence_items(mixed_analysis(), "1d")
    categories = {item.category for item in evidence}
    assert {"bullish", "bearish", "neutral", "conflicting", "informational"} <= categories
    conflict = next(item for item in evidence if item.category == "conflicting")
    assert "mixed" in conflict.detail.lower()
    assert all(item.interval == "1d" for item in evidence)


def test_structured_report_includes_uncertainty_and_data_quality():
    report = build_structured_report(
        mixed_analysis(), "TEST", "1d", "6mo", source="live"
    )
    assert report.symbol == "TEST"
    assert report.interval == "1d"
    assert report.source == "live"
    assert report.uncertainty in ("moderate", "high")
    assert report.data_quality in ("limited", "unavailable")
    assert any("volume" in note.lower() for note in report.data_notes)
    assert "not financial advice" in report.disclaimer.lower()


def test_structured_report_marks_old_candles_stale_even_when_just_fetched(monkeypatch):
    frame = market_data.generate_demo_data("AAPL", "1d", "1mo", count=40)
    frame.index = pd.date_range("2020-01-01", periods=len(frame), freq="D", tz="UTC")
    snapshot = AdapterSnapshot(
        symbol="AAPL",
        interval="1d",
        range="1mo",
        source="live",
        frame=frame,
        note="Historical public snapshot.",
        provider="Yahoo Finance",
        fetched_at=datetime.now(timezone.utc),
    )
    monkeypatch.setattr(
        multi_timeframe_service,
        "fetch_snapshot",
        lambda *_args, **_kwargs: snapshot,
    )

    report = build_single_report("AAPL", "1d", "1mo")

    assert report.data_stale is True
    assert report.freshness_seconds > 300 * 24 * 60 * 60
    assert "stale" in report.source_label.lower()
    assert report.uncertainty == "high"
    assert report.data_quality == "limited"


def test_demo_adapter_is_read_only_boundary():
    adapter = DemoMarketDataAdapter()
    capabilities = adapter.describe_capabilities()
    assert "read OHLCV candles" in capabilities
    assert "no order placement" in capabilities
    assert "no broker connection" in capabilities
    assert not hasattr(adapter, "buy")
    assert not hasattr(adapter, "sell")
    assert not hasattr(adapter, "place_order")
