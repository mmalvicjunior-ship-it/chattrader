"""Read-only public live-tick relay for browser charts.

The browser never connects to a market-data provider directly. Each browser
socket owns at most one public tick subscription; all blocking network reads run
off the event loop. Provider selection is explicit, with Deriv remaining the
default so existing charts keep their Phase 4 behaviour. No authentication,
account access, deposit, withdrawal, or order endpoint is used.
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from app.data import (
    KRAKEN_PROVIDER,
    MarketDataError,
    deriv_client,
    kraken_client,
    market_data,
)

router = APIRouter(tags=["live"])

RECONNECT_DELAYS = (1.0, 2.0, 4.0, 8.0, 8.0)
CONNECT_TIMEOUT_SECONDS = 10.0
PROVIDER_NAME = "Deriv public market data"
PROVIDER_IDS = ("deriv", "kraken")
MAX_RELAY_TICK_KEYS = 2000


def tick_identity(tick: Any) -> tuple[Any, ...]:
    """Identify a relay tick by provider trade id when one is available."""
    trade_id = getattr(tick, "trade_id", None)
    if trade_id is not None:
        return ("trade", trade_id)
    return ("quote", tick.epoch, tick.quote)


def resolve_symbols(symbol: str) -> tuple[str, str] | None:
    """Map a Chattrader display symbol (or native code) to a curated Deriv pair."""
    native_codes = set(market_data.DERIV_SYMBOLS.values())
    raw = (symbol or "").strip().upper()
    try:
        display = market_data.normalize_symbol(raw)
    except MarketDataError:
        if raw in native_codes:
            return next(
                key for key, value in market_data.DERIV_SYMBOLS.items() if value == raw
            ), raw
        return None
    provider_symbol = market_data.DERIV_SYMBOLS.get(display)
    if not provider_symbol:
        # ``display`` may itself be a provider-native code (for example the
        # synthetic index code ``R_100`` behind the curated display symbol
        # ``R100``). Accept curated native codes without accepting strangers.
        if display in native_codes:
            display = next(
                key for key, value in market_data.DERIV_SYMBOLS.items() if value == display
            )
            provider_symbol = market_data.DERIV_SYMBOLS[display]
        else:
            return None
    return display, provider_symbol


def resolve_kraken_symbols(symbol: str) -> tuple[str, str] | None:
    """Map a Chattrader display symbol to a curated Kraken v2 pair."""
    raw = (symbol or "").strip().upper()
    try:
        display = market_data.normalize_symbol(raw)
    except MarketDataError:
        return None
    provider_symbol = market_data.KRAKEN_SYMBOLS.get(display)
    if not provider_symbol:
        return None
    return display, provider_symbol


def provider_config(provider: str | None) -> dict[str, Any]:
    """Return the read-only client and honest labels for one provider id."""
    value = (provider or "").strip().lower() or "deriv"
    if value == "deriv":
        return {
            "id": "deriv",
            "name": PROVIDER_NAME,
            "resolve": resolve_symbols,
            "intervals": deriv_client.LIVE_TICK_INTERVALS,
            "stream": deriv_client.DerivTickStream,
            "safe_error": deriv_client.safe_error,
            "record_open": deriv_client.record_live_open,
            "record_tick": deriv_client.record_live_tick,
            "record_error": deriv_client.record_live_error,
            "record_close": deriv_client.record_live_close,
            "unavailable": (
                "Live ticks are available only for curated Deriv symbols on native "
                "1m to 1d timeframes."
            ),
            "connecting": "Connecting to Deriv public ticks…",
            "reconnecting": "Reconnecting to Deriv public ticks (attempt {attempt})…",
            "live_message": "Validated public ticks are arriving.",
        }
    if value == "kraken":
        return {
            "id": "kraken",
            "name": KRAKEN_PROVIDER,
            "resolve": resolve_kraken_symbols,
            "intervals": kraken_client.LIVE_TICK_INTERVALS,
            "stream": kraken_client.KrakenTickStream,
            "safe_error": kraken_client.safe_error,
            "record_open": kraken_client.record_live_open,
            "record_tick": kraken_client.record_live_tick,
            "record_error": kraken_client.record_live_error,
            "record_close": kraken_client.record_live_close,
            "unavailable": (
                "Live ticks are available only for curated Kraken crypto symbols on "
                "native 1m to 1d timeframes."
            ),
            "connecting": "Connecting to Kraken public trades…",
            "reconnecting": "Reconnecting to Kraken public trades (attempt {attempt})…",
            "live_message": "Validated public trades are arriving.",
        }
    return {
        "id": value,
        "name": "Data unavailable",
        "resolve": lambda _symbol: None,
        "intervals": (),
        "stream": None,
        "safe_error": lambda error: "Provider request failed.",
        "record_open": lambda _symbol: None,
        "record_tick": lambda _tick: None,
        "record_error": lambda _error: None,
        "record_close": lambda: None,
        "unavailable": "Live ticks are available only for provider deriv or kraken.",
        "connecting": "Connecting…",
        "reconnecting": "Reconnecting (attempt {attempt})…",
        "live_message": "Validated public ticks are arriving.",
    }


async def send_frame(websocket: WebSocket, frame: dict[str, Any]) -> bool:
    """Send one frame; a failed send means the browser has gone away."""
    try:
        await websocket.send_json(frame)
    except (WebSocketDisconnect, RuntimeError, OSError):
        return False
    return True


def status_frame(
    status: str,
    *,
    symbol: str,
    provider_symbol: str,
    interval: str,
    message: str,
    provider_name: str = PROVIDER_NAME,
    attempt: int = 0,
    last_error: str | None = None,
) -> dict[str, Any]:
    return {
        "type": "status",
        "status": status,
        "provider": provider_name,
        "symbol": symbol,
        "provider_symbol": provider_symbol,
        "interval": interval,
        "data_mode": "live_tick",
        "message": message,
        "attempt": attempt,
        "last_error": last_error,
    }


def tick_frame(
    tick: Any,
    *,
    symbol: str,
    provider_symbol: str,
    interval: str,
    provider_name: str = PROVIDER_NAME,
) -> dict[str, Any]:
    frame = {
        "type": "tick",
        "provider": provider_name,
        "symbol": symbol,
        "provider_symbol": provider_symbol,
        "interval": interval,
        "epoch": tick.epoch,
        "quote": tick.quote,
        "bid": tick.bid,
        "ask": tick.ask,
        "received_at": tick.received_at,
        "data_mode": "live_tick",
    }
    trade_id = getattr(tick, "trade_id", None)
    if trade_id is not None:
        frame["trade_id"] = trade_id
    volume = getattr(tick, "volume", None)
    if volume is not None:
        frame["volume"] = volume
    return frame


async def wait_for_disconnect(websocket: WebSocket) -> bool:
    """Resolve only when the browser closes the socket; ignore client pings."""
    try:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                return True
    except (WebSocketDisconnect, RuntimeError, OSError):
        return True


async def close_stream(stream: Any | None) -> None:
    if stream is None:
        return
    try:
        await asyncio.wait_for(asyncio.to_thread(stream.close), timeout=2.0)
    except Exception:  # noqa: BLE001 - cleanup must never mask a connection result
        pass


@router.websocket("/api/live/ticks")
async def live_ticks(
    websocket: WebSocket,
    symbol: str = Query(default="R50", max_length=32),
    interval: str = Query(default="1m", max_length=10),
    provider: str = Query(default="deriv", max_length=32),
) -> None:
    """Relay one validated public tick subscription to one browser socket."""
    await websocket.accept()
    config = provider_config(provider)
    resolved = config["resolve"](symbol)
    normalized_interval = (interval or "").strip().lower()
    if resolved is None or normalized_interval not in config["intervals"]:
        reason = config["unavailable"]
        await send_frame(
            websocket,
            status_frame(
                "unavailable",
                symbol=symbol,
                provider_symbol="",
                interval=normalized_interval,
                message=reason,
                provider_name=config["name"],
                last_error=reason,
            ),
        )
        await websocket.close(code=1008)
        return

    display_symbol, provider_symbol = resolved
    provider_name = config["name"]
    stream: Any | None = None
    opened = False
    disconnect_task = asyncio.create_task(wait_for_disconnect(websocket))
    attempts = 0
    live_sent = False
    last_epoch: int | None = None
    last_quote: float | None = None
    seen_tick_keys: deque[tuple[Any, ...]] = deque()
    seen_tick_key_set: set[tuple[Any, ...]] = set()

    try:
        while not disconnect_task.done():
            if attempts == 0:
                connecting = config["connecting"]
            else:
                connecting = config["reconnecting"].format(attempt=attempts)
            if not await send_frame(
                websocket,
                status_frame(
                    "connecting" if attempts == 0 else "reconnecting",
                    symbol=display_symbol,
                    provider_symbol=provider_symbol,
                    interval=normalized_interval,
                    message=connecting,
                    provider_name=provider_name,
                    attempt=attempts,
                ),
            ):
                return

            try:
                await close_stream(stream)
                stale_after = (
                    deriv_client.LIVE_STALE_AFTER_SECONDS
                    if config["id"] == "deriv"
                    else kraken_client.LIVE_STALE_AFTER_SECONDS
                )
                timeout = max(
                    stale_after,
                    (
                        deriv_client._timeout()
                        if config["id"] == "deriv"
                        else kraken_client._timeout()
                    ),
                )
                stream = config["stream"](
                    provider_symbol, timeout=timeout, stale_after=stale_after
                )
                await asyncio.wait_for(
                    asyncio.to_thread(stream.open),
                    timeout=max(CONNECT_TIMEOUT_SECONDS, stale_after),
                )
                opened = True
                config["record_open"](provider_symbol)
                live_sent = False

                while not disconnect_task.done():
                    tick_task = asyncio.create_task(asyncio.to_thread(stream.read_tick))
                    done, _pending = await asyncio.wait(
                        {tick_task, disconnect_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if disconnect_task in done:
                        # Unblock a provider read before awaiting its cancellation;
                        # otherwise a blocking close can outlive the browser socket.
                        await close_stream(stream)
                        tick_task.cancel()
                        await asyncio.gather(tick_task, return_exceptions=True)
                        return
                    tick = await tick_task

                    identity = tick_identity(tick)
                    duplicate = identity in seen_tick_key_set
                    out_of_order = last_epoch is not None and tick.epoch < last_epoch
                    if duplicate or out_of_order:
                        continue
                    if len(seen_tick_keys) == MAX_RELAY_TICK_KEYS:
                        seen_tick_key_set.discard(seen_tick_keys.popleft())
                    seen_tick_keys.append(identity)
                    seen_tick_key_set.add(identity)
                    last_epoch, last_quote = tick.epoch, tick.quote
                    config["record_tick"](tick)

                    if not live_sent:
                        live_sent = await send_frame(
                            websocket,
                            status_frame(
                                "live",
                                symbol=display_symbol,
                                provider_symbol=provider_symbol,
                                interval=normalized_interval,
                                message=config["live_message"],
                                provider_name=provider_name,
                            ),
                        )
                        if not live_sent:
                            return
                    if not await send_frame(
                        websocket,
                        tick_frame(
                            tick,
                            symbol=display_symbol,
                            provider_symbol=provider_symbol,
                            interval=normalized_interval,
                            provider_name=provider_name,
                        ),
                    ):
                        return
                    attempts = 0
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - every provider failure is public
                safe_error = config["safe_error"](error)
                config["record_error"](error)
                attempts += 1
                if opened:
                    config["record_close"]()
                    opened = False
                await close_stream(stream)
                stream = None

                # Keep the browser subscription alive through provider outages.
                # A finite retry budget left charts permanently disconnected
                # until the user changed markets or reloaded the page.
                delay = RECONNECT_DELAYS[
                    min(attempts - 1, len(RECONNECT_DELAYS) - 1)
                ]
                if not await send_frame(
                    websocket,
                    status_frame(
                        "reconnecting",
                        symbol=display_symbol,
                        provider_symbol=provider_symbol,
                        interval=normalized_interval,
                        message=f"Live tick connection interrupted: {safe_error}",
                        provider_name=provider_name,
                        attempt=attempts,
                        last_error=safe_error,
                    ),
                ):
                    return
                finished, _pending = await asyncio.wait(
                    {disconnect_task}, timeout=delay
                )
                if disconnect_task in finished:
                    return
    finally:
        if opened:
            config["record_close"]()
        disconnect_task.cancel()
        await asyncio.gather(disconnect_task, return_exceptions=True)
        await close_stream(stream)
