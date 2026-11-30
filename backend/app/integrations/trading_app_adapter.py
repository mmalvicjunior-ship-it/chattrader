"""Read-only/demo integration boundary for future trading applications.

This module deliberately exposes only OHLCV snapshot access. It is a scaffold for
future read-only integrations, not a broker client: there are no account,
order, position, or funds-transfer methods, and no credentials are read here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import pandas as pd

from app.data import MarketData, get_ohlcv, latest_candle_is_complete


@dataclass(frozen=True)
class AdapterSnapshot:
    """A labelled OHLCV snapshot supplied by an integration adapter."""

    symbol: str
    interval: str
    range: str
    source: str  # "live" or "demo"
    frame: pd.DataFrame
    note: str
    provider: str = "Yahoo Finance"
    provider_status: str = "ok"
    provider_error: str | None = None
    latest_candle_complete: bool | None = None
    fetched_at: Any | None = None
    data_mode: str = "historical_snapshot"
    connection_type: str = "public_https"


class ReadOnlyMarketDataAdapter(Protocol):
    """Minimal future-facing interface: read candles, never act on them."""

    name: str
    mode: str

    def get_snapshot(
        self, symbol: str, interval: str, range_: str
    ) -> AdapterSnapshot:
        """Return a labelled OHLCV snapshot."""
        ...

    def describe_capabilities(self) -> list[str]:
        """Describe what this adapter can do, for UI/documentation purposes."""
        ...


class DemoMarketDataAdapter:
    """Local adapter backed by the existing free/demo market-data loader."""

    name = "local-free-market-data"
    mode = "read-only-demo"

    def get_snapshot(
        self, symbol: str, interval: str, range_: str
    ) -> AdapterSnapshot:
        data: MarketData = get_ohlcv(symbol, interval, range_, allow_demo=True)
        if data.source == "live":
            note = (
                f"Read from {data.provider}; values may be delayed. "
                "The newest candle may still be in progress."
            )
        else:
            note = (
                "Simulated demo data from the offline fallback; not real market prices. "
                f"Provider failure: {data.provider_error or 'unspecified problem'}."
            )
        return AdapterSnapshot(
            symbol=data.symbol or symbol.strip().upper(),
            interval=interval.strip().lower(),
            range=range_.strip().lower(),
            source=data.source,
            frame=data.frame,
            note=note,
            provider=data.provider,
            provider_status=data.provider_status,
            provider_error=data.provider_error,
            latest_candle_complete=(
                latest_candle_is_complete(data.frame, interval.strip().lower())
                if data.completeness_known
                else None
            ),
            fetched_at=data.fetched_at,
            data_mode=data.data_mode,
            connection_type=data.connection_type,
        )

    def describe_capabilities(self) -> list[str]:
        return [
            "read OHLCV candles",
            "label data source and provider as live or demo",
            "use the offline demo fallback",
            "no account access",
            "no order placement",
            "no broker connection",
        ]
