"""Authenticated MetaTrader 5 automated trading endpoints.

All writes are cookie-session authenticated and CSRF-protected by
``get_current_user``. Broker identity, prices, orders, positions and executed
deals are read from or confirmed by the locally running MetaTrader 5 terminal
through MetaQuotes' official Python package. The hosted Render backend does not
have a terminal, so it honestly reports ``unavailable`` rather than inventing
fills or profits.

These endpoints never read, write or fund a paper-trading balance.
"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException

from app.auth import AuthUser, get_current_user
from app.services import mt5_automation, mt5_trading as trading

router = APIRouter(tags=["mt5-trading"])

_ALLOWED_SETTINGS = {
    "mode", "symbol", "timeframe", "risk_percent", "max_daily_loss_percent",
    "max_open_positions", "max_drawdown_percent", "min_rr",
    "sl_atr_multiplier", "tp_atr_multiplier", "max_lot", "magic",
    "expected_login", "expected_server", "emergency_stop", "auto_enabled",
}
_ALLOWED_LIVE_AUTH = {"login", "server", "confirmation_text"}
_ALLOWED_PREVIEW = {"symbol", "timeframe", "expected_login", "expected_server", "magic"}
_ALLOWED_CONFIRM = {"intent_id", "confirmation_phrase", "preview_hash", "confirmation_token"}
_ALLOWED_RECONCILE = {"intent_id"}


def _raise_trading_error(error: trading.MT5TradingError) -> HTTPException:
    detail: dict = {"code": error.code, "message": error.message}
    if getattr(error, "details", None):
        detail["details"] = error.details
    return HTTPException(
        status_code=503 if error.code in {
            "package_missing", "terminal_unavailable", "not_logged_in",
            "agent_unavailable", "result_unavailable",
        } else 400,
        detail=detail,
    )


def _reject_unknown_fields(payload: object, allowed: set[str]) -> dict:
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=422,
            detail={"code": "validation_failed", "message": "Request body must be a JSON object."},
        )
    unknown = sorted(str(key) for key in payload if str(key) not in allowed)
    if unknown:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "validation_failed",
                "message": f"Unsupported field(s): {', '.join(unknown)}.",
            },
        )
    return payload


@router.get("/api/mt5-trading/status")
def get_mt5_status(user: AuthUser = Depends(get_current_user)) -> dict:
    """Verified broker account, mode, symbol quote, risk gates and performance."""
    return mt5_automation.get_status(user.id)


@router.get("/api/mt5-trading/history")
def get_mt5_history(
    limit: int = 50,
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Explained signals and broker-confirmed executions for this user only."""
    return mt5_automation.get_history(user.id, limit=limit)


@router.put("/api/mt5-trading/settings")
def put_mt5_settings(
    payload: dict = Body(...),
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Update risk, symbol, mode and emergency controls for this user."""
    body = _reject_unknown_fields(payload, _ALLOWED_SETTINGS)
    try:
        settings = mt5_automation.update_settings(user.id, body)
    except (trading.MT5TradingError, TypeError, ValueError) as error:
        code = error.code if isinstance(error, trading.MT5TradingError) else "validation_failed"
        raise _raise_trading_error(trading.MT5TradingError(code, str(error))) from error
    return {"settings": settings.to_dict()}


@router.post("/api/mt5-trading/cycle")
def run_mt5_cycle(user: AuthUser = Depends(get_current_user)) -> dict:
    """Analyze the market without placing orders; orders require preview confirmation."""
    try:
        return mt5_automation.run_trading_cycle(user.id)
    except trading.MT5TradingError as error:
        raise _raise_trading_error(error) from error


@router.post("/api/mt5-trading/preview")
def post_mt5_preview(
    payload: dict | None = Body(default=None),
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Prepare a read-only DEMO order preview with exact price, SL/TP and risk."""
    body = _reject_unknown_fields(payload or {}, _ALLOWED_PREVIEW)
    try:
        return mt5_automation.prepare_demo_order_preview(
            user.id,
            symbol=body.get("symbol"),
            timeframe=body.get("timeframe"),
            expected_login=body.get("expected_login"),
            expected_server=body.get("expected_server"),
            magic=body.get("magic"),
        )
    except (trading.MT5TradingError, TypeError, ValueError) as error:
        code = error.code if isinstance(error, trading.MT5TradingError) else "validation_failed"
        raise _raise_trading_error(trading.MT5TradingError(
            code, str(error),
            details=getattr(error, "details", None),
        )) from error


@router.post("/api/mt5-trading/confirm")
def post_mt5_confirm(
    payload: dict = Body(...),
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Confirm one prepared DEMO preview and require broker-confirmed execution."""
    body = _reject_unknown_fields(payload, _ALLOWED_CONFIRM)
    try:
        return mt5_automation.confirm_demo_order(
            user.id,
            intent_id=str(body.get("intent_id") or ""),
            confirmation_phrase=str(body.get("confirmation_phrase") or ""),
            preview_hash=body.get("preview_hash"),
            confirmation_token=body.get("confirmation_token"),
        )
    except (trading.MT5TradingError, TypeError, ValueError) as error:
        code = error.code if isinstance(error, trading.MT5TradingError) else "validation_failed"
        raise _raise_trading_error(trading.MT5TradingError(
            code, str(error),
            details=getattr(error, "details", None),
        )) from error


@router.post("/api/mt5-trading/reconcile")
def post_mt5_reconcile(
    payload: dict = Body(...),
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Read-only broker reconciliation for an uncertain or completed DEMO intent."""
    body = _reject_unknown_fields(payload, _ALLOWED_RECONCILE)
    try:
        return mt5_automation.reconcile_demo_order(
            user.id, intent_id=str(body.get("intent_id") or "")
        )
    except (trading.MT5TradingError, TypeError, ValueError) as error:
        code = error.code if isinstance(error, trading.MT5TradingError) else "validation_failed"
        raise _raise_trading_error(trading.MT5TradingError(
            code, str(error),
            details=getattr(error, "details", None),
        )) from error


@router.get("/api/mt5-trading/previews")
def get_mt5_previews(user: AuthUser = Depends(get_current_user)) -> dict:
    """Persisted DEMO previews and execution results (read-only, never dispatches jobs)."""
    intents = mt5_automation.list_order_intents(user.id, limit=20)
    active = next((item for item in intents if item.get("status") == "previewed"), None)
    return {"active_preview": active, "intents": intents}


@router.post("/api/mt5-trading/authorize-live")
def post_authorize_live(
    payload: dict = Body(...),
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Explicitly authorize live execution for the exact connected broker account."""
    body = _reject_unknown_fields(payload, _ALLOWED_LIVE_AUTH)
    try:
        return mt5_automation.authorize_live_mode(
            user.id,
            login=int(body.get("login") or 0),
            server=str(body.get("server") or ""),
            confirmation_text=str(body.get("confirmation_text") or ""),
        )
    except (trading.MT5TradingError, TypeError, ValueError) as error:
        code = error.code if isinstance(error, trading.MT5TradingError) else "validation_failed"
        raise _raise_trading_error(trading.MT5TradingError(code, str(error))) from error


@router.post("/api/mt5-trading/emergency-stop")
def post_emergency_stop(user: AuthUser = Depends(get_current_user)) -> dict:
    """Halt automated execution immediately without changing balances."""
    settings = mt5_automation.emergency_stop(user.id)
    return {"settings": settings.to_dict(), "status": "halted"}


@router.post("/api/mt5-trading/reconnect")
def post_reconnect(user: AuthUser = Depends(get_current_user)) -> dict:
    """Reset a lost terminal session once, then re-verify broker state."""
    try:
        return mt5_automation.reconnect(user.id)
    except trading.MT5TradingError as error:
        raise _raise_trading_error(error) from error
