"""Provider-independent, read-only market-data adapter registry.

This module is an additive architecture layer. It does not replace the existing
Deriv/Yahoo fetch chain; it describes providers, exposes honest connection state,
and gives the backend one common interface for future adapters. No provider in
this registry can place an order, read a real account, or accept credentials.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

from app.data import (
    DERIV_PROVIDER,
    DERIV_SYMBOLS,
    DEMO_PROVIDER,
    KRAKEN_PROVIDER,
    KRAKEN_SYMBOLS,
    YAHOO_PROVIDER,
    MarketDataError,
    get_ohlcv,
    latest_candle_is_complete,
    normalize_symbol,
    validate_interval,
    validate_range,
)
from app.data import deriv_client, kraken_client, market_data
from app.integrations.trading_app_adapter import AdapterSnapshot

PROVIDER_LOGOS = {
    "deriv": "./assets/platforms/deriv.ico",
    "kraken": "./assets/platforms/kraken.svg",
    "metatrader-5": "./assets/platforms/metatrader5.ico",
    "metatrader-4": "./assets/platforms/metatrader4.ico",
    "ctrader": "./assets/platforms/ctrader.ico",
    "oanda": "./assets/platforms/oanda.ico",
    "interactive-brokers": "./assets/platforms/interactive-brokers.ico",
    "tradingview": "./assets/platforms/tradingview.ico",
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

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "logo": PROVIDER_LOGOS.get(self.id, ""),
            "readiness": self.readiness,
            "role": self.role,
            "visible": self.visible,
            "connection_type": self.connection_type,
            "capabilities": dict(self.capabilities),
            "markets": list(self.markets),
            "timeframes": list(self.timeframes),
            "instruments": list(self.instruments),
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
        "implemented": False,
        "capabilities": dict(descriptor.capabilities),
        "last_success_at": None,
        "last_error": None,
        "data_freshness_seconds": None,
        "markets": list(descriptor.markets),
        "timeframes": list(descriptor.timeframes),
        "instruments": list(descriptor.instruments),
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
                "account_info": False,
                "demo_account_documented": True,
                "order_placement": False,
            },
            credentials="None. Public market data only; no token or account is used.",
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
        )

    def status_snapshot(self) -> dict[str, Any]:
        snapshot = deriv_client.status_snapshot()
        result = _status_base(self, snapshot["status"], snapshot["detail"])
        result.update(
            {
                "implemented": True,
                "last_success_at": snapshot["last_success_at"],
                "last_error": snapshot["last_error"],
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
                "account_info": False,
                "demo_account_documented": False,
                "order_placement": False,
            },
            credentials="None. Public market data only; no token or account is used.",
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
        )

    def status_snapshot(self) -> dict[str, Any]:
        snapshot = kraken_client.status_snapshot()
        result = _status_base(self, snapshot["status"], snapshot["detail"])
        result.update(
            {
                "implemented": True,
                "last_success_at": snapshot["last_success_at"],
                "last_error": snapshot["last_error"],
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


class YahooFallbackProvider:
    """The existing public chart fallback, kept behind the common interface."""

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
                "Existing stocks/forex keep this provider. It is also a labelled "
                "fallback only for genuinely compatible Deriv symbols."
            ),
            markets=["Stocks", "Forex", "Indices", "Commodities", "Crypto"],
            timeframes=list(market_data.VALID_INTERVALS),
            instruments=sorted(set(DERIV_SYMBOLS) | set(market_data.FOREX_SYMBOLS)),
            role="fallback",
            visible=False,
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
                "Fallback is implemented but has not been verified in this server process.",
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
                    "note": "No authenticated live stream is implemented for this fallback.",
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
            self.descriptor.note,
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
        ),
        status,
    )


PROVIDERS: dict[str, MarketDataProvider] = {
    "deriv": DerivProvider(),
    "kraken": KrakenProvider(),
    "metatrader-5": _planned(
        id="metatrader-5",
        name="MetaTrader 5",
        connection_type="local_terminal_bridge",
        capabilities={
            "historical_candles": True,
            "live_ticks": True,
            "account_info": True,
            "demo_account_documented": True,
            "order_placement": False,
        },
        credentials="Locally installed MT5 terminal and broker demo account if broker data is needed.",
        cost="No public API fee is documented; terminal and broker entitlements govern data.",
        documentation="https://www.mql5.com/en/docs/python_metatrader5",
        note=(
            "Official Python integration reads data directly from a local MetaTrader 5 "
            "terminal. No public no-auth server endpoint is documented."
        ),
        markets=["Forex", "Stocks", "Indices", "Commodities", "Crypto"],
        timeframes=["Terminal-provided"],
    ),
    "metatrader-4": _planned(
        id="metatrader-4",
        name="MetaTrader 4",
        connection_type="local_terminal_bridge",
        capabilities={
            "historical_candles": True,
            "live_ticks": False,
            "account_info": True,
            "demo_account_documented": True,
            "order_placement": False,
        },
        credentials="Local MT4 terminal plus broker/account login; no public Python API is documented.",
        cost="Terminal and broker terms govern data; no public API price is documented.",
        documentation="https://www.metatrader4.com/en/trading-platform/help/userguide/open_an_account",
        note=(
            "Demo accounts are documented, but no official public no-auth market-data "
            "API or Python adapter was verified."
        ),
        markets=["Forex", "Stocks", "Indices", "Commodities"],
        timeframes=["Terminal-provided"],
    ),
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


def list_descriptors() -> list[dict[str, Any]]:
    return [provider.descriptor.as_dict() for provider in PROVIDERS.values()]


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
