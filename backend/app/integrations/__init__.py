"""Future-compatible boundaries for external applications.

Phase 4 only exposes a read-only/demo market-data adapter. There is no broker
connection, account access, order placement, or live-money capability here.
"""

from .trading_app_adapter import (
    AdapterSnapshot,
    DemoMarketDataAdapter,
    ReadOnlyMarketDataAdapter,
)

__all__ = [
    "AdapterSnapshot",
    "DemoMarketDataAdapter",
    "ReadOnlyMarketDataAdapter",
]
