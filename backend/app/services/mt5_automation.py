"""Cycle coordinator: verified signals -> risk gates -> broker-confirmed orders."""

from __future__ import annotations

import sqlite3
from typing import Any

from app.services import mt5_strategy, mt5_trading as trading
from app.services.mt5_trading import (
    DEMO_MODE,
    LIVE_MODE,
    MT5TradingError,
    TradingRuntime,
    TradingSettings,
    _import_mt5,
    _load_state,
    _timestamp,
    broker_deals,
    broker_positions,
    completed_candles,
    daily_realized_pnl,
    list_executions,
    list_signals,
    performance_stats,
    read_account,
    read_symbol,
    record_execution,
    record_signal,
    save_state,
    send_broker_order,
    verify_mode,
)

LIVE_CONFIRMATION_TEXT = "ENABLE LIVE TRADING"


def _execution_exists(
    user_id: int, signal_key: str, *, db_path: Any = None, postgres: bool | None = None
) -> bool:
    with trading.connect(db_path, postgres=postgres) as connection:
        row = connection.execute(
            "SELECT 1 FROM mt5_executions WHERE user_id = ? AND signal_key = ? LIMIT 1",
            (int(user_id), signal_key),
        ).fetchone()
    return row is not None


def get_status(
    user_id: int, *, mt5: Any = None, db_path: Any = None, postgres: bool | None = None
) -> dict[str, Any]:
    settings, runtime = _load_state(user_id, db_path=db_path, postgres=postgres)
    result: dict[str, Any] = {
        "settings": settings.to_dict(),
        "bridge": "MetaTrader5 official Python package (local terminal)",
        "account": None,
        "connection": "unavailable",
        "detail": "",
        "risk_gates": {
            "mode_verified": False,
            "account_identity_verified": False,
            "emergency_stop": settings.emergency_stop,
            "daily_loss_limit_percent": settings.max_daily_loss_percent,
            "max_open_positions": settings.max_open_positions,
            "max_drawdown_percent": settings.max_drawdown_percent,
        },
        "performance": None,
        "open_positions": [],
        "execution_count": len(list_executions(user_id, limit=200, db_path=db_path, postgres=postgres)),
    }
    try:
        module = mt5 if mt5 is not None else _import_mt5()
        account = read_account(module)
        verify_mode(account, settings)
        spec = read_symbol(module, settings.symbol) if settings.symbol else None
        result["connection"] = "connected"
        result["detail"] = "Verified against the locally running MetaTrader 5 terminal."
        result["account"] = account.public()
        result["symbol"] = spec.public() if spec else None
        result["risk_gates"]["mode_verified"] = True
        result["risk_gates"]["account_identity_verified"] = True
        result["open_positions"] = broker_positions(module, magic=settings.magic)
        result["performance"] = performance_stats(
            module, magic=settings.magic, account=account
        )
    except MT5TradingError as error:
        result["detail"] = error.message
        result["error_code"] = error.code
    except Exception:  # noqa: BLE001 - never expose terminal internals
        result["detail"] = "The local MetaTrader 5 terminal could not be verified."
        result["error_code"] = "terminal_unavailable"
    result["runtime"] = runtime.__dict__
    return result


def update_settings(
    user_id: int,
    payload: dict[str, Any],
    *,
    db_path: Any = None,
    postgres: bool | None = None,
) -> TradingSettings:
    settings, runtime = _load_state(user_id, db_path=db_path, postgres=postgres)
    if not isinstance(payload, dict):
        raise MT5TradingError("validation_failed", "Settings must be a JSON object.")
    current = settings.to_dict()
    for key in (
        "symbol", "timeframe", "risk_percent", "max_daily_loss_percent",
        "max_open_positions", "max_drawdown_percent", "min_rr",
        "sl_atr_multiplier", "tp_atr_multiplier", "max_lot", "magic",
        "expected_login", "expected_server", "emergency_stop", "auto_enabled",
    ):
        if key in payload:
            current[key] = payload[key]
    # Mode can only move to LIVE after explicit authorization for that account.
    if "mode" in payload:
        requested = str(payload["mode"]).strip().lower()
        if requested not in {DEMO_MODE, LIVE_MODE}:
            raise MT5TradingError("validation_failed", "Mode must be demo or live.")
        if requested == LIVE_MODE and not settings.live_authorized:
            raise MT5TradingError(
                "live_authorization_required",
                "Explicit live authorization is required before switching to LIVE mode.",
            )
        current["mode"] = requested
    if current["timeframe"] not in {"1m", "5m", "15m", "30m", "1h", "4h", "1d"}:
        raise MT5TradingError("validation_failed", "Unsupported timeframe.")
    symbol = str(current["symbol"] or "").strip()
    if symbol:
        if not trading._SYMBOL_PATTERN.fullmatch(symbol):
            raise MT5TradingError("validation_failed", "Invalid broker symbol.")
        current["symbol"] = symbol
    for key in (
        "risk_percent", "max_daily_loss_percent", "max_drawdown_percent", "min_rr",
        "sl_atr_multiplier", "tp_atr_multiplier", "max_lot",
    ):
        current[key] = float(current[key])
    for key in ("max_open_positions", "magic"):
        current[key] = int(current[key])
    if payload.get("expected_login") not in (None, ""):
        current["expected_login"] = int(payload["expected_login"])
    current["expected_server"] = str(current["expected_server"] or "").strip()
    current["emergency_stop"] = bool(current["emergency_stop"])
    current["auto_enabled"] = bool(current["auto_enabled"])
    if current["emergency_stop"]:
        current["auto_enabled"] = False
    updated = TradingSettings(**current)
    save_state(user_id, updated, runtime, db_path=db_path, postgres=postgres)
    return updated


def authorize_live_mode(
    user_id: int,
    *,
    login: int,
    server: str,
    confirmation_text: str,
    mt5: Any = None,
    db_path: Any = None,
    postgres: bool | None = None,
) -> dict[str, Any]:
    """Require explicit confirmation of the exact broker login and server."""
    if str(confirmation_text or "").strip() != LIVE_CONFIRMATION_TEXT:
        raise MT5TradingError(
            "confirmation_required",
            f"Type '{LIVE_CONFIRMATION_TEXT}' to authorize live execution.",
        )
    module = mt5 if mt5 is not None else _import_mt5()
    account = read_account(module)
    if account.is_demo:
        raise MT5TradingError(
            "live_requires_real_account",
            "The terminal is logged in to a DEMO account. Live authorization refused.",
        )
    if int(login) != account.login or str(server).strip().lower() != account.server.strip().lower():
        raise MT5TradingError(
            "account_mismatch",
            "The confirmed login/server do not match the connected real broker account.",
        )
    settings, runtime = _load_state(user_id, db_path=db_path, postgres=postgres)
    updated = TradingSettings(
        **{
            **settings.to_dict(),
            "mode": LIVE_MODE,
            "expected_login": account.login,
            "expected_server": account.server,
            "live_authorized": True,
            "live_authorized_at": _timestamp(),
            "auto_enabled": False,  # never auto-start; user must enable explicitly
        }
    )
    save_state(user_id, updated, runtime, db_path=db_path, postgres=postgres)
    return {
        "mode": LIVE_MODE,
        "live_authorized": True,
        "broker_login": account.login,
        "broker_server": account.server,
        "live_authorized_at": updated.live_authorized_at,
    }


def emergency_stop(
    user_id: int, *, db_path: Any = None, postgres: bool | None = None
) -> TradingSettings:
    settings, runtime = _load_state(user_id, db_path=db_path, postgres=postgres)
    updated = TradingSettings(
        **{**settings.to_dict(), "emergency_stop": True, "auto_enabled": False}
    )
    save_state(user_id, updated, runtime, db_path=db_path, postgres=postgres)
    return updated


def run_trading_cycle(
    user_id: int, *, mt5: Any = None, db_path: Any = None, postgres: bool | None = None
) -> dict[str, Any]:
    """Evaluate one completed candle and place at most one verified order."""
    settings, runtime = _load_state(user_id, db_path=db_path, postgres=postgres)
    if settings.emergency_stop:
        return {"status": "blocked", "reason": "emergency_stop", "detail": "Emergency stop is active."}
    if not settings.symbol:
        return {
            "status": "blocked",
            "reason": "symbol_not_configured",
            "detail": "Configure an exact broker symbol before running automated trading.",
        }
    module = mt5 if mt5 is not None else _import_mt5()
    account = read_account(module)
    verify_mode(account, settings)
    spec = read_symbol(module, settings.symbol)
    frame = completed_candles(module, settings.symbol, settings.timeframe)
    signal = mt5_strategy.generate_signal(
        frame, symbol=settings.symbol, timeframe=settings.timeframe,
        mode=settings.mode, settings=settings,
    )
    if signal is None:
        return {"status": "no_signal", "detail": "Completed candles did not meet entry conditions."}
    record_signal(
        user_id, signal_key=signal["signal_key"], symbol=signal["symbol"],
        timeframe=signal["timeframe"], direction=signal["direction"],
        candle_time=signal["candle_time"], reason=signal["reason"],
        indicators=signal["indicators"], mode=settings.mode,
        db_path=db_path, postgres=postgres,
    )
    if runtime.last_candle_key == signal["signal_key"] or _execution_exists(
        user_id, signal["signal_key"], db_path=db_path, postgres=postgres
    ):
        return {"status": "duplicate_signal", "signal_key": signal["signal_key"]}
    positions = broker_positions(module, magic=settings.magic)
    try:
        realized = daily_realized_pnl(module, magic=settings.magic, account=account)
        runtime.day_realized_loss = max(runtime.day_realized_loss, -realized)
        plan = trading.build_order_plan(
            direction=signal["direction"], spec=spec, account=account,
            settings=settings, reason=signal["reason"],
            signal_key=signal["signal_key"],
            atr=float(signal["indicators"]["atr"]),
            positions=positions, runtime=runtime,
        )
        confirmation = send_broker_order(
            module, plan=plan, account=account, settings=settings
        )
    except MT5TradingError as error:
        save_state(user_id, settings, runtime, db_path=db_path, postgres=postgres)
        return {"status": "blocked", "reason": error.code, "detail": error.message}
    record_execution(
        user_id, plan=plan, mode=settings.mode,
        broker_login=confirmation["broker_login"],
        broker_server=confirmation["broker_server"],
        order_ticket=confirmation["order_ticket"],
        deal_ticket=confirmation["deal_ticket"],
        position_ticket=confirmation["position_ticket"],
        db_path=db_path, postgres=postgres,
    )
    runtime.last_candle_key = signal["signal_key"]
    runtime.last_cycle_at = _timestamp()
    save_state(user_id, settings, runtime, db_path=db_path, postgres=postgres)
    return {
        "status": "executed",
        "mode": settings.mode,
        "symbol": plan.symbol,
        "side": plan.side,
        "volume": plan.volume,
        "entry_price": plan.entry_price,
        "stop_loss": plan.stop_loss,
        "take_profit": plan.take_profit,
        "order_ticket": confirmation["order_ticket"],
        "deal_ticket": confirmation["deal_ticket"],
        "position_ticket": confirmation["position_ticket"],
        "broker_confirmed": True,
        "signal_key": plan.signal_key,
        "client_order_id": plan.client_order_id,
    }


def get_history(
    user_id: int, *, limit: int = 50, db_path: Any = None, postgres: bool | None = None
) -> dict[str, Any]:
    return {
        "signals": list_signals(user_id, limit=limit, db_path=db_path, postgres=postgres),
        "executions": list_executions(user_id, limit=limit, db_path=db_path, postgres=postgres),
    }
