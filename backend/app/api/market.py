"""Market-data endpoint."""

from datetime import datetime

from fastapi import APIRouter, HTTPException, Query

from app.data import (
    MarketDataError,
    get_ohlcv,
    latest_candle_is_complete,
    latest_candle_is_stale,
    validate_interval,
)
from app.models.schemas import Candle, MarketDataResponse

router = APIRouter(tags=["market"])


def frame_to_candles(frame) -> list[Candle]:
    """Convert a Pandas OHLCV frame into JSON-friendly Pydantic models."""
    candles: list[Candle] = []
    for timestamp, row in frame.iterrows():
        candles.append(
            Candle(
                time=datetime.fromisoformat(str(timestamp)).isoformat(),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row["volume"]),
            )
        )
    return candles


@router.get("/api/market/data", response_model=MarketDataResponse)
def market_data(
    symbol: str = Query(default="AAPL", max_length=20),
    interval: str = Query(default="1d"),
    range_: str = Query(default="6mo", alias="range"),
    provider: str = Query(default="deriv", max_length=32),
) -> MarketDataResponse:
    """Return OHLCV candles from the selected public provider or labelled demo data."""
    try:
        validated_interval = validate_interval(interval)
        data = get_ohlcv(symbol, validated_interval, range_, provider=provider)
    except MarketDataError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    if validated_interval == "4h" and data.note.startswith("4h candles are"):
        # The data layer's shared note already includes the source-specific base
        # note, so do not assemble a second 4h note here. Deriv supplies native
        # 4h candles and keeps its own provenance note instead.
        note = data.note
    elif data.source == "live":
        note = (
            f"{data.note} Charts may include the newest in-progress candle; bot "
            "decisions use completed candles only."
        )
    else:
        note = (
            "Simulated demo data because public market data was unavailable. "
            f"Provider failure: {data.provider_error or 'unspecified problem'}. "
            "Not real market prices."
        )
    data_stale = latest_candle_is_stale(data.frame, validated_interval)
    if data_stale:
        note += " The latest historical candle is stale; it is not a current market observation."
    return MarketDataResponse(
        symbol=data.symbol or symbol.strip().upper(),
        interval=validated_interval,
        range=range_.strip().lower(),
        source=data.source,  # type: ignore[arg-type]
        provider=data.provider,
        candles=frame_to_candles(data.frame),
        note=note,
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
    )
