"""Unified market discovery and independent cross-market comparison.

This service orchestrates the existing provider registry and market-data layer.
It does not add another fetch chain, chart engine, or trading engine. Every row
keeps the provider, native symbol, timestamp, freshness, and source that
actually supplied it. Failures are reported as failures; they are never turned
into neutral signals or demo prices.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from itertools import combinations
from math import isfinite
from statistics import median
from threading import BoundedSemaphore
from typing import Any

from app.data import (
    DEMO_PROVIDER,
    MarketDataError,
    completed_candle_frame,
    get_ohlcv,
    latest_candle_is_complete,
    latest_candle_is_stale,
    validate_interval,
    validate_range,
)
from app.data.kraken_client import RANGE_SECONDS
from app.integrations import provider_registry
from app.models.schemas import (
    EDUCATIONAL_DISCLAIMER,
    MarketComparisonDifference,
    MarketComparisonFailure,
    MarketComparisonGroup,
    MarketComparisonItem,
    MarketComparisonRequest,
    MarketComparisonResponse,
    MarketExplorerFailure,
    MarketExplorerItem,
    MarketExplorerRequest,
    MarketExplorerResponse,
)
from app.services.analysis_service import build_analysis
from app.services.evidence_service import (
    build_structured_report,
    summarize_evidence,
)

DEFAULT_EXPLORER_RANGE = "1mo"
DEFAULT_COMPARISON_RANGE = "1mo"
MAX_COMPARISON_MARKETS = 6
EXPLORER_MAX_WORKERS = 6
EXPLORER_PROVIDER_CONCURRENCY = 2


def _generated_at() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _display_error(error: Exception) -> str:
    return str(error) or error.__class__.__name__


def _resolve_catalog_item(provider_id: str, symbol: str) -> dict[str, Any]:
    resolved = provider_registry.resolve_market_symbol(provider_id, symbol)
    if resolved is None:
        raise MarketDataError(
            f"{provider_id} does not support {symbol}. No substitute instrument was used."
        )
    catalog = {
        item["symbol"]: item
        for item in provider_registry.list_market_catalog()
        if item["provider_id"] == provider_id
    }
    item = catalog.get(resolved["symbol"])
    if item is None:
        raise MarketDataError(
            f"The registry has no catalogue entry for {provider_id}/{resolved['symbol']}."
        )
    return item


def _choose_interval(item: dict[str, Any], requested: str | None) -> str:
    timeframes = list(item.get("timeframes") or [])
    if requested:
        interval = validate_interval(requested)
        if timeframes and interval not in timeframes:
            raise MarketDataError(
                f"{item['provider']} does not support {interval} candles. "
                "Supported: " + ", ".join(timeframes) + "."
            )
        return interval
    default = item.get("default_interval")
    if default and (not timeframes or default in timeframes):
        return str(default)
    for preferred in ("1d", "1h", "1m"):
        if preferred in timeframes:
            return preferred
    return timeframes[0] if timeframes else "1d"


def _choose_range(requested: str | None, fallback: str) -> str:
    return validate_range(requested) if requested else fallback


def _movement(
    frame, interval: str, range_: str
) -> tuple[str | None, float | None, float | None, float | None, str | None]:
    """Compute a comparable historical move from completed candles.

    A provider that ignores the requested range (Kraken previously returned its
    full 720-candle history for ``1mo``) used to produce a correctly calculated
    percentage for the wrong window. Reject rows whose actual span is
    implausible instead of reporting a mislabelled move. Returns
    ``(candle_time, close, change, percent, note)``.
    """
    empty: tuple[str | None, float | None, float | None, float | None, str | None] = (
        None, None, None, None, None
    )
    if frame is None or len(frame) == 0:
        return empty

    # Use completed candles so the newest in-progress row is never an endpoint
    # of a labelled historical movement.
    evaluated = completed_candle_frame(frame, interval)
    if evaluated is None or len(evaluated) < 2:
        return empty

    # Ordering and duplicate checks belong here, not in a provider-specific
    # client: a duplicated or out-of-order observation would silently change
    # which candles are treated as the window's endpoints.
    if bool(getattr(evaluated.index, "has_duplicates", False)):
        return empty
    evaluated = evaluated.sort_index()
    try:
        eval_closes = [float(value) for value in evaluated["close"].tolist()]
    except (KeyError, TypeError, ValueError):
        return empty
    if len(eval_closes) < 2:
        return empty
    if not all(isfinite(value) and value > 0 for value in eval_closes):
        note = (
            "Provider candles contain a missing, non-positive or non-finite "
            "price; movement is withheld until the observation is valid."
        )
        return str(evaluated.index[-1]), eval_closes[-1], None, None, note

    expected = RANGE_SECONDS.get(range_)
    if expected:
        try:
            span = (evaluated.index[-1] - evaluated.index[0]).total_seconds()
        except (TypeError, ValueError):
            span = None
        if span is not None and (
            span < expected * 0.5 or span > expected * 1.5 + 86_400
        ):
            note = (
                f"Provider candles span {span / 86_400:.0f} days, which does not "
                f"match the requested {range_} window; movement is withheld."
            )
            return str(evaluated.index[-1]), eval_closes[-1], None, None, note

    first = eval_closes[0]
    close = eval_closes[-1]
    # Reject an endpoint whose price basis is inconsistent with its neighbours
    # (for example a USD/USDT unit mix-up or a single corrupt observation)
    # rather than presenting it as a genuine one-month move.
    head = median(eval_closes[:3])
    tail = median(eval_closes[-3:])
    if (
        first > head * 10 or first < head / 10
        or close > tail * 10 or close < tail / 10
    ):
        note = (
            "Endpoint prices are inconsistent with neighbouring candles "
            "(possible mismatched price units or an invalid observation); "
            "movement is withheld."
        )
        return str(evaluated.index[-1]), close, None, None, note

    change = close - first
    percent = (change / first * 100.0) if first else None
    return str(evaluated.index[-1]), close, change, percent, None


def _load_one(
    *,
    provider_id: str,
    symbol: str,
    interval_request: str | None,
    range_request: str | None,
    fallback_range: str,
    include_report: bool,
) -> dict[str, Any]:
    """Load one independent historical snapshot through the existing data layer."""
    catalog_item = _resolve_catalog_item(provider_id, symbol)
    interval = _choose_interval(catalog_item, interval_request)
    range_ = _choose_range(range_request, fallback_range)

    data = get_ohlcv(
        symbol,
        interval,
        range_,
        allow_demo=False,
        provider=provider_id,
    )
    if data.frame is None or len(data.frame) == 0:
        raise MarketDataError(
            f"{catalog_item['provider']} returned no candles for {symbol}; "
            "no value was invented."
        )
    if latest_candle_is_stale(data.frame, interval):
        age = data.latest_candle_age_seconds
        age_text = f"{age:.0f} seconds old" if age is not None else "of unknown age"
        raise MarketDataError(
            f"{catalog_item['provider']} returned stale historical data "
            f"({symbol}'s latest candle is {age_text})."
        )

    candle_time, close, change, change_percent, movement_note = _movement(
        data.frame, interval, range_
    )
    latest_complete = (
        latest_candle_is_complete(data.frame, interval)
        if data.completeness_known
        else None
    )
    note = data.note
    if movement_note:
        note = f"{note} {movement_note}".strip()
    if data.provider != catalog_item["provider"]:
        note = (
            f"Requested {catalog_item['provider']}; {data.provider} supplied the data. "
            + note
        )

    result: dict[str, Any] = {
        "catalog_item": catalog_item,
        "provider_id": provider_id,
        "provider": data.provider,
        "requested_provider": catalog_item["provider"],
        "symbol": data.symbol or catalog_item["symbol"],
        "native_symbol": catalog_item["native_symbol"],
        "asset_class": catalog_item["asset_class"],
        "interval": interval,
        "range": range_,
        "candle_time": candle_time,
        "close": close,
        "change": change,
        "change_percent": change_percent,
        "source": data.source,
        "provider_status": data.provider_status,
        "data_mode": data.data_mode,
        "fetched_at": data.fetched_at_iso,
        "freshness_seconds": data.freshness_seconds,
        "latest_candle_complete": latest_complete,
        "live_ticks": bool(catalog_item.get("live_ticks")),
        "note": note,
        "frame": data.frame,
        "report": None,
        "evidence_summary": None,
    }

    if include_report:
        analysis = build_analysis(data.frame, interval)
        report = build_structured_report(
            analysis,
            result["symbol"],
            interval,
            range_,
            data.source,
            provider=data.provider,
            provider_status=data.provider_status,
            provider_error=data.provider_error,
            fetched_at=data.fetched_at_iso,
            latest_candle_time=data.latest_candle_at_iso,
            data_stale=False,
            data_mode=data.data_mode,
            connection_type=data.connection_type,
            latest_candle_complete=latest_complete,
        )
        result["report"] = report
        result["evidence_summary"] = summarize_evidence(report.evidence)
    return result


def _explorer_item(result: dict[str, Any]) -> MarketExplorerItem:
    return MarketExplorerItem(
        provider_id=result["provider_id"],
        provider=result["provider"],
        symbol=result["symbol"],
        native_symbol=result["native_symbol"],
        asset_class=result["asset_class"],
        interval=result["interval"],
        range=result["range"],
        candle_time=result["candle_time"],
        close=result["close"],
        change=result["change"],
        change_percent=result["change_percent"],
        source=result["source"],
        provider_status=result["provider_status"],
        data_mode=result["data_mode"],
        fetched_at=result["fetched_at"],
        freshness_seconds=result["freshness_seconds"],
        latest_candle_complete=result["latest_candle_complete"],
        live_ticks=result["live_ticks"],
        note=result["note"],
    )


def build_market_explorer(request: MarketExplorerRequest) -> MarketExplorerResponse:
    """Return a bounded, provider-attributed historical quote grid."""
    catalog = provider_registry.list_market_catalog()
    search = (request.search or "").strip().upper()
    asset_class = (request.asset_class or "").strip().lower()

    selected = []
    for item in catalog:
        if not item.get("historical_candles"):
            continue
        if request.provider_id and item["provider_id"] != request.provider_id:
            continue
        if asset_class and item["asset_class"].lower() != asset_class:
            continue
        if search and search not in " ".join(
            (
                item["symbol"],
                item["native_symbol"],
                item["provider"],
                item["asset_class"],
                item["provider_id"],
            )
        ).upper():
            continue
        selected.append(item)
    selected = selected[: request.limit]

    items: list[MarketExplorerItem] = []
    failures: list[MarketExplorerFailure] = []
    provider_slots = {
        provider_id: BoundedSemaphore(EXPLORER_PROVIDER_CONCURRENCY)
        for provider_id in {item["provider_id"] for item in selected}
    }

    def load_market(item: dict[str, Any]) -> MarketExplorerItem | MarketExplorerFailure:
        try:
            with provider_slots[item["provider_id"]]:
                result = _load_one(
                    provider_id=item["provider_id"],
                    symbol=item["symbol"],
                    interval_request=request.interval,
                    range_request=request.range,
                    fallback_range=DEFAULT_EXPLORER_RANGE,
                    include_report=False,
                )
            if result["change_percent"] is None:
                raise MarketDataError(
                    f"{item['provider']} returned fewer than two candles for "
                    f"{item['symbol']}; no comparable movement is available."
                )
            return _explorer_item(result)
        except Exception as error:  # one provider/symbol must not break the grid
            return MarketExplorerFailure(
                provider_id=item["provider_id"],
                provider=item["provider"],
                symbol=item["symbol"],
                asset_class=item["asset_class"],
                reason=_display_error(error),
            )

    if selected:
        with ThreadPoolExecutor(
            max_workers=min(EXPLORER_MAX_WORKERS, len(selected))
        ) as executor:
            futures = {
                executor.submit(load_market, item): index
                for index, item in enumerate(selected)
            }
            results: dict[int, MarketExplorerItem | MarketExplorerFailure] = {}
            for future in as_completed(futures):
                results[futures[future]] = future.result()
            for index in range(len(selected)):
                result = results[index]
                if isinstance(result, MarketExplorerFailure):
                    failures.append(result)
                else:
                    items.append(result)

    items.sort(
        key=lambda row: (
            row.asset_class,
            row.provider,
            row.symbol,
        )
    )
    failures.sort(key=lambda row: (row.provider, row.symbol))
    return MarketExplorerResponse(
        items=items,
        failures=failures,
        requested_count=len(selected),
        returned_count=len(items),
        generated_at=_generated_at(),
        note=(
            "Historical public-chart snapshots only. Live ticks are a separate stream "
            "and do not appear here. A failed market is listed, never replaced."
        ),
        disclaimer=EDUCATIONAL_DISCLAIMER,
    )


def _comparison_item(result: dict[str, Any]) -> MarketComparisonItem:
    return MarketComparisonItem(
        provider_id=result["provider_id"],
        provider=result["provider"],
        symbol=result["symbol"],
        native_symbol=result["native_symbol"],
        asset_class=result["asset_class"],
        interval=result["interval"],
        range=result["range"],
        candle_time=result["candle_time"],
        close=result["close"],
        change=result["change"],
        change_percent=result["change_percent"],
        source=result["source"],
        provider_status=result["provider_status"],
        data_mode=result["data_mode"],
        fetched_at=result["fetched_at"],
        freshness_seconds=result["freshness_seconds"],
        latest_candle_complete=result["latest_candle_complete"],
        live_ticks=result["live_ticks"],
        evidence_summary=result["evidence_summary"],
        report=result["report"],
        note=result["note"],
    )


def _differences(items: list[MarketComparisonItem]) -> list[MarketComparisonDifference]:
    by_symbol: dict[str, list[MarketComparisonItem]] = {}
    for item in items:
        by_symbol.setdefault(item.symbol, []).append(item)

    differences: list[MarketComparisonDifference] = []
    for symbol, rows in by_symbol.items():
        for first, second in combinations(rows, 2):
            if first.provider_id == second.provider_id:
                continue
            if first.close is None or second.close is None or not second.close or not first.close:
                continue
            absolute = first.close - second.close
            percent = absolute / second.close * 100.0
            differences.append(
                MarketComparisonDifference(
                    symbol=symbol,
                    provider_a=first.provider,
                    provider_b=second.provider,
                    provider_id_a=first.provider_id,
                    provider_id_b=second.provider_id,
                    price_a=first.close,
                    price_b=second.close,
                    absolute_difference=absolute,
                    percent_difference=percent,
                    fetched_at_a=first.fetched_at,
                    fetched_at_b=second.fetched_at,
                    note=(
                        "Arithmetic gap between two independent snapshots. Timestamps may "
                        "differ; this is not a synchronized quote and no price was blended."
                    ),
                )
            )
    return differences


def _group_summary(group: MarketComparisonGroup) -> str:
    ranked = sorted(
        (item for item in group.items if item.change_percent is not None),
        key=lambda item: item.change_percent or 0.0,
        reverse=True,
    )
    if not ranked:
        return (
            f"{len(group.items)} instrument(s), but no comparable percentage movement "
            "was available. Missing data is not treated as neutral."
        )
    strongest = ranked[0]
    weakest = ranked[-1]
    return (
        f"{len(group.items)} instrument(s). Largest positive historical change: "
        f"{strongest.symbol} {strongest.change_percent:+.2f}%. Weakest: "
        f"{weakest.symbol} {weakest.change_percent:+.2f}%. "
        "Changes are historical snapshot movements, not forecasts."
    )


def build_market_comparison(
    request: MarketComparisonRequest,
) -> MarketComparisonResponse:
    """Compare independently fetched markets without merging or inventing data."""
    items: list[MarketComparisonItem] = []
    failures: list[MarketComparisonFailure] = []
    seen: set[tuple[str, str]] = set()

    for market in request.markets[:MAX_COMPARISON_MARKETS]:
        key = (market.provider_id, market.symbol.strip().upper())
        if key in seen:
            continue
        seen.add(key)
        try:
            result = _load_one(
                provider_id=market.provider_id,
                symbol=market.symbol,
                interval_request=market.interval,
                range_request=market.range,
                fallback_range=DEFAULT_COMPARISON_RANGE,
                include_report=request.include_evidence,
            )
            items.append(_comparison_item(result))
        except Exception as error:  # failure isolation: keep the other markets
            failures.append(
                MarketComparisonFailure(
                    provider_id=market.provider_id,
                    symbol=market.symbol,
                    reason=_display_error(error),
                )
            )

    items.sort(
        key=lambda item: (
            item.asset_class,
            -(item.change_percent if item.change_percent is not None else float("-inf")),
            item.symbol,
        )
    )

    grouped: dict[str, list[MarketComparisonItem]] = {}
    for item in items:
        grouped.setdefault(item.asset_class, []).append(item)
    groups = [
        MarketComparisonGroup(
            asset_class=asset_class,
            items=rows,
            summary="",
        )
        for asset_class, rows in sorted(grouped.items())
    ]
    for group in groups:
        group.summary = _group_summary(group)

    provider_count = len({item.provider_id for item in items})
    summary = (
        f"Compared {len(items)} instrument(s) across {provider_count} independent "
        f"provider(s). {len(failures)} requested market(s) were unavailable and are "
        "listed separately. Prices and timestamps remain provider-specific; only "
        "percentage changes over each row's stated range are ranked."
    )
    methodology = (
        "Each row is fetched through the registered provider adapter with an explicit "
        "symbol and interval. No missing price is filled, no provider is substituted, "
        "and no prices are combined. Percentage movement is last close minus first "
        "close in that row's historical snapshot. Same-symbol price gaps are arithmetic "
        "comparisons of independent snapshots with their own timestamps. Educational "
        "analysis only; not financial advice or a prediction. " + EDUCATIONAL_DISCLAIMER
    )
    return MarketComparisonResponse(
        items=items,
        groups=groups,
        differences=_differences(items),
        failures=failures,
        summary=summary,
        methodology=methodology,
        generated_at=_generated_at(),
        disclaimer=EDUCATIONAL_DISCLAIMER,
    )


def build_comparison_from_contexts(markets: list[Any]) -> MarketComparisonResponse:
    """Adapter for chat contexts, which use the same provider/symbol/timeframe fields."""
    normalized = [
        {
            "provider_id": item.provider_id,
            "symbol": item.symbol,
            "interval": item.interval,
            "range": item.range,
        }
        for item in markets
    ]
    return build_market_comparison(
        MarketComparisonRequest(markets=normalized, include_evidence=True)
    )
