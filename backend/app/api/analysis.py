"""Analysis endpoint combining indicators, levels, trend, and explanations."""

from fastapi import APIRouter, HTTPException, Query

from app.data import (
    MarketDataError,
    get_ohlcv,
    latest_candle_is_complete,
    latest_candle_is_stale,
    validate_interval,
)
from app.models.schemas import AnalysisResponse
from app.services.analysis_service import build_analysis

router = APIRouter(tags=["analysis"])


@router.get("/api/analysis", response_model=AnalysisResponse)
def analysis(
    symbol: str = Query(default="AAPL", max_length=20),
    interval: str = Query(default="1d"),
    range_: str = Query(default="6mo", alias="range"),
    provider: str = Query(default="deriv", max_length=32),
) -> AnalysisResponse:
    """Return technical observations with plain-language, non-predictive explanations."""
    try:
        validated_interval = validate_interval(interval)
        data = get_ohlcv(symbol, validated_interval, range_, provider=provider)
    except MarketDataError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    result = build_analysis(data.frame, interval=validated_interval)
    data_stale = latest_candle_is_stale(data.frame, validated_interval)
    return AnalysisResponse(
        symbol=data.symbol or symbol.strip().upper(),
        interval=validated_interval,
        range=range_.strip().lower(),
        source=data.source,  # type: ignore[arg-type]
        provider=data.provider,
        provider_status=data.provider_status,  # type: ignore[arg-type]
        provider_error=data.provider_error,
        latest_candle_complete=(
            latest_candle_is_complete(data.frame, validated_interval)
            if data.completeness_known
            else None
        ),
        data_stale=data_stale,
        fetched_at=data.fetched_at_iso,
        freshness_seconds=data.freshness_seconds,
        data_mode=data.data_mode,
        connection_type=data.connection_type,
        **result,
    )
