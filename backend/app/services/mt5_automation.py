"""Cycle coordinator: verified signals -> risk gates -> broker-confirmed orders."""

from __future__ import annotations

import sqlite3
from typing import Any

from app.services import mt5_agent, mt5_strategy, mt5_trading as trading
from app.services.mt5_trading import (
    DEMO_MODE,
    LIVE_MODE,
    MT5TradingError,
    OrderPlan,
    TradingRuntime,
    TradingSettings,
    _import_mt5,
    _load_state,
    _timestamp,
    _utc_day,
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


def _deal_recorded(
    deal_ticket: int, *, db_path: Any = None, postgres: bool | None = None
) -> bool:
    with trading.connect(db_path, postgres=postgres) as connection:
        row = connection.execute(
            "SELECT 1 FROM mt5_executions WHERE deal_ticket = ? LIMIT 1",
            (int(deal_ticket),),
        ).fetchone()
    return row is not None


def _using_agent(mt5: Any) -> bool:
    return mt5 is None and mt5_agent.configured()


def _build_agent_status(
    user_id: int,
    settings: Any,
    runtime: Any,
    agent_result: dict[str, Any],
    *,
    db_path: Any = None,
    postgres: bool | None = None,
) -> dict[str, Any]:
    """Translate a broker observation from the local agent into API status."""
    result: dict[str, Any] = {
        "settings": settings.to_dict(),
        "bridge": "Local Windows MT5 execution agent (MetaTrader5 official package)",
        "agent": mt5_agent.agent_status(user_id),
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
        "runtime": runtime.__dict__,
    }
    if not isinstance(agent_result, dict):
        result["detail"] = "The local MT5 agent returned an invalid status."
        result["error_code"] = "agent_invalid_result"
        return result
    account = agent_result.get("account")
    if agent_result.get("connection") != "connected" or not isinstance(account, dict):
        result["detail"] = str(agent_result.get("detail") or "Local MT5 agent could not verify the terminal.")
        result["error_code"] = str(agent_result.get("error_code") or "terminal_unavailable")
        return result
    login = int(account.get("login") or 0)
    server = str(account.get("server") or "")
    trade_mode = str(account.get("trade_mode") or "")
    if settings.expected_login and login != int(settings.expected_login):
        result["detail"] = "The connected broker account differs from the authorized account. Trading is blocked."
        result["error_code"] = "account_mismatch"
        return result
    if settings.expected_server and server.strip().lower() != settings.expected_server.strip().lower():
        result["detail"] = "The connected broker server differs from the authorized server. Trading is blocked."
        result["error_code"] = "account_mismatch"
        return result
    if settings.mode == DEMO_MODE and trade_mode != "demo":
        result["detail"] = "DEMO mode refuses to place orders on a real-money broker account."
        result["error_code"] = "demo_mode_requires_demo_account"
        return result
    if settings.mode == LIVE_MODE and (trade_mode != "live" or not settings.live_authorized):
        result["detail"] = "Live execution requires a real broker account and explicit authorization."
        result["error_code"] = "live_authorization_required"
        return result
    result["connection"] = "connected"
    result["detail"] = str(agent_result.get("detail") or "Verified through the local Windows MT5 execution agent.")
    result["account"] = account
    result["symbol"] = agent_result.get("symbol")
    result["open_positions"] = list(agent_result.get("open_positions") or [])
    result["performance"] = agent_result.get("performance")
    result["risk_gates"]["mode_verified"] = True
    result["risk_gates"]["account_identity_verified"] = True
    return result


def _agent_job(
    user_id: int,
    kind: str,
    settings: Any,
    runtime: Any,
    *,
    timeout_seconds: float,
    last_candle_key: str = "",
) -> dict[str, Any]:
    payload = {
        "settings": settings.to_dict(),
        "runtime": runtime.__dict__,
        "last_candle_key": last_candle_key,
    }
    return mt5_agent.wait_for_job(user_id, kind, payload, timeout_seconds=timeout_seconds)


def _validate_agent_execution(
    result: dict[str, Any], settings: Any
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Require broker-confirmed, identity-matched fields before persisting anything."""
    signal = result.get("signal")
    plan = result.get("plan")
    confirmation = result.get("confirmation")
    account = result.get("account")
    if not all(isinstance(item, dict) for item in (signal, plan, confirmation, account)):
        raise MT5TradingError("agent_invalid_result", "The local agent returned incomplete execution data.")
    if str(result.get("mode")) != settings.mode:
        raise MT5TradingError("account_mismatch", "Execution mode differs from the authorized trading mode.")
    login = int(account.get("login") or 0)
    server = str(account.get("server") or "")
    if settings.expected_login and login != int(settings.expected_login):
        raise MT5TradingError("account_mismatch", "The executed order came from an unauthorized broker account.")
    if settings.expected_server and server.strip().lower() != settings.expected_server.strip().lower():
        raise MT5TradingError("account_mismatch", "The executed order came from an unauthorized broker server.")
    if settings.mode == DEMO_MODE and account.get("trade_mode") != "demo":
        raise MT5TradingError("demo_mode_requires_demo_account", "DEMO mode cannot authorize a real-money fill.")
    if settings.mode == LIVE_MODE and (account.get("trade_mode") != "live" or not settings.live_authorized):
        raise MT5TradingError("live_authorization_required", "Live execution was not explicitly authorized.")
    if confirmation.get("confirmed") is not True or int(confirmation.get("deal_ticket") or 0) <= 0:
        raise MT5TradingError("unconfirmed_order", "Broker did not confirm the executed deal.")
    if int(confirmation.get("order_ticket") or 0) <= 0:
        raise MT5TradingError("unconfirmed_order", "Broker did not return an order ticket.")
    if str(confirmation.get("broker_server") or "").strip().lower() != server.strip().lower():
        raise MT5TradingError("account_mismatch", "Broker confirmation server did not match the account.")
    if int(confirmation.get("broker_login") or login) != login:
        raise MT5TradingError("account_mismatch", "Broker confirmation login did not match the account.")
    if not str(signal.get("signal_key") or "") or not str(plan.get("client_order_id") or ""):
        raise MT5TradingError("agent_invalid_result", "Signal or client order identifier was missing.")
    if plan.get("symbol") != signal.get("symbol") or plan.get("side") not in {"buy", "sell"}:
        raise MT5TradingError("agent_invalid_result", "Order plan does not match the signal.")
    return signal, plan, confirmation, account


def get_status(
    user_id: int, *, mt5: Any = None, db_path: Any = None, postgres: bool | None = None
) -> dict[str, Any]:
    settings, runtime = _load_state(user_id, db_path=db_path, postgres=postgres)
    if _using_agent(mt5):
        try:
            agent_result = _agent_job(user_id, "inspect", settings, runtime, timeout_seconds=45.0)
        except MT5TradingError as error:
            status = _build_agent_status(
                user_id, settings, runtime,
                {"connection": "unavailable", "detail": error.message, "error_code": error.code},
                db_path=db_path, postgres=postgres,
            )
            status["agent"] = mt5_agent.agent_status(user_id)
            return status
        return _build_agent_status(user_id, settings, runtime, agent_result, db_path=db_path, postgres=postgres)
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
    settings, runtime = _load_state(user_id, db_path=db_path, postgres=postgres)
    if _using_agent(mt5):
        observed = _agent_job(user_id, "account", settings, runtime, timeout_seconds=45.0)
        account_login = int(observed.get("login") or 0)
        account_server = str(observed.get("server") or "")
        is_live = observed.get("trade_mode") == "live" and observed.get("is_demo") is False
    else:
        module = mt5 if mt5 is not None else _import_mt5()
        broker_account = read_account(module)
        account_login = broker_account.login
        account_server = broker_account.server
        is_live = not broker_account.is_demo
    if not is_live:
        raise MT5TradingError(
            "live_requires_real_account",
            "The terminal is logged in to a DEMO account. Live authorization refused.",
        )
    if int(login) != account_login or str(server).strip().lower() != account_server.strip().lower():
        raise MT5TradingError(
            "account_mismatch",
            "The confirmed login/server do not match the connected real broker account.",
        )
    updated = TradingSettings(
        **{
            **settings.to_dict(),
            "mode": LIVE_MODE,
            "expected_login": account_login,
            "expected_server": account_server,
            "live_authorized": True,
            "live_authorized_at": _timestamp(),
            "auto_enabled": False,  # never auto-start; user must enable explicitly
        }
    )
    save_state(user_id, updated, runtime, db_path=db_path, postgres=postgres)
    return {
        "mode": LIVE_MODE,
        "live_authorized": True,
        "broker_login": account_login,
        "broker_server": account_server,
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


def _run_agent_cycle(
    user_id: int,
    settings: Any,
    runtime: Any,
    *,
    db_path: Any = None,
    postgres: bool | None = None,
) -> dict[str, Any]:
    """Dispatch a cycle to the local agent and persist only broker-confirmed results."""
    result = _agent_job(
        user_id, "cycle", settings, runtime,
        timeout_seconds=90.0, last_candle_key=runtime.last_candle_key,
    )
    status = str(result.get("status") or "")
    if status in {"no_signal", "duplicate_signal", "blocked"}:
        return {
            key: value for key, value in result.items()
            if key in {"status", "reason", "detail", "signal_key", "signal"}
        } or {"status": "blocked", "reason": "agent_result_incomplete", "detail": "No usable agent result."}
    if status != "executed":
        raise MT5TradingError("agent_invalid_result", "The local agent returned an unknown cycle status.")
    signal, plan, confirmation, _account = _validate_agent_execution(result, settings)
    signal_key = str(signal["signal_key"])
    if runtime.last_candle_key == signal_key:
        return {"status": "duplicate_signal", "signal_key": signal_key}
    if _deal_recorded(int(confirmation["deal_ticket"]), db_path=db_path, postgres=postgres):
        return {"status": "duplicate_signal", "signal_key": signal_key}
    try:
        order_plan = OrderPlan(
            symbol=str(plan["symbol"]),
            side=str(plan["side"]),
            volume=float(plan["volume"]),
            entry_price=float(plan["price"]),
            stop_loss=float(plan["sl"]),
            take_profit=float(plan["tp"]),
            risk_amount=float(plan.get("risk_amount") or 0.0),
            reason=str(signal.get("reason") or ""),
            signal_key=signal_key,
            client_order_id=str(plan["client_order_id"]),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise MT5TradingError("agent_invalid_result", "The local agent returned an invalid order plan.") from error
    record_signal(
        user_id, signal_key=signal_key, symbol=signal["symbol"],
        timeframe=str(signal.get("timeframe") or settings.timeframe),
        direction=str(signal.get("direction") or plan["side"]),
        candle_time=str(signal.get("candle_time") or ""),
        reason=str(signal.get("reason") or ""),
        indicators=dict(signal.get("indicators") or {}),
        mode=settings.mode, db_path=db_path, postgres=postgres,
    )
    if _execution_exists(user_id, signal_key, db_path=db_path, postgres=postgres) or _deal_recorded(
        int(confirmation["deal_ticket"]), db_path=db_path, postgres=postgres
    ):
        return {"status": "duplicate_signal", "signal_key": signal_key}
    record_execution(
        user_id, plan=order_plan, mode=settings.mode,
        broker_login=int(confirmation.get("broker_login") or _account["login"]),
        broker_server=str(confirmation.get("broker_server") or _account["server"]),
        order_ticket=int(confirmation["order_ticket"]),
        deal_ticket=int(confirmation["deal_ticket"]),
        position_ticket=confirmation.get("position_ticket"),
        db_path=db_path, postgres=postgres,
    )
    realized = trading._safe_float(result.get("realized"))
    if realized is not None:
        day = _utc_day()
        if runtime.day_key != day or runtime.day_start_equity is None:
            runtime.day_key = day
            runtime.day_start_equity = trading._safe_float(_account.get("equity"))
            runtime.day_realized_loss = 0.0
        runtime.day_realized_loss = max(runtime.day_realized_loss, -realized)
    runtime.last_candle_key = signal_key
    runtime.last_cycle_at = _timestamp()
    save_state(user_id, settings, runtime, db_path=db_path, postgres=postgres)
    return {
        "status": "executed",
        "mode": settings.mode,
        "symbol": order_plan.symbol,
        "side": order_plan.side,
        "volume": order_plan.volume,
        "entry_price": order_plan.entry_price,
        "stop_loss": order_plan.stop_loss,
        "take_profit": order_plan.take_profit,
        "order_ticket": int(confirmation["order_ticket"]),
        "deal_ticket": int(confirmation["deal_ticket"]),
        "position_ticket": confirmation.get("position_ticket"),
        "broker_confirmed": True,
        "signal_key": signal_key,
        "client_order_id": order_plan.client_order_id,
    }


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
    if _using_agent(mt5):
        return _run_agent_cycle(user_id, settings, runtime, db_path=db_path, postgres=postgres)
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


def reconnect(
    user_id: int, *, mt5: Any = None, db_path: Any = None, postgres: bool | None = None
) -> dict[str, Any]:
    """Reset a lost terminal session through the local agent when configured."""
    settings, runtime = _load_state(user_id, db_path=db_path, postgres=postgres)
    if _using_agent(mt5):
        try:
            agent_result = _agent_job(user_id, "reconnect", settings, runtime, timeout_seconds=45.0)
        except MT5TradingError as error:
            status = _build_agent_status(
                user_id, settings, runtime,
                {"connection": "unavailable", "detail": error.message, "error_code": error.code},
                db_path=db_path, postgres=postgres,
            )
            status["agent"] = mt5_agent.agent_status(user_id)
            return status
        return _build_agent_status(user_id, settings, runtime, agent_result, db_path=db_path, postgres=postgres)
    if mt5 is None:
        mt5 = _import_mt5()
    trading.reset_connection(mt5)
    return get_status(user_id, mt5=mt5, db_path=db_path, postgres=postgres)


def get_history(
    user_id: int, *, limit: int = 50, db_path: Any = None, postgres: bool | None = None
) -> dict[str, Any]:
    return {
        "signals": list_signals(user_id, limit=limit, db_path=db_path, postgres=postgres),
        "executions": list_executions(user_id, limit=limit, db_path=db_path, postgres=postgres),
    }
