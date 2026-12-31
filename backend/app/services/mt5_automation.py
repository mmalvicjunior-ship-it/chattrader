"""Cycle coordinator: verified signals -> risk gates -> broker-confirmed orders."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from app.services import mt5_agent, mt5_strategy, mt5_trading as trading
from app.services.paper_storage import utc_now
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

ORDER_CONFIRMATION_PHRASE = "CONFIRM DEMO ORDER"
PREVIEW_TTL_SECONDS = 600.0
DEFAULT_DEMO_SERVER = "MetaQuotes-Demo"
DEFAULT_DEMO_LOGIN = 5060880221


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
        "algo_trading_enabled": agent_result.get("algo_trading_enabled") if isinstance(agent_result, dict) else None,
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
            "demo_max_risk_usd": trading.DEMO_MAX_RISK_USD,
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
    result["algo_trading_enabled"] = agent_result.get("algo_trading_enabled")
    if result["algo_trading_enabled"] is False:
        result["algo_trading_warning"] = (
            "Algo Trading (AutoTrading) is disabled in the MT5 terminal toolbar. "
            "Orders will be rejected unless the operator enables Algo Trading."
        )
    return result


def _agent_job(
    user_id: int,
    kind: str,
    settings: Any,
    runtime: Any,
    *,
    timeout_seconds: float,
    last_candle_key: str = "",
    db_path: Any = None,
    postgres: bool | None = None,
    extra_payload: dict[str, Any] | None = None,
    expire_on_timeout: bool | None = None,
) -> dict[str, Any]:
    payload = {
        "settings": settings.to_dict(),
        "runtime": runtime.__dict__,
        "last_candle_key": last_candle_key,
    }
    if extra_payload:
        payload.update(extra_payload)
    kwargs: dict[str, Any] = {"timeout_seconds": timeout_seconds}
    if db_path is not None:
        kwargs["db_path"] = db_path
    if postgres is not None:
        kwargs["postgres"] = postgres
    if expire_on_timeout is not None:
        kwargs["expire_on_timeout"] = expire_on_timeout
    return mt5_agent.wait_for_job(user_id, kind, payload, **kwargs)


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
    status = _get_status_impl(user_id, mt5=mt5, db_path=db_path, postgres=postgres)
    status["active_preview"] = _active_preview(user_id, db_path=db_path, postgres=postgres)
    status["order_intents"] = list_order_intents(user_id, limit=20, db_path=db_path, postgres=postgres)
    return status


def _get_status_impl(
    user_id: int, *, mt5: Any = None, db_path: Any = None, postgres: bool | None = None
) -> dict[str, Any]:
    settings, runtime = _load_state(user_id, db_path=db_path, postgres=postgres)
    if _using_agent(mt5):
        try:
            agent_result = _agent_job(user_id, "inspect", settings, runtime,
                                      timeout_seconds=45.0,
                                      db_path=db_path,
                                      postgres=postgres,
                                      extra_payload=None,
                                      expire_on_timeout=None)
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
            "demo_max_risk_usd": trading.DEMO_MAX_RISK_USD,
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
    """Automated cycles never place orders without explicit dashboard confirmation."""
    raise MT5TradingError(
        "confirmation_required",
        "Orders require a prepared DEMO preview and explicit dashboard confirmation.",
    )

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
        result = _build_agent_status(user_id, settings, runtime, agent_result, db_path=db_path, postgres=postgres)
    else:
        if mt5 is None:
            mt5 = _import_mt5()
        trading.reset_connection(mt5)
        result = _get_status_impl(user_id, mt5=mt5, db_path=db_path, postgres=postgres)
    result["active_preview"] = _active_preview(user_id, db_path=db_path, postgres=postgres)
    result["order_intents"] = list_order_intents(user_id, limit=20, db_path=db_path, postgres=postgres)
    return result


def get_history(
    user_id: int, *, limit: int = 50, db_path: Any = None, postgres: bool | None = None
) -> dict[str, Any]:
    return {
        "signals": list_signals(user_id, limit=limit, db_path=db_path, postgres=postgres),
        "executions": list_executions(user_id, limit=limit, db_path=db_path, postgres=postgres),
        "order_intents": list_order_intents(user_id, limit=limit, db_path=db_path, postgres=postgres),
    }

def _demo_settings(data: Any = None) -> TradingSettings:
    base = TradingSettings().to_dict()
    if isinstance(data, TradingSettings):
        base.update(data.to_dict())
    elif isinstance(data, dict):
        base.update(data)
    return TradingSettings(**{
        **base,
        "mode": DEMO_MODE,
        "live_authorized": False,
        "auto_enabled": False,
    })


def _preview_hash(preview: dict[str, Any]) -> str:
    fields = (
        "mode", "symbol", "side", "timeframe", "entry_type", "entry_price",
        "bid", "ask", "volume", "stop_loss", "take_profit", "risk_amount",
        "target_risk_budget", "risk_cap_usd", "risk_cap_applied", "risk_currency",
        "signal_key", "candle_time",
        "client_order_id", "broker_login", "broker_server",
        "account_trade_mode_code", "magic",
    )
    canonical = json.dumps(
        {key: trading._json_safe(preview.get(key)) for key in fields},
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _confirmation_token_hash(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def _intent_insert_sql() -> str:
    columns = (
        "intent_id", "user_id", "client_order_id", "preview_hash",
        "confirmation_token_hash", "mode", "symbol", "side", "timeframe",
        "volume", "entry_type", "entry_price", "bid", "ask", "stop_loss",
        "take_profit", "risk_amount", "target_risk_budget", "risk_currency",
        "magic", "atr", "margin_estimate", "reason", "signal_key",
        "candle_time", "indicators_json", "broker_login", "broker_server",
        "account_trade_mode", "account_trade_mode_code", "algo_trading_enabled",
        "preview_json", "status", "preview_job_id", "execution_job_id",
        "order_ticket", "deal_ticket", "position_ticket", "filled_volume",
        "actual_price", "sl_tp_verified", "position_snapshot_json",
        "result_json", "error_code", "error_message", "created_at",
        "expires_at", "confirmed_at", "updated_at", "completed_at",
    )
    return (
        "INSERT INTO mt5_order_intents (" + ", ".join(columns) + ") VALUES ("
        + ", ".join("?" for _ in columns) + ")"
    )


def _intent_values(
    user_id: int,
    preview: dict[str, Any],
    *,
    intent_id: str,
    preview_hash: str,
    token_hash: str,
    created_at: str,
    expires_at: str,
    preview_job_id: str | None = None,
) -> tuple[Any, ...]:
    account = dict(preview.get("account") or {})
    return (
        intent_id, int(user_id), str(preview.get("client_order_id") or ""),
        preview_hash, token_hash, DEMO_MODE,
        str(preview.get("symbol") or ""), str(preview.get("side") or ""),
        str(preview.get("timeframe") or ""), float(preview.get("volume") or 0.0),
        str(preview.get("entry_type") or "market"),
        float(preview.get("entry_price") or 0.0),
        float(preview.get("bid") or 0.0), float(preview.get("ask") or 0.0),
        float(preview.get("stop_loss") or 0.0),
        float(preview.get("take_profit") or 0.0),
        float(preview.get("risk_amount") or 0.0),
        float(preview.get("target_risk_budget") or 0.0),
        str(preview.get("risk_currency") or account.get("currency") or ""),
        int(preview.get("magic") or 0),
        trading._safe_float(preview.get("atr")),
        trading._safe_float(preview.get("margin_estimate")),
        str(preview.get("reason") or ""),
        str(preview.get("signal_key") or ""),
        str(preview.get("candle_time") or ""),
        json.dumps(trading._json_safe(preview.get("indicators") or {}), sort_keys=True),
        int(preview.get("broker_login") or account.get("login") or 0),
        str(preview.get("broker_server") or account.get("server") or ""),
        str(account.get("trade_mode") or "demo"),
        int(preview.get("account_trade_mode_code") or 0),
        (1 if preview.get("algo_trading_enabled") is True else
         0 if preview.get("algo_trading_enabled") is False else None),
        json.dumps(trading._json_safe(preview), sort_keys=True),
        "previewed", preview_job_id, None,
        None, None, None, None, None, None, None, None,
        None, None, created_at, expires_at, None, created_at, None,
    )


def _row_to_preview_public(row: Any, *, include_token: str | None = None) -> dict[str, Any]:
    data = dict(row)
    try:
        stored = json.loads(data.get("preview_json") or "{}")
    except (TypeError, ValueError):
        stored = {}
    if not isinstance(stored, dict):
        stored = {}
    allowed = (
        "mode", "symbol", "side", "direction", "timeframe", "entry_type",
        "entry_price", "bid", "ask", "volume", "stop_loss", "take_profit",
        "risk_amount", "estimated_risk", "target_risk_budget",
        "risk_cap_usd", "risk_cap_applied", "risk_currency",
        "atr", "margin_estimate", "margin_estimate_source", "min_rr",
        "reason", "signal", "indicators", "signal_key", "candle_time",
        "candle_close_time_utc", "broker_time_offset_seconds", "magic",
        "account", "symbol_spec", "open_positions", "positions_count",
        "algo_trading_enabled", "algo_trading_warning", "order_check",
        "broker_login", "broker_server", "account_trade_mode_code",
        "mode_label", "client_order_id",
    )
    public = {key: trading._json_safe(stored[key]) for key in allowed if key in stored}
    public.update({
        "intent_id": data.get("intent_id"),
        "preview_hash": data.get("preview_hash"),
        "status": data.get("status"),
        "preview_job_id": data.get("preview_job_id"),
        "execution_job_id": data.get("execution_job_id"),
        "order_ticket": data.get("order_ticket"),
        "deal_ticket": data.get("deal_ticket"),
        "position_ticket": data.get("position_ticket"),
        "filled_volume": data.get("filled_volume"),
        "actual_price": data.get("actual_price"),
        "sl_tp_verified": (
            None if data.get("sl_tp_verified") is None else bool(data["sl_tp_verified"])
        ),
        "position": None,
        "broker_confirmed": data.get("status") in {"executed", "partial"},
        "error_code": data.get("error_code"),
        "error_message": data.get("error_message"),
        "created_at": data.get("created_at"),
        "expires_at": data.get("expires_at"),
        "confirmed_at": data.get("confirmed_at"),
        "completed_at": data.get("completed_at"),
        "updated_at": data.get("updated_at"),
        "confirmation_phrase": ORDER_CONFIRMATION_PHRASE,
    })
    try:
        result = json.loads(data.get("result_json") or "{}")
        if isinstance(result, dict) and result.get("position") is not None:
            public["position"] = trading._json_safe(result.get("position"))
    except (TypeError, ValueError):
        pass
    if data.get("status") in {"executed", "partial"}:
        if data.get("filled_volume"):
            public["volume"] = data["filled_volume"]
        if data.get("actual_price"):
            public["entry_price"] = data["actual_price"]
            public["actual_price"] = data["actual_price"]
    if include_token is not None:
        public["confirmation_token"] = include_token
    return trading._json_safe(public)


def list_order_intents(
    user_id: int, *, limit: int = 20, db_path: Any = None, postgres: bool | None = None
) -> list[dict[str, Any]]:
    with trading.connect(db_path, postgres=postgres) as connection:
        rows = connection.execute(
            "SELECT * FROM mt5_order_intents WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (int(user_id), max(1, min(100, int(limit)))),
        ).fetchall()
    return [_row_to_preview_public(row) for row in rows]


def _load_intent(
    user_id: int, intent_id: str, *, db_path: Any = None, postgres: bool | None = None
) -> dict[str, Any] | None:
    with trading.connect(db_path, postgres=postgres) as connection:
        row = connection.execute(
            "SELECT * FROM mt5_order_intents WHERE intent_id = ? AND user_id = ?",
            (str(intent_id), int(user_id)),
        ).fetchone()
    return dict(row) if row is not None else None


def _update_intent(
    user_id: int,
    intent_id: str,
    fields: dict[str, Any],
    *,
    db_path: Any = None,
    postgres: bool | None = None,
) -> None:
    if not fields:
        return
    fields = {**fields, "updated_at": utc_now()}
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with trading.connect(db_path, postgres=postgres) as connection:
        with connection:
            connection.execute(
                f"UPDATE mt5_order_intents SET {assignments} WHERE intent_id = ? AND user_id = ?",
                (*fields.values(), str(intent_id), int(user_id)),
            )


def _prepare_payload(
    row: dict[str, Any], settings: TradingSettings, runtime: Any
) -> dict[str, Any]:
    stored = json.loads(row.get("preview_json") or "{}")
    signal = dict(stored.get("signal") or {})
    signal.setdefault("symbol", row.get("symbol"))
    signal.setdefault("signal_key", row.get("signal_key"))
    signal.setdefault("direction", row.get("side"))
    signal.setdefault("timeframe", row.get("timeframe"))
    signal.setdefault("candle_time", row.get("candle_time"))
    signal.setdefault("reason", row.get("reason"))
    signal.setdefault("indicators", json.loads(row.get("indicators_json") or "{}"))
    return {
        "intent_id": row.get("intent_id"),
        "client_order_id": row.get("client_order_id"),
        "mode": DEMO_MODE,
        "live_authorized": False,
        "auto_enabled": False,
        "expires_at": row.get("expires_at"),
        "confirmed": True,
        "confirmation_phrase_verified": True,
        "settings": settings.to_dict(),
        "runtime": runtime.__dict__ if hasattr(runtime, "__dict__") else dict(runtime),
        "signal": signal,
        "plan": {
            "symbol": row.get("symbol"),
            "side": row.get("side"),
            "volume": float(row.get("volume") or 0.0),
            "price": float(row.get("entry_price") or 0.0),
            "entry_price": float(row.get("entry_price") or 0.0),
            "sl": float(row.get("stop_loss") or 0.0),
            "stop_loss": float(row.get("stop_loss") or 0.0),
            "tp": float(row.get("take_profit") or 0.0),
            "take_profit": float(row.get("take_profit") or 0.0),
            "risk_amount": float(row.get("risk_amount") or 0.0),
            "reason": row.get("reason"),
            "signal_key": row.get("signal_key"),
            "client_order_id": row.get("client_order_id"),
        },
        "order_ticket": row.get("order_ticket"),
        "deal_ticket": row.get("deal_ticket"),
        "position_ticket": row.get("position_ticket"),
    }


def prepare_demo_order_preview(
    user_id: int,
    *,
    mt5: Any = None,
    db_path: Any = None,
    postgres: bool | None = None,
    symbol: str | None = None,
    timeframe: str | None = None,
    expected_login: int | None = None,
    expected_server: str | None = None,
    magic: int | None = None,
) -> dict[str, Any]:
    """Prepare a confirmed-order DEMO preview; never calls order_send."""
    current_settings, runtime = _load_state(user_id, db_path=db_path, postgres=postgres)
    overrides: dict[str, Any] = {}
    if expected_login not in (None, ""):
        overrides["expected_login"] = int(expected_login)
    elif not current_settings.expected_login:
        overrides["expected_login"] = DEFAULT_DEMO_LOGIN
    if expected_server not in (None, ""):
        overrides["expected_server"] = str(expected_server).strip()
    elif not current_settings.expected_server:
        overrides["expected_server"] = DEFAULT_DEMO_SERVER
    if magic not in (None, ""):
        overrides["magic"] = int(magic)
    settings = _demo_settings({**current_settings.to_dict(), **overrides})
    if symbol not in (None, ""):
        clean_symbol = str(symbol).strip()
        if not trading._SYMBOL_PATTERN.fullmatch(clean_symbol):
            raise MT5TradingError("validation_failed", "Invalid broker symbol.")
        symbol = clean_symbol
    else:
        symbol = None
    if timeframe not in (None, ""):
        timeframe = str(timeframe).strip()
        if timeframe not in {"1m", "5m", "15m", "30m", "1h", "4h", "1d"}:
            raise MT5TradingError("validation_failed", "Unsupported timeframe.")
    else:
        timeframe = None

    intent_id = "MT5P-" + uuid.uuid4().hex[:24]
    client_order_id = "CT-" + hashlib.sha256(intent_id.encode("utf-8")).hexdigest()[:24]
    confirmation_token = secrets.token_urlsafe(32)
    token_hash = _confirmation_token_hash(confirmation_token)
    extra = {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "timeframe": timeframe,
        "existing_signal_keys": [],
    }
    with trading.connect(db_path, postgres=postgres) as connection:
        rows = connection.execute(
            "SELECT signal_key FROM mt5_executions WHERE user_id = ? LIMIT 500",
            (int(user_id),),
        ).fetchall()
    extra["existing_signal_keys"] = [str(row[0]) for row in rows]

    if _using_agent(mt5):
        try:
            preview = _agent_job(
                user_id, "preview", settings, runtime,
                timeout_seconds=75.0, extra_payload=extra,
                db_path=db_path, postgres=postgres,
            )
        except MT5TradingError:
            raise
    else:
        module = mt5 if mt5 is not None else _import_mt5()
        preview = trading.evaluate_order_preview(
            module, settings=settings, runtime=runtime,
            existing_signal_keys=extra["existing_signal_keys"],
            client_order_id=client_order_id, symbol=symbol, timeframe=timeframe,
        )
    if not isinstance(preview, dict):
        raise MT5TradingError("agent_invalid_result", "The local agent returned an invalid preview.")
    if preview.get("status") != "previewed":
        if preview.get("status") == "blocked":
            blocked = {
                "status": "blocked",
                "reason": str(preview.get("reason") or preview.get("code") or "no_signal"),
                "code": str(preview.get("code") or preview.get("reason") or "no_signal"),
                "detail": str(preview.get("detail") or "No order preview prepared."),
                "diagnostics": list(preview.get("diagnostics") or []),
                "account": preview.get("account"),
                "risk_cap_usd": preview.get("risk_cap_usd", trading.DEMO_MAX_RISK_USD),
            }
            if preview.get("details"):
                blocked["details"] = trading._json_safe(preview["details"])
            return trading._json_safe(blocked)
        raise MT5TradingError("agent_invalid_result", "The local agent returned an unusable preview.")

    preview = trading._json_safe(preview)
    preview["settings"] = settings.to_dict()
    preview["client_order_id"] = client_order_id
    preview["confirmation_phrase"] = ORDER_CONFIRMATION_PHRASE
    preview_hash = _preview_hash(preview)
    created_at = utc_now()
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=PREVIEW_TTL_SECONDS)).isoformat()
    with trading.connect(db_path, postgres=postgres) as connection:
        with connection:
            connection.execute(
                _intent_insert_sql(),
                _intent_values(
                    user_id, preview, intent_id=intent_id,
                    preview_hash=preview_hash, token_hash=token_hash,
                    created_at=created_at, expires_at=expires_at,
                ),
            )
    return _row_to_preview_public(
        _load_intent(user_id, intent_id, db_path=db_path, postgres=postgres),
        include_token=confirmation_token,
    )


def _persist_confirmed_execution(
    user_id: int,
    result: dict[str, Any],
    settings: TradingSettings,
    intent_id: str,
    *,
    db_path: Any = None,
    postgres: bool | None = None,
) -> dict[str, Any]:
    signal, plan, confirmation, account = _validate_agent_execution(result, settings)
    order_plan = OrderPlan(
        symbol=str(plan["symbol"]), side=str(plan["side"]),
        volume=float(plan["volume"]), entry_price=float(plan["price"]),
        stop_loss=float(plan["sl"]), take_profit=float(plan["tp"]),
        risk_amount=float(plan.get("risk_amount") or 0.0),
        reason=str(signal.get("reason") or plan.get("reason") or ""),
        signal_key=str(signal["signal_key"]),
        client_order_id=str(plan["client_order_id"]),
    )
    record_signal(
        user_id, signal_key=order_plan.signal_key, symbol=signal["symbol"],
        timeframe=str(signal.get("timeframe") or settings.timeframe),
        direction=str(signal.get("direction") or order_plan.side),
        candle_time=str(signal.get("candle_time") or ""),
        reason=order_plan.reason,
        indicators=dict(signal.get("indicators") or {}),
        mode=DEMO_MODE, db_path=db_path, postgres=postgres,
    )
    record_execution(
        user_id, plan=order_plan, mode=DEMO_MODE,
        broker_login=int(confirmation.get("broker_login") or account["login"]),
        broker_server=str(confirmation.get("broker_server") or account["server"]),
        order_ticket=int(confirmation["order_ticket"]),
        deal_ticket=int(confirmation["deal_ticket"]),
        position_ticket=confirmation.get("position_ticket"),
        volume_override=trading._safe_float(result.get("filled_volume")),
        price_override=trading._safe_float(result.get("actual_price")),
        status="confirmed",
        db_path=db_path, postgres=postgres,
    )
    _current_settings, runtime = _load_state(user_id, db_path=db_path, postgres=postgres)
    realized = trading._safe_float(result.get("realized"))
    if realized is not None:
        day = _utc_day()
        if runtime.day_key != day or runtime.day_start_equity is None:
            runtime.day_key = day
            runtime.day_start_equity = trading._safe_float(account.get("equity"))
            runtime.day_realized_loss = 0.0
        runtime.day_realized_loss = max(float(runtime.day_realized_loss or 0.0), -realized)
    runtime.last_candle_key = order_plan.signal_key
    runtime.last_cycle_at = _timestamp()
    save_state(user_id, settings, runtime, db_path=db_path, postgres=postgres)
    return {
        "status": str(result.get("status") or "executed"),
        "mode": DEMO_MODE,
        "intent_id": intent_id,
        "symbol": order_plan.symbol,
        "side": order_plan.side,
        "volume": float(result.get("filled_volume") or order_plan.volume),
        "entry_price": float(result.get("actual_price") or order_plan.entry_price),
        "stop_loss": order_plan.stop_loss,
        "take_profit": order_plan.take_profit,
        "order_ticket": int(confirmation["order_ticket"]),
        "deal_ticket": int(confirmation["deal_ticket"]),
        "position_ticket": confirmation.get("position_ticket"),
        "broker_confirmed": True,
        "sl_tp_verified": bool(confirmation.get("sl_tp_verified")),
        "broker_login": int(confirmation.get("broker_login") or account["login"]),
        "broker_server": str(confirmation.get("broker_server") or account["server"]),
        "signal_key": order_plan.signal_key,
        "client_order_id": order_plan.client_order_id,
        "position": result.get("position"),
    }


def _result_intent_fields(result: dict[str, Any]) -> dict[str, Any]:
    confirmation = dict(result.get("confirmation") or {})
    return trading._json_safe({
        "status": str(result.get("status") or "uncertain"),
        "order_ticket": confirmation.get("order_ticket") or result.get("order_ticket"),
        "deal_ticket": confirmation.get("deal_ticket") or result.get("deal_ticket"),
        "position_ticket": confirmation.get("position_ticket") or result.get("position_ticket"),
        "filled_volume": result.get("filled_volume") if result.get("filled_volume") is not None else confirmation.get("filled_volume"),
        "actual_price": result.get("actual_price") or confirmation.get("broker_price"),
        "sl_tp_verified": (1 if confirmation.get("sl_tp_verified") is True else
                           0 if confirmation.get("sl_tp_verified") is False else None),
        "position_snapshot_json": json.dumps(
            trading._json_safe(result.get("position")), sort_keys=True
        ) if result.get("position") is not None else None,
        "result_json": json.dumps(trading._json_safe(result), sort_keys=True),
        "error_code": (
            "aborted_price_moved"
            if result.get("status") == "aborted_price_moved"
            else result.get("error_code") or result.get("reason")
        ),
        "error_message": result.get("detail"),
        "completed_at": utc_now() if str(result.get("status")) in {
            "executed", "partial", "rejected", "aborted_price_moved"
        } else None,
    })


def reconcile_demo_order(
    user_id: int,
    *,
    intent_id: str,
    mt5: Any = None,
    db_path: Any = None,
    postgres: bool | None = None,
) -> dict[str, Any]:
    """Read-only broker reconciliation of an uncertain or completed DEMO intent."""
    row = _load_intent(user_id, intent_id, db_path=db_path, postgres=postgres)
    if row is None:
        raise MT5TradingError("confirmation_required", "Unknown order intent.")
    if row["status"] == "previewed":
        raise MT5TradingError("confirmation_required", "A preview cannot be reconciled before confirmation.")
    current_settings, runtime = _load_state(user_id, db_path=db_path, postgres=postgres)
    settings = _demo_settings(json.loads(row.get("preview_json") or "{}").get("settings") or current_settings)
    payload = _prepare_payload(row, settings, runtime)
    if _using_agent(mt5):
        result = _agent_job(
            user_id, "reconcile", settings, runtime,
            timeout_seconds=30.0, extra_payload=payload,
            db_path=db_path, postgres=postgres,
        )
    else:
        module = mt5 if mt5 is not None else _import_mt5()
        result = trading.reconcile_confirmed_order(module, payload=payload)
    if not isinstance(result, dict):
        raise MT5TradingError("agent_invalid_result", "The local agent returned an invalid reconciliation.")
    fields = _result_intent_fields(result)
    if result.get("broker_confirmed") is True and str(result.get("status")) in {"executed", "partial"}:
        try:
            confirmed = _persist_confirmed_execution(
                user_id, result, settings, intent_id,
                db_path=db_path, postgres=postgres,
            )
            fields.update({
                "status": "partial" if result.get("status") == "partial" else "executed",
                "completed_at": utc_now(),
            })
            result = {**result, "execution": confirmed}
        except MT5TradingError as error:
            fields.update({
                "status": "uncertain",
                "error_code": error.code,
                "error_message": error.message,
            })
    elif str(fields.get("status")) not in {"uncertain", "reconciled_not_found"}:
        fields["status"] = "uncertain"
    _update_intent(user_id, intent_id, fields, db_path=db_path, postgres=postgres)
    return trading._json_safe({
        **_row_to_preview_public(_load_intent(user_id, intent_id, db_path=db_path, postgres=postgres)),
        "reconciliation": result.get("reconciliation") or result,
    })


def confirm_demo_order(
    user_id: int,
    *,
    intent_id: str,
    confirmation_phrase: str,
    preview_hash: str | None = None,
    confirmation_token: str | None = None,
    mt5: Any = None,
    db_path: Any = None,
    postgres: bool | None = None,
) -> dict[str, Any]:
    """Atomically claim one unexpired preview and send at most one DEMO order."""
    if str(confirmation_phrase or "").strip() != ORDER_CONFIRMATION_PHRASE:
        raise MT5TradingError(
            "confirmation_required",
            f"Type '{ORDER_CONFIRMATION_PHRASE}' to authorize this DEMO order.",
        )
    row = _load_intent(user_id, intent_id, db_path=db_path, postgres=postgres)
    if row is None:
        raise MT5TradingError("confirmation_required", "Unknown order preview.")
    if row["status"] == "uncertain":
        return reconcile_demo_order(
            user_id, intent_id=intent_id, mt5=mt5,
            db_path=db_path, postgres=postgres,
        )
    expires = trading._parse_iso_epoch(row.get("expires_at"))
    if expires is None or expires <= time.time():
        raise MT5TradingError("preview_expired", "The prepared preview has expired. Prepare a new preview.")
    if confirmation_token is not None and str(confirmation_token).strip():
        stored = str(row.get("confirmation_token_hash") or "")
        candidate_hash = _confirmation_token_hash(str(confirmation_token).strip())
        if not stored or not hmac.compare_digest(stored, candidate_hash):
            raise MT5TradingError("confirmation_required", "Confirmation token does not match this preview.")
    elif preview_hash is not None and str(preview_hash).strip():
        if not hmac.compare_digest(str(row.get("preview_hash") or ""), str(preview_hash).strip()):
            raise MT5TradingError("confirmation_required", "Preview fingerprint does not match this preview.")
    else:
        raise MT5TradingError(
            "confirmation_required",
            "A matching preview_hash or confirmation_token is required.",
        )
    now = utc_now()
    with trading.connect(db_path, postgres=postgres) as connection:
        with connection:
            cursor = connection.execute(
                "UPDATE mt5_order_intents SET status = 'confirming', confirmed_at = ?, "
                "updated_at = ? WHERE intent_id = ? AND user_id = ? AND status = 'previewed' "
                "AND expires_at > ?",
                (now, now, str(intent_id), int(user_id), now),
            )
            claimed = int(getattr(cursor, "rowcount", 0) or 0) == 1
        connection.commit()
    if not claimed:
        raise MT5TradingError(
            "confirmation_required",
            "This preview is no longer confirmable; it may have been confirmed, expired or cancelled.",
        )
    current_settings, runtime = _load_state(user_id, db_path=db_path, postgres=postgres)
    settings = _demo_settings(
        json.loads(row.get("preview_json") or "{}").get("settings") or current_settings
    )
    payload = _prepare_payload(row, settings, runtime)
    job_id: str | None = None
    try:
        if _using_agent(mt5):
            result = _agent_job(
                user_id, "execute_order", settings, runtime,
                timeout_seconds=60.0, extra_payload=payload,
                expire_on_timeout=False, db_path=db_path, postgres=postgres,
            )
            job_id = str((result.get("job") or {}).get("job_id") or "") or None
        else:
            module = mt5 if mt5 is not None else _import_mt5()
            result = trading.execute_confirmed_order(module, payload=payload)
    except MT5TradingError as error:
        details = dict(error.details or {})
        job_id = job_id or str(details.get("job_id") or "")
        uncertain = error.code in {
            "agent_timeout", "uncertain_order", "unconfirmed_order",
            "agent_unavailable", "result_unavailable",
        }
        if uncertain:
            fields = {
                "status": "uncertain", "execution_job_id": job_id,
                "error_code": error.code, "error_message": error.message,
                "result_json": json.dumps(trading._json_safe(details), sort_keys=True),
            }
            _update_intent(user_id, intent_id, fields, db_path=db_path, postgres=postgres)
            try:
                return reconcile_demo_order(
                    user_id, intent_id=intent_id, mt5=mt5,
                    db_path=db_path, postgres=postgres,
                )
            except MT5TradingError as recon_error:
                return _row_to_preview_public(
                    _load_intent(user_id, intent_id, db_path=db_path, postgres=postgres)
                ) | {"reconciliation_error": recon_error.code}
        fields = {
            "status": "failed", "execution_job_id": job_id,
            "error_code": error.code, "error_message": error.message,
            "completed_at": utc_now(),
        }
        _update_intent(user_id, intent_id, fields, db_path=db_path, postgres=postgres)
        return _row_to_preview_public(
            _load_intent(user_id, intent_id, db_path=db_path, postgres=postgres)
        )
    if not isinstance(result, dict):
        _update_intent(
            user_id, intent_id,
            {"status": "uncertain", "error_code": "agent_invalid_result",
             "error_message": "The local agent returned an invalid execution result."},
            db_path=db_path, postgres=postgres,
        )
        return _row_to_preview_public(
            _load_intent(user_id, intent_id, db_path=db_path, postgres=postgres)
        )
    fields = _result_intent_fields(result)
    fields["execution_job_id"] = job_id
    status = str(result.get("status") or "")
    if status in {"executed", "partial"} and result.get("broker_confirmed") is True:
        try:
            confirmed = _persist_confirmed_execution(
                user_id, result, settings, intent_id,
                db_path=db_path, postgres=postgres,
            )
            fields["status"] = "partial" if status == "partial" else "executed"
            fields["completed_at"] = utc_now()
            result = {**result, "execution": confirmed}
        except MT5TradingError as error:
            fields.update({
                "status": "uncertain",
                "error_code": error.code,
                "error_message": error.message,
            })
            fields["completed_at"] = None
    elif status in {"rejected", "aborted_price_moved"}:
        fields["status"] = "failed"
    else:
        fields["status"] = "uncertain"
        fields["completed_at"] = None
    _update_intent(user_id, intent_id, fields, db_path=db_path, postgres=postgres)
    return trading._json_safe({
        **_row_to_preview_public(_load_intent(user_id, intent_id, db_path=db_path, postgres=postgres)),
        "confirmation": result.get("confirmation"),
        "execution": result,
    })


def _active_preview(user_id: int, *, db_path: Any = None, postgres: bool | None = None) -> dict[str, Any] | None:
    with trading.connect(db_path, postgres=postgres) as connection:
        row = connection.execute(
            "SELECT * FROM mt5_order_intents WHERE user_id = ? AND status = 'previewed' "
            "ORDER BY created_at DESC LIMIT 1",
            (int(user_id),),
        ).fetchone()
    if row is None:
        return None
    public = _row_to_preview_public(row)
    expires = trading._parse_iso_epoch(public.get("expires_at"))
    if expires is None or expires <= time.time():
        return None
    return public
