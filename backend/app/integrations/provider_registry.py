"""Provider-independent, read-only market-data adapter registry.

This module is an additive architecture layer. It does not replace the existing
Deriv/Yahoo fetch chain; it describes providers, exposes honest connection state,
and gives the backend one common interface for future adapters. No provider in
this registry can place an order, read a real account, or accept credentials.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import time
from typing import Any, Protocol

from app.data import (
    DERIV_ASSET_CLASSES,
    DERIV_PROVIDER,
    DERIV_SYMBOLS,
    DEMO_PROVIDER,
    KRAKEN_ASSET_CLASSES,
    KRAKEN_PROVIDER,
    KRAKEN_SYMBOLS,
    MT4_PROVIDER,
    MT4_PROVIDER_ID,
    MT5_PROVIDER,
    MT5_PROVIDER_ID,
    PUBLIC_CHART_ASSET_CLASSES,
    PUBLIC_CHART_SYMBOLS,
    YAHOO_PROVIDER,
    MarketDataError,
    get_ohlcv,
    latest_candle_is_complete,
    normalize_symbol,
    validate_interval,
    validate_range,
)
from app.data import deriv_client, kraken_client, market_data, mt4_client, mt5_client
from app.integrations.trading_app_adapter import AdapterSnapshot

PROVIDER_LOGOS = {
    "deriv": "./assets/platforms/deriv.ico",
    "kraken": "./assets/platforms/kraken.svg",
    "yahoo-finance": "./assets/platforms/yahoo.svg",
    "metatrader-5": "./assets/platforms/metatrader5.ico",
    "metatrader-4": "./assets/platforms/metatrader4.ico",
    "ctrader": "./assets/platforms/ctrader.ico",
    "oanda": "./assets/platforms/oanda.ico",
    "interactive-brokers": "./assets/platforms/interactive-brokers.ico",
    "tradingview": "./assets/platforms/tradingview.ico",
}

# One source of truth for the market the UI should select when the user switches
# provider. Display symbols stay stable; native codes are what each public API
# actually accepts. This registry is exposed through /api/providers so the browser
# never needs a second, hardcoded symbol table.
DEFAULT_MARKET_SELECTION: dict[str, dict[str, str]] = {
    "deriv": {
        "symbol": "R50",
        "native_symbol": DERIV_SYMBOLS["R50"],
        "interval": "1m",
    },
    "kraken": {
        "symbol": "BTCUSD",
        "native_symbol": KRAKEN_SYMBOLS["BTCUSD"],
        "interval": "1m",
    },
    "yahoo-finance": {
        "symbol": "AAPL",
        "native_symbol": PUBLIC_CHART_SYMBOLS["AAPL"]["native_symbol"],
        "interval": "1d",
    },
}


@dataclass(frozen=True)
class ProviderDescriptor:
    """Static capability metadata derived from official provider documentation."""

    id: str
    name: str
    readiness: str
    connection_type: str
    capabilities: dict[str, bool]
    credentials: str
    cost: str
    documentation: str
    note: str
    markets: list[str]
    timeframes: list[str]
    instruments: list[str]
    role: str = "external"
    visible: bool = True
    implemented: bool = True
    default_symbol: str | None = None
    default_native_symbol: str | None = None
    supported_symbols: dict[str, str] = field(default_factory=dict)
    asset_classes: dict[str, str] = field(default_factory=dict)
    live_intervals: list[str] = field(default_factory=list)
    default_interval: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "logo": PROVIDER_LOGOS.get(self.id, ""),
            "readiness": self.readiness,
            "role": self.role,
            "visible": self.visible,
            "implemented": self.implemented,
            "connection_type": self.connection_type,
            "capabilities": dict(self.capabilities),
            "markets": list(self.markets),
            "timeframes": list(self.timeframes),
            "instruments": list(self.instruments),
            "default_symbol": self.default_symbol,
            "default_native_symbol": self.default_native_symbol,
            "supported_symbols": dict(self.supported_symbols),
            "asset_classes": dict(self.asset_classes),
            "live_intervals": list(self.live_intervals),
            "default_interval": self.default_interval,
            "credentials": self.credentials,
            "cost": self.cost,
            "documentation": self.documentation,
            "note": self.note,
        }


class MarketDataProvider(Protocol):
    """Common read-only interface implemented by every registered provider."""

    descriptor: ProviderDescriptor

    def status_snapshot(self) -> dict[str, Any]:
        """Return the current, honest connection state without assuming success."""
        ...

    def test_connection(self) -> dict[str, Any]:
        """Run any safe provider check allowed for this integration."""
        ...

    def get_snapshot(
        self, symbol: str, interval: str, range_: str
    ) -> AdapterSnapshot:
        """Return a normalised snapshot or an explicit error; never substitute."""
        ...


def _freshness_seconds(last_success_at: str | None) -> float | None:
    if not last_success_at:
        return None
    try:
        parsed = datetime.fromisoformat(last_success_at.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - parsed).total_seconds())


def _status_base(provider: MarketDataProvider, status: str, detail: str) -> dict[str, Any]:
    descriptor = provider.descriptor
    return {
        "provider_id": descriptor.id,
        "provider": descriptor.name,
        "status": status,
        "detail": detail,
        "readiness": descriptor.readiness,
        "role": descriptor.role,
        "visible": descriptor.visible,
        "connection_type": descriptor.connection_type,
        "implemented": descriptor.implemented,
        "capabilities": dict(descriptor.capabilities),
        "last_success_at": None,
        "last_error": None,
        "last_error_at": None,
        "data_freshness_seconds": None,
        "markets": list(descriptor.markets),
        "timeframes": list(descriptor.timeframes),
        "instruments": list(descriptor.instruments),
        "default_symbol": descriptor.default_symbol,
        "default_native_symbol": descriptor.default_native_symbol,
        "supported_symbols": dict(descriptor.supported_symbols),
        "asset_classes": dict(descriptor.asset_classes),
        "live_intervals": list(descriptor.live_intervals),
        "default_interval": descriptor.default_interval,
        "rate_limit_note": "",
        "streaming": {},
        "documentation": descriptor.documentation,
        "credentials": descriptor.credentials,
        "cost": descriptor.cost,
    }


class DerivProvider:
    """Backed by the existing verified public WebSocket historical client."""

    def __init__(self) -> None:
        self.descriptor = ProviderDescriptor(
            id="deriv",
            name=DERIV_PROVIDER,
            readiness="supported",
            connection_type="public_websocket",
            capabilities={
                "historical_candles": True,
                "live_ticks": True,
                "account_info": True,
                "demo_account_documented": True,
                "order_placement": False,
            },
            credentials="None for public market data. Optional existing-account recognition uses a read-only-scoped token once (never stored).",
            cost=(
                "Free public endpoint today. Deriv documents limits and reserves the "
                "right to change them; no permanent access is promised."
            ),
            documentation="https://developers.deriv.com/docs/intro/api-overview/",
            note=(
                "Native historical OHLC candles and validated public ticks are enabled. "
                "Live ticks update the chart's current candle only; indicators use "
                "completed historical candles."
            ),
            markets=list(deriv_client.SUPPORTED_MARKETS),
            timeframes=list(deriv_client.SUPPORTED_TIMEFRAMES),
            instruments=list(DERIV_SYMBOLS),
            implemented=True,
            default_symbol=DEFAULT_MARKET_SELECTION["deriv"]["symbol"],
            default_native_symbol=DEFAULT_MARKET_SELECTION["deriv"]["native_symbol"],
            supported_symbols=dict(DERIV_SYMBOLS),
            asset_classes=dict(DERIV_ASSET_CLASSES),
            live_intervals=list(deriv_client.LIVE_TICK_INTERVALS),
            default_interval=DEFAULT_MARKET_SELECTION["deriv"]["interval"],
        )

    def status_snapshot(self) -> dict[str, Any]:
        snapshot = deriv_client.status_snapshot()
        result = _status_base(self, snapshot["status"], snapshot["detail"])
        result.update(
            {
                "implemented": True,
                "last_success_at": snapshot["last_success_at"],
                "last_error": snapshot["last_error"],
                "last_error_at": snapshot.get("last_error_at"),
                "last_symbol": snapshot["last_symbol"],
                "last_candle_count": snapshot["last_candle_count"],
                "success_count": snapshot["success_count"],
                "data_freshness_seconds": _freshness_seconds(
                    snapshot["last_success_at"]
                ),
                "timeframes": list(snapshot["timeframes"]),
                "rate_limit_note": snapshot["rate_limit_note"],
                "streaming": deriv_client.describe_live_stream(),
            }
        )
        return result

    def test_connection(self) -> dict[str, Any]:
        deriv_client.probe_connection()
        return self.status_snapshot()

    def get_snapshot(
        self, symbol: str, interval: str, range_: str
    ) -> AdapterSnapshot:
        display = normalize_symbol(symbol)
        if display not in DERIV_SYMBOLS:
            raise MarketDataError(
                f"Deriv adapter supports only curated symbols: {', '.join(DERIV_SYMBOLS)}."
            )
        data = get_ohlcv(
            display,
            validate_interval(interval),
            validate_range(range_),
            allow_demo=False,
        )
        if data.provider != DERIV_PROVIDER:
            raise MarketDataError(
                "Deriv data was unavailable; no different instrument was substituted."
            )
        return AdapterSnapshot(
            symbol=data.symbol or display,
            interval=validate_interval(interval),
            range=validate_range(range_),
            source=data.source,
            frame=data.frame,
            note=data.note,
            provider=data.provider,
            provider_status=data.provider_status,
            provider_error=data.provider_error,
            latest_candle_complete=(
                latest_candle_is_complete(data.frame, validate_interval(interval))
                if data.completeness_known
                else None
            ),
            fetched_at=data.fetched_at,
            data_mode=data.data_mode,
            connection_type=data.connection_type,
        )


class KrakenProvider:
    """Backed by Kraken's public REST OHLC and public v2 trade stream."""

    def __init__(self) -> None:
        self.descriptor = ProviderDescriptor(
            id="kraken",
            name=KRAKEN_PROVIDER,
            readiness="supported",
            connection_type="public_https",
            capabilities={
                "historical_candles": True,
                "live_ticks": True,
                "account_info": True,
                "demo_account_documented": False,
                "order_placement": False,
            },
            credentials="None for public market data. Optional existing-account recognition uses a read/query-only API key once (never stored).",
            cost=(
                "Free public endpoints today. Kraken documents the endpoints as "
                "unauthenticated and may change availability; no permanent access is promised."
            ),
            documentation="https://docs.kraken.com/api/docs/rest-api/get-ohlc-data",
            note=(
                "Native historical OHLC candles and validated public trade ticks are "
                "enabled for curated crypto pairs. Live trades update the chart's "
                "current candle only; indicators use completed historical candles."
            ),
            markets=list(kraken_client.SUPPORTED_MARKETS),
            timeframes=list(kraken_client.SUPPORTED_TIMEFRAMES),
            instruments=list(KRAKEN_SYMBOLS),
            implemented=True,
            default_symbol=DEFAULT_MARKET_SELECTION["kraken"]["symbol"],
            default_native_symbol=DEFAULT_MARKET_SELECTION["kraken"]["native_symbol"],
            supported_symbols=dict(KRAKEN_SYMBOLS),
            asset_classes=dict(KRAKEN_ASSET_CLASSES),
            live_intervals=list(kraken_client.LIVE_TICK_INTERVALS),
            default_interval=DEFAULT_MARKET_SELECTION["kraken"]["interval"],
        )

    def status_snapshot(self) -> dict[str, Any]:
        snapshot = kraken_client.status_snapshot()
        result = _status_base(self, snapshot["status"], snapshot["detail"])
        result.update(
            {
                "implemented": True,
                "last_success_at": snapshot["last_success_at"],
                "last_error": snapshot["last_error"],
                "last_error_at": snapshot.get("last_error_at"),
                "last_symbol": snapshot["last_symbol"],
                "last_candle_count": snapshot["last_candle_count"],
                "success_count": snapshot["success_count"],
                "data_freshness_seconds": _freshness_seconds(
                    snapshot["last_success_at"]
                ),
                "timeframes": list(snapshot["timeframes"]),
                "rate_limit_note": snapshot["rate_limit_note"],
                "streaming": kraken_client.describe_live_stream(),
            }
        )
        return result

    def test_connection(self) -> dict[str, Any]:
        kraken_client.probe_connection()
        return self.status_snapshot()

    def get_snapshot(
        self, symbol: str, interval: str, range_: str
    ) -> AdapterSnapshot:
        display = normalize_symbol(symbol)
        if display not in KRAKEN_SYMBOLS:
            raise MarketDataError(
                f"Kraken adapter supports only curated symbols: {', '.join(KRAKEN_SYMBOLS)}."
            )
        data = get_ohlcv(
            display,
            validate_interval(interval),
            validate_range(range_),
            allow_demo=False,
            provider="kraken",
        )
        if data.provider != KRAKEN_PROVIDER:
            raise MarketDataError(
                "Kraken data was unavailable; no different instrument was substituted."
            )
        validated_interval = validate_interval(interval)
        return AdapterSnapshot(
            symbol=data.symbol or display,
            interval=validated_interval,
            range=validate_range(range_),
            source=data.source,
            frame=data.frame,
            note=data.note,
            provider=data.provider,
            provider_status=data.provider_status,
            provider_error=data.provider_error,
            latest_candle_complete=(
                latest_candle_is_complete(data.frame, validated_interval)
                if data.completeness_known
                else None
            ),
            fetched_at=data.fetched_at,
            data_mode=data.data_mode,
            connection_type=data.connection_type,
        )


class _LocalTerminalProvider:
    """Shared registry behaviour for separate MT4/MT5 read-only adapters."""

    client: Any
    provider_id = ""
    provider_name = ""
    connection_type = ""
    documentation = ""
    cost = ""
    credentials = ""
    note = ""
    potential_markets = ["Forex", "Stocks", "Indices", "Commodities", "Crypto"]
    capabilities: dict[str, bool] = {
        "historical_candles": True,
        "live_ticks": False,
        "account_info": False,
        "demo_account_documented": True,
        "order_placement": False,
    }
    symbol_cache_seconds = 5.0

    def __init__(self) -> None:
        self._symbols: dict[str, str] = {}
        self._asset_classes: dict[str, str] = {}
        self._last_refresh = 0.0
        self.descriptor = self._build_descriptor()
        self.refresh(force=True)

    def _preferred_symbol(self) -> str | None:
        if not self._symbols:
            return None
        preferred = (
            "EURUSD",
            "GBPUSD",
            "USDJPY",
            "XAUUSD",
            "US500",
            "US30",
            "NAS100",
            "BTCUSD",
        )
        by_upper = {name.upper(): name for name in self._symbols}
        for candidate in preferred:
            if candidate in by_upper:
                return by_upper[candidate]
        return sorted(self._symbols, key=str.upper)[0]

    def _build_descriptor(self) -> ProviderDescriptor:
        default = self._preferred_symbol()
        classes = sorted(
            {
                value
                for value in self._asset_classes.values()
                if value and value != "Other"
            }
        )
        return ProviderDescriptor(
            id=self.provider_id,
            name=self.provider_name,
            readiness="supported",
            connection_type=self.connection_type,
            capabilities=dict(self.capabilities),
            credentials=self.credentials,
            cost=self.cost,
            documentation=self.documentation,
            note=self.note,
            markets=classes or list(self.potential_markets),
            timeframes=list(self.client.SUPPORTED_TIMEFRAMES),
            instruments=sorted(self._symbols, key=str.upper),
            role="local_terminal",
            visible=True,
            implemented=True,
            default_symbol=default,
            default_native_symbol=default,
            supported_symbols=dict(self._symbols),
            asset_classes=dict(self._asset_classes),
            live_intervals=[],
            default_interval="1m" if default else None,
        )

    def refresh(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_refresh < self.symbol_cache_seconds:
            return
        try:
            catalog = self.client.symbol_catalog(force=force)
        except Exception:  # noqa: BLE001 - discovery must stay honest
            catalog = {"symbols": {}, "asset_classes": {}}
        self._symbols = dict(catalog.get("symbols") or {})
        self._asset_classes = dict(catalog.get("asset_classes") or {})
        self._last_refresh = now
        self.descriptor = self._build_descriptor()

    def resolve_symbol(self, symbol: str) -> dict[str, str] | None:
        self.refresh()
        raw = str(symbol or "").strip()
        if not raw:
            return None
        if raw in self._symbols:
            return {"symbol": raw, "native_symbol": self._symbols[raw]}
        upper = raw.upper()
        for display, native in self._symbols.items():
            if display.upper() == upper or str(native).upper() == upper:
                return {"symbol": display, "native_symbol": native}
        return None

    def status_snapshot(self) -> dict[str, Any]:
        self.refresh()
        snapshot = self.client.status_snapshot()
        result = _status_base(self, snapshot["status"], snapshot["detail"])
        result.update(
            {
                "implemented": True,
                "last_success_at": snapshot.get("last_success_at"),
                "last_error": snapshot.get("last_error"),
                "last_symbol": snapshot.get("last_symbol"),
                "last_candle_count": snapshot.get("last_candle_count", 0),
                "success_count": snapshot.get("success_count", 0),
                "data_freshness_seconds": _freshness_seconds(
                    snapshot.get("last_success_at")
                ),
                "timeframes": list(snapshot.get("timeframes") or []),
                "rate_limit_note": snapshot.get("rate_limit_note", ""),
                "streaming": dict(snapshot.get("streaming") or {}),
                "supported_symbols": dict(self._symbols),
                "asset_classes": dict(self._asset_classes),
                "instruments": sorted(self._symbols, key=str.upper),
                "default_symbol": self.descriptor.default_symbol,
                "default_native_symbol": self.descriptor.default_native_symbol,
                "default_interval": self.descriptor.default_interval,
                "markets": list(self.descriptor.markets),
            }
        )
        return result

    def test_connection(self) -> dict[str, Any]:
        self.client.probe_connection()
        self.refresh(force=True)
        return self.status_snapshot()

    def get_snapshot(
        self, symbol: str, interval: str, range_: str
    ) -> AdapterSnapshot:
        resolved = self.resolve_symbol(symbol)
        if resolved is None:
            raise MarketDataError(
                f"{self.provider_name} does not expose symbol {symbol} in the "
                "local terminal. No different instrument was substituted."
            )
        validated_interval = validate_interval(interval)
        validated_range = validate_range(range_)
        data = get_ohlcv(
            resolved["symbol"],
            validated_interval,
            validated_range,
            allow_demo=False,
            provider=self.provider_id,
        )
        if data.provider != self.provider_name:
            raise MarketDataError(
                f"{self.provider_name} data was unavailable; no different "
                "instrument or provider was substituted."
            )
        return AdapterSnapshot(
            symbol=data.symbol or resolved["symbol"],
            interval=validated_interval,
            range=validated_range,
            source=data.source,
            frame=data.frame,
            note=data.note,
            provider=data.provider,
            provider_status=data.provider_status,
            provider_error=data.provider_error,
            latest_candle_complete=(
                latest_candle_is_complete(data.frame, validated_interval)
                if data.completeness_known
                else None
            ),
            fetched_at=data.fetched_at,
            data_mode=data.data_mode,
            connection_type=data.connection_type,
        )


class MetaTrader5Provider(_LocalTerminalProvider):
    """Native read-only MT5 adapter using the official terminal package."""

    capabilities: dict[str, bool] = {
        "historical_candles": True,
        "live_ticks": False,
        "account_info": True,
        "demo_account_documented": True,
        "order_placement": False,
    }
    client = mt5_client
    provider_id = MT5_PROVIDER_ID
    provider_name = MT5_PROVIDER
    connection_type = "local_terminal_api"
    documentation = "https://www.mql5.com/en/docs/python_metatrader5"
    credentials = (
        "No MT5 password is ever collected by Chattrader. A locally installed, "
        "running MetaTrader 5 terminal logged in to a broker account inside "
        "the terminal itself is recognized read-only (masked login only)."
    )
    cost = (
        "No Chattrader fee. MetaQuotes documents the Python integration without a "
        "separate API fee; the terminal, broker and market-data entitlements apply."
    )
    note = (
        "Read-only symbol discovery, current quote snapshots and historical OHLC "
        "from a local MetaTrader 5 terminal through the official MetaTrader5 Python "
        "package. No account, balance, order, deposit or withdrawal data is read. "
        "Snapshot-only: Chattrader does not open a persistent tick stream."
    )


class MetaTrader4Provider(_LocalTerminalProvider):
    """Read-only MT4 adapter using the bundled local MQL4 file bridge."""

    client = mt4_client
    provider_id = MT4_PROVIDER_ID
    provider_name = MT4_PROVIDER
    connection_type = "local_terminal_bridge"
    documentation = "https://docs.mql4.com/"
    credentials = (
        "No credentials are collected by Chattrader. A locally installed, running "
        "MetaTrader 4 terminal plus the bundled read-only bridge EA is required."
    )
    cost = (
        "No Chattrader fee. MetaTrader 4 and broker terms govern market-data "
        "availability; no paid API or subscription is used."
    )
    note = (
        "Read-only symbol discovery, current quote snapshots and historical OHLC "
        "through the bundled MQL4 file bridge on a local MetaTrader 4 terminal. "
        "The EA cannot trade and Chattrader never reads account, order, deposit or "
        "withdrawal data. Snapshot-only: no persistent tick stream is opened."
    )


class YahooFallbackProvider:
    """The existing public chart endpoint, now an explicit delayed read-only source."""

    def __init__(self) -> None:
        self.descriptor = ProviderDescriptor(
            id="yahoo-finance",
            name=YAHOO_PROVIDER,
            readiness="supported",
            connection_type="public_https",
            capabilities={
                "historical_candles": True,
                "live_ticks": False,
                "account_info": False,
                "demo_account_documented": False,
                "order_placement": False,
            },
            credentials="None. Public chart endpoint; no account or token is used.",
            cost=(
                "No paid plan is used, but this is an unofficial public endpoint. "
                "Availability and limits can change without notice."
            ),
            documentation="https://finance.yahoo.com/",
            note=(
                "Implemented read-only historical charts for curated stocks, forex, "
                "indices, commodities and crypto. Values may be delayed; there are no "
                "live ticks, no account, and no order placement. It remains a labelled "
                "fallback only for genuinely compatible Deriv symbols."
            ),
            markets=["Stocks", "Forex", "Indices", "Commodities", "Crypto"],
            timeframes=list(market_data.VALID_INTERVALS),
            instruments=sorted(PUBLIC_CHART_SYMBOLS),
            role="public_chart",
            visible=True,
            implemented=True,
            default_symbol=DEFAULT_MARKET_SELECTION["yahoo-finance"]["symbol"],
            default_native_symbol=DEFAULT_MARKET_SELECTION["yahoo-finance"][
                "native_symbol"
            ],
            supported_symbols={
                symbol: details["native_symbol"]
                for symbol, details in PUBLIC_CHART_SYMBOLS.items()
            },
            asset_classes=dict(PUBLIC_CHART_ASSET_CLASSES),
            default_interval=DEFAULT_MARKET_SELECTION["yahoo-finance"]["interval"],
        )
        self._last_success_at: str | None = None
        self._last_error: str | None = None

    def status_snapshot(self) -> dict[str, Any]:
        if self._last_error:
            status, detail = (
                "unavailable",
                f"Last verification failed: {self._last_error}.",
            )
        elif self._last_success_at:
            status, detail = (
                "connected",
                "Verified with a real public chart request. No account or token is used.",
            )
        else:
            status, detail = (
                "not_tested",
                "Public chart endpoint is implemented but has not been verified in this "
                "server process. No account or token is used.",
            )
        result = _status_base(self, status, detail)
        result.update(
            {
                "implemented": True,
                "last_success_at": self._last_success_at,
                "last_error": self._last_error,
                "data_freshness_seconds": _freshness_seconds(self._last_success_at),
                "rate_limit_note": (
                    "Yahoo's chart endpoint has no documented no-auth quota; "
                    "Chattrader caches for 10 seconds and uses request timeouts."
                ),
                "streaming": {
                    "supported": False,
                    "enabled": False,
                    "note": (
                        "No live tick stream is implemented. Historical snapshots may be "
                        "delayed and are never shown as live prices."
                    ),
                },
            }
        )
        return result

    def test_connection(self) -> dict[str, Any]:
        try:
            get_ohlcv("AAPL", "1d", "1d", allow_demo=False)
        except Exception as error:  # noqa: BLE001 - public status must be safe
            self._last_error = market_data.sanitize_provider_error(error)
        else:
            self._last_success_at = (
                datetime.now(timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )
            self._last_error = None
        return self.status_snapshot()

    def get_snapshot(
        self, symbol: str, interval: str, range_: str
    ) -> AdapterSnapshot:
        display = normalize_symbol(symbol)
        if display not in PUBLIC_CHART_SYMBOLS:
            raise MarketDataError(
                "Public chart data supports only curated symbols: "
                + ", ".join(PUBLIC_CHART_SYMBOLS)
                + "."
            )
        provider_symbol = market_data.resolve_provider_symbol(display)[1]
        result = market_data._load_yahoo_chain(
            display,
            provider_symbol,
            validate_interval(interval),
            validate_range(range_),
            allow_demo=False,
        )
        data = market_data._market_data_from_result(display, provider_symbol, result)
        return AdapterSnapshot(
            symbol=display,
            interval=validate_interval(interval),
            range=validate_range(range_),
            source=data.source,
            frame=data.frame,
            note=data.note,
            provider=data.provider,
            provider_status=data.provider_status,
            provider_error=data.provider_error,
            latest_candle_complete=(
                latest_candle_is_complete(data.frame, validate_interval(interval))
                if data.completeness_known
                else None
            ),
            fetched_at=data.fetched_at,
            data_mode=data.data_mode,
            connection_type=data.connection_type,
        )


class PlannedProvider:
    """Documented provider with no safe, credential-free Chattrader adapter yet."""

    def __init__(self, descriptor: ProviderDescriptor, status: str) -> None:
        self.descriptor = descriptor
        self._status = status

    def status_snapshot(self) -> dict[str, Any]:
        result = _status_base(
            self,
            self._status,
            f"NOT IMPLEMENTED. {self.descriptor.note}",
        )
        result["streaming"] = {
            "supported": self.descriptor.capabilities.get("live_ticks", False),
            "enabled": False,
            "note": (
                "Documented capability only. Chattrader has no verified connection "
                "and will not claim one without a successful provider request."
            ),
        }
        return result

    def test_connection(self) -> dict[str, Any]:
        # No external request is made. A credential-requiring provider cannot be
        # honestly tested by this build, and no secrets are requested or stored.
        return self.status_snapshot()

    def get_snapshot(
        self, symbol: str, interval: str, range_: str
    ) -> AdapterSnapshot:
        raise MarketDataError(
            f"{self.descriptor.name} is not implemented. {self.descriptor.note}"
        )


def _planned(
    *,
    id: str,
    name: str,
    connection_type: str,
    capabilities: dict[str, bool],
    credentials: str,
    cost: str,
    documentation: str,
    note: str,
    markets: list[str],
    timeframes: list[str],
    status: str = "requires_credentials",
) -> PlannedProvider:
    return PlannedProvider(
        ProviderDescriptor(
            id=id,
            name=name,
            readiness=(
                "unavailable" if status == "unavailable" else "planned"
            ),
            connection_type=connection_type,
            capabilities=capabilities,
            credentials=credentials,
            cost=cost,
            documentation=documentation,
            note=note,
            markets=markets,
            timeframes=timeframes,
            instruments=[],
            implemented=False,
        ),
        status,
    )


PROVIDERS: dict[str, MarketDataProvider] = {
    "deriv": DerivProvider(),
    "kraken": KrakenProvider(),
    "metatrader-5": MetaTrader5Provider(),
    "metatrader-4": MetaTrader4Provider(),
    "ctrader": _planned(
        id="ctrader",
        name="cTrader",
        connection_type="authenticated_websocket",
        capabilities={
            "historical_candles": True,
            "live_ticks": True,
            "account_info": True,
            "demo_account_documented": True,
            "order_placement": False,
        },
        credentials="Registered Open API app, broker-affiliated cTID/OAuth login and approval.",
        cost="Open API is documented as free; broker and market-data availability still apply.",
        documentation="https://help.ctrader.com/open-api/",
        note=(
            "Open API supports trendbars/ticks and spot subscriptions, but requires an "
            "app, broker affiliation and authenticated cTID/OAuth access."
        ),
        markets=["Forex", "Stocks", "Indices", "Commodities", "Crypto"],
        timeframes=["Provider/symbol dependent"],
    ),
    "oanda": _planned(
        id="oanda",
        name="OANDA",
        connection_type="authenticated_rest",
        capabilities={
            "historical_candles": True,
            "live_ticks": True,
            "account_info": True,
            "demo_account_documented": True,
            "order_placement": False,
        },
        credentials="OANDA v20 account and personal access token; practice environment is available.",
        cost="Practice account is documented as free; availability depends on entity/region.",
        documentation="https://developer.oanda.com/rest-live-v20/introduction/",
        note=(
            "v20 documents candles, account reads and authenticated streaming prices. "
            "Chattrader requests no token and has no account."
        ),
        markets=["Forex", "Indices", "Commodities", "Crypto"],
        timeframes=["Provider/symbol dependent"],
    ),
    "interactive-brokers": _planned(
        id="interactive-brokers",
        name="Interactive Brokers",
        connection_type="authenticated_gateway",
        capabilities={
            "historical_candles": True,
            "live_ticks": True,
            "account_info": True,
            "demo_account_documented": True,
            "order_placement": False,
        },
        credentials="Approved/funded IBKR account, TWS/Gateway or Web API session, and data entitlements.",
        cost="Market-data subscriptions may be required; paper account has documented limitations.",
        documentation="https://ibkrcampus.com/campus/ibkr-api-page/webapi-doc/",
        note=(
            "TWS/Web APIs document history and streaming market data, but require an "
            "authorised brokerage session and entitlement review."
        ),
        markets=["Stocks", "Forex", "Indices", "Commodities", "Crypto"],
        timeframes=["Provider/symbol dependent"],
    ),
    "tradingview": _planned(
        id="tradingview",
        name="TradingView",
        connection_type="no_public_data_api",
        capabilities={
            "historical_candles": False,
            "live_ticks": False,
            "account_info": False,
            "demo_account_documented": False,
            "order_placement": False,
        },
        credentials="No general public market-data API. Charting Library access is licensed.",
        cost="Charting products are separately licensed and supply no market data.",
        documentation="https://www.tradingview.com/charting-library-docs/latest/connecting_data",
        note=(
            "Official docs state the library does not provide any market data; Chattrader "
            "will not claim a TradingView data connection."
        ),
        markets=[],
        timeframes=[],
        status="unavailable",
    ),
    "yahoo-finance": YahooFallbackProvider(),
}


def get_provider(provider_id: str) -> MarketDataProvider:
    try:
        return PROVIDERS[provider_id]
    except KeyError as error:
        raise KeyError(f"Unknown provider: {provider_id}") from error


def market_default(provider_id: str) -> dict[str, str] | None:
    """Return the registered live market default, if this provider has one."""
    selection = DEFAULT_MARKET_SELECTION.get(provider_id)
    if not selection:
        return None
    return dict(selection)


def resolve_market_symbol(provider_id: str, symbol: str) -> dict[str, str] | None:
    """Resolve a display symbol or native provider code from the registry.

    Returns ``{"symbol": display, "native_symbol": provider_code}`` only when the
    caller selected an implemented provider and a curated/discovered symbol.
    Unknown symbols are never silently mapped to another instrument.
    """
    try:
        provider = get_provider(provider_id)
    except KeyError:
        return None
    dynamic_resolver = getattr(provider, "resolve_symbol", None)
    if callable(dynamic_resolver):
        return dynamic_resolver(symbol)
    descriptor = provider.descriptor
    if not descriptor.implemented or not descriptor.supported_symbols:
        return None
    raw = str(symbol or "").strip().upper()
    if not raw:
        return None
    supported = descriptor.supported_symbols
    if raw in supported:
        return {"symbol": raw, "native_symbol": supported[raw]}
    native_matches = [
        display for display, native in supported.items() if str(native).upper() == raw
    ]
    if len(native_matches) == 1:
        display = native_matches[0]
        return {"symbol": display, "native_symbol": supported[display]}
    return None


ASSET_CLASS_ORDER = (
    "Forex",
    "Synthetic indices",
    "Crypto",
    "Stocks",
    "Indices",
    "Commodities",
)


def list_market_catalog() -> list[dict[str, Any]]:
    """Return the unified, provider-owned market universe for the explorer.

    This is derived only from registered descriptors. It never invents an
    instrument, native code, capability, or asset class.
    """
    catalog: list[dict[str, Any]] = []
    for provider in PROVIDERS.values():
        refresh = getattr(provider, "refresh", None)
        if callable(refresh):
            refresh()
        descriptor = provider.descriptor
        if not descriptor.implemented or not descriptor.supported_symbols:
            continue
        for symbol, native_symbol in descriptor.supported_symbols.items():
            asset_class = descriptor.asset_classes.get(symbol, "Other")
            catalog.append(
                {
                    "provider_id": descriptor.id,
                    "provider": descriptor.name,
                    "symbol": symbol,
                    "native_symbol": native_symbol,
                    "asset_class": asset_class,
                    "role": descriptor.role,
                    "connection_type": descriptor.connection_type,
                    "historical_candles": bool(
                        descriptor.capabilities.get("historical_candles", False)
                    ),
                    "live_ticks": bool(descriptor.capabilities.get("live_ticks", False)),
                    "live_intervals": list(descriptor.live_intervals),
                    "timeframes": list(descriptor.timeframes),
                    "default_interval": descriptor.default_interval,
                    "is_default": symbol == descriptor.default_symbol,
                    "note": descriptor.note,
                }
            )
    order = {name: index for index, name in enumerate(ASSET_CLASS_ORDER)}
    return sorted(
        catalog,
        key=lambda item: (
            order.get(item["asset_class"], len(order)),
            item["provider_id"],
            item["symbol"],
        ),
    )


def list_descriptors() -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for provider in PROVIDERS.values():
        refresh = getattr(provider, "refresh", None)
        if callable(refresh):
            refresh()
        result.append(provider.descriptor.as_dict())
    return result


def get_status(provider_id: str) -> dict[str, Any]:
    return get_provider(provider_id).status_snapshot()


def list_statuses() -> list[dict[str, Any]]:
    return [provider.status_snapshot() for provider in PROVIDERS.values()]


def test_provider(provider_id: str) -> dict[str, Any]:
    return get_provider(provider_id).test_connection()


def get_directory() -> dict[str, Any]:
    return {"providers": list_descriptors(), "statuses": list_statuses()}


def get_snapshot(
    provider_id: str, symbol: str, interval: str, range_: str
) -> AdapterSnapshot:
    return get_provider(provider_id).get_snapshot(symbol, interval, range_)
