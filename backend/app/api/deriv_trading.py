"""Authenticated Deriv DEMO-only automated trading endpoints.

All writes are cookie-session authenticated and CSRF-protected by
``get_current_user``. Credentials are encrypted at rest on the server, never
returned to the browser, and only ever used against Deriv's current REST OTP
+ ``/trading/v1/options/ws/demo`` session flow.

Real-money execution has no route, no setting, and no feature flag. Demo
Simulation, Paper Trading and MT5 balances/ledgers are untouched.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException

from app.auth import AuthUser, get_current_user
from app.data import deriv_client
from app.data.deriv_client import DerivError
from app.services import deriv_trading
from app.services.deriv_trading import DerivTradingError, get_deriv_demo_service

router = APIRouter(tags=["deriv-trading"])

_CONNECT_FIELDS = frozenset({"api_token", "app_id", "account_id"})
_SETTINGS_FIELDS = frozenset(deriv_trading.DEFAULT_SETTINGS)
_POSITION_FIELDS = frozenset({"contract_id"})
_LIMIT_ORDER_FIELDS = frozenset({"contract_id", "stop_loss", "take_profit"})
_EMERGENCY_FIELDS = frozenset({"close_positions"})


def _error_response(error: BaseException) -> HTTPException:
    if isinstance(error, DerivTradingError):
        return HTTPException(
            status_code=error.status_code,
            detail={"code": error.state, "state": error.state, "message": error.message},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "trading_failed", "state": "trading_failed", "message": "Deriv demo request failed."},
    )


def _require_fields(payload: Any, allowed: frozenset[str]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=422,
            detail={"code": "validation_failed", "state": "validation_failed", "message": "Request body must be a JSON object."},
        )
    unknown = sorted(str(key) for key in payload if str(key) not in allowed)
    if unknown:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "validation_failed",
                "state": "validation_failed",
                "message": f"Unsupported field(s): {', '.join(unknown)}. Live/real trading is disabled.",
            },
        )
    return payload


@router.get("/api/deriv-trading/status")
def get_deriv_status(user: AuthUser = Depends(get_current_user)) -> dict[str, Any]:
    """Masked connection state, engine state, errors and emergency-stop flag."""
    return get_deriv_demo_service(user.id).status()


@router.get("/api/deriv-trading/instruments")
def get_deriv_instruments(
    limit: int = 100,
    user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Currently tradable Deriv instruments from the documented public WS."""
    try:
        instruments = get_deriv_demo_service(user.id).list_instruments(limit=limit)
    except DerivTradingError as error:
        raise _error_response(error) from error
    return {"source": "Deriv public active_symbols", "instruments": instruments}


@router.get("/api/deriv-trading/contracts")
def get_deriv_contracts(
    symbol: str = "R_50",
    user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Available contract types/durations for one symbol (read-only)."""
    try:
        contracts = deriv_client.contracts_for(symbol)
    except DerivError as error:
        raise _error_response(DerivTradingError(str(error), state="provider_error")) from error
    return {"symbol": symbol, "contracts": contracts}


@router.get("/api/deriv-trading/quote")
def get_deriv_quote(
    symbol: str = "R_50",
    user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """One fresh public spot quote; stale quotes are refused."""
    try:
        return get_deriv_demo_service(user.id).latest_quote(symbol)
    except DerivTradingError as error:
        raise _error_response(error) from error


@router.post("/api/deriv-trading/connect")
def post_deriv_connect(
    payload: dict[str, Any] = Body(...),
    user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Verify and store an encrypted Deriv DEMO trade-scoped credential."""
    body = _require_fields(payload, _CONNECT_FIELDS)
    try:
        return get_deriv_demo_service(user.id).connect(
            body.get("api_token") or "",
            app_id=body.get("app_id"),
            account_id=body.get("account_id"),
        )
    except DerivTradingError as error:
        raise _error_response(error) from error


@router.post("/api/deriv-trading/disconnect")
def post_deriv_disconnect(user: AuthUser = Depends(get_current_user)) -> dict[str, Any]:
    """Stop automation and delete the stored encrypted demo credential."""
    return get_deriv_demo_service(user.id).disconnect()


@router.put("/api/deriv-trading/settings")
def put_deriv_settings(
    payload: dict[str, Any] = Body(...),
    user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Update DEMO risk/settings; real/mode fields are explicitly rejected."""
    body = _require_fields(payload, _SETTINGS_FIELDS)
    try:
        return get_deriv_demo_service(user.id).update_settings(body)
    except DerivTradingError as error:
        raise _error_response(error) from error


@router.post("/api/deriv-trading/start")
def post_deriv_start(user: AuthUser = Depends(get_current_user)) -> dict[str, Any]:
    """Start the guarded DEMO automation loop for this user only."""
    try:
        return get_deriv_demo_service(user.id).start()
    except DerivTradingError as error:
        raise _error_response(error) from error


@router.post("/api/deriv-trading/stop")
def post_deriv_stop(user: AuthUser = Depends(get_current_user)) -> dict[str, Any]:
    """Pause the guarded DEMO automation loop without deleting data."""
    return get_deriv_demo_service(user.id).stop()


@router.post("/api/deriv-trading/emergency-stop")
def post_deriv_emergency_stop(
    payload: dict[str, Any] | None = Body(default=None),
    user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Halt all new orders immediately; optionally close open demo contracts."""
    body = _require_fields(payload or {}, _EMERGENCY_FIELDS)
    return get_deriv_demo_service(user.id).emergency_stop(
        close_positions=bool(body.get("close_positions"))
    )


@router.post("/api/deriv-trading/clear-emergency-stop")
def post_deriv_clear_emergency_stop(user: AuthUser = Depends(get_current_user)) -> dict[str, Any]:
    """Explicitly clear emergency stop; automation stays paused until started."""
    try:
        return get_deriv_demo_service(user.id).clear_emergency_stop()
    except DerivTradingError as error:
        raise _error_response(error) from error


@router.post("/api/deriv-trading/sync")
def post_deriv_sync(user: AuthUser = Depends(get_current_user)) -> dict[str, Any]:
    """Sync broker-confirmed DEMO balance, open positions and closed history."""
    try:
        return get_deriv_demo_service(user.id).sync()
    except DerivTradingError as error:
        raise _error_response(error) from error


@router.get("/api/deriv-trading/positions")
def get_deriv_positions(user: AuthUser = Depends(get_current_user)) -> dict[str, Any]:
    """Cached broker-confirmed open DEMO contracts."""
    return {"positions": get_deriv_demo_service(user.id).get_positions()}


@router.get("/api/deriv-trading/history")
def get_deriv_history(
    limit: int = 50,
    user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Broker-confirmed DEMO profit history plus local order audit trail."""
    return get_deriv_demo_service(user.id).get_history(limit=limit)


@router.get("/api/deriv-trading/orders")
def get_deriv_orders(
    limit: int = 50,
    user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Persisted DEMO order intents and deduplication keys."""
    return {"orders": get_deriv_demo_service(user.id).list_orders(limit=limit)}


@router.get("/api/deriv-trading/events")
def get_deriv_events(
    limit: int = 50,
    user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Recent Deriv DEMO connection, execution and safety events."""
    return {"events": get_deriv_demo_service(user.id).list_events(limit=limit)}


@router.post("/api/deriv-trading/close")
def post_deriv_close(
    payload: dict[str, Any] = Body(...),
    user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Sell or cancel one open DEMO contract (never blindly retried)."""
    body = _require_fields(payload, _POSITION_FIELDS)
    try:
        return get_deriv_demo_service(user.id).close_contract(body.get("contract_id"))
    except DerivTradingError as error:
        raise _error_response(error) from error


@router.post("/api/deriv-trading/limit-orders")
def post_deriv_limit_orders(
    payload: dict[str, Any] = Body(...),
    user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Update stop-loss/take-profit on a supported DEMO multiplier/accumulator."""
    body = _require_fields(payload, _LIMIT_ORDER_FIELDS)
    try:
        return get_deriv_demo_service(user.id).update_limit_orders(
            body.get("contract_id"),
            stop_loss=body.get("stop_loss"),
            take_profit=body.get("take_profit"),
        )
    except DerivTradingError as error:
        raise _error_response(error) from error


@router.post("/api/deriv-trading/cycle")
def post_deriv_cycle(user: AuthUser = Depends(get_current_user)) -> dict[str, Any]:
    """Run one guarded signal -> proposal -> DEMO buy cycle on demand."""
    return get_deriv_demo_service(user.id).run_cycle()
