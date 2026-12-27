"""Verified MetaTrader 5 automated trading through the official local bridge.

This module uses MetaQuotes' official ``MetaTrader5`` Python package (or an
injected equivalent in tests) as the supported bridge to a locally running MT5
terminal. It never invents prices, account balances, fills or profits:

* Every account, price, order, position and deal is read from or confirmed by
  the broker terminal. If the package, terminal, login, symbol, price or risk
  verification is missing, the request fails closed.
* ``demo`` mode only accepts a broker account reported as DEMO
  (``ACCOUNT_TRADE_MODE_DEMO``). ``live`` mode additionally requires an explicit
  per-user authorization stored only after the user confirms the exact broker
  login and server. Modes never switch automatically.
* Position sizing is derived from a fixed fraction of verified equity and the
  broker's own stop distance / contract tick value. Trade size is NEVER
  increased to recover losses.
* Every order is confirmed against broker-side deal/position data before it is
  recorded as executed; a broker rejection or missing confirmation is an error.
* This service never reads or writes paper-trading accounts, balances or trades.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import pandas as pd

from app.services.paper_storage import connect, utc_now

logger = logging.getLogger(__name__)

PROVIDER_ID = "metatrader-5"
DEMO_MODE = "demo"
LIVE_MODE = "live"
MODES = frozenset({DEMO_MODE, LIVE_MODE})

# MetaTrader5 account trade-mode constants (verified against the official API).
ACCOUNT_TRADE_MODE_DEMO = 0
ACCOUNT_TRADE_MODE_CONTEST = 1
ACCOUNT_TRADE_MODE_REAL = 2

ORDER_TYPE_BUY = 0
ORDER_TYPE_SELL = 1
TRADE_ACTION_DEAL = 1
ORDER_TIME_GTC = 0
ORDER_FILLING_IOC = 1
ORDER_FILLING_RETURN = 2
TRADE_RETCODE_DONE = 10009
TRADE_RETCODE_PLACED = 10008

SYMBOL_TRADE_MODE_DISABLED = 0
SYMBOL_TRADE_MODE_LONGONLY = 1
SYMBOL_TRADE_MODE_SHORTONLY = 2
SYMBOL_TRADE_MODE_FULL = 3

DEAL_ENTRY_IN = 0
DEAL_ENTRY_OUT = 1
DEAL_ENTRY_INOUT = 2

DEFAULT_RISK_PERCENT = 1.0
DEFAULT_MAX_DAILY_LOSS_PERCENT = 3.0
DEFAULT_MAX_OPEN_POSITIONS = 3
DEFAULT_MAX_DRAWDOWN_PERCENT = 10.0
DEFAULT_MIN_RR = 1.5
DEFAULT_SL_ATR_MULTIPLIER = 1.5
DEFAULT_TP_ATR_MULTIPLIER = 3.0
DEFAULT_MAX_LOT = 10.0
DEFAULT_MAGIC = 20261224
MAX_TICK_AGE_SECONDS = 120.0
MAX_CANDLE_AGE_SECONDS = 300.0
MIN_CANDLES = 30
MAX_CANDLES = 500
MAX_STEPS_PER_CYCLE = 1
_SYMBOL_PATTERN = re.compile(r"^[A-Za-z0-9._#-]{1,64}$")


class MT5TradingError(ValueError):
    """Typed, credential-free trading failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _now_epoch() -> int:
    return int(time.time())


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _import_mt5() -> Any:
    try:
        import MetaTrader5 as mt5  # type: ignore[import-not-found]
    except Exception as error:  # noqa: BLE001 - absence is an honest state
        raise MT5TradingError(
            "package_missing",
            "The official MetaTrader5 Python package is not installed in this backend environment. "
            "MT5 order execution requires the backend to run on the same machine as a logged-in "
            "MetaTrader 5 terminal.",
        ) from error
    return mt5


@dataclass(frozen=True)
class TradingSettings:
    mode: str = DEMO_MODE
    symbol: str = ""
    timeframe: str = "15m"
    risk_percent: float = DEFAULT_RISK_PERCENT
    max_daily_loss_percent: float = DEFAULT_MAX_DAILY_LOSS_PERCENT
    max_open_positions: int = DEFAULT_MAX_OPEN_POSITIONS
    max_drawdown_percent: float = DEFAULT_MAX_DRAWDOWN_PERCENT
    min_rr: float = DEFAULT_MIN_RR
    sl_atr_multiplier: float = DEFAULT_SL_ATR_MULTIPLIER
    tp_atr_multiplier: float = DEFAULT_TP_ATR_MULTIPLIER
    max_lot: float = DEFAULT_MAX_LOT
    magic: int = DEFAULT_MAGIC
    expected_login: int | None = None
    expected_server: str = ""
    emergency_stop: bool = False
    live_authorized: bool = False
    live_authorized_at: str = ""
    auto_enabled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "risk_percent": self.risk_percent,
            "max_daily_loss_percent": self.max_daily_loss_percent,
            "max_open_positions": self.max_open_positions,
            "max_drawdown_percent": self.max_drawdown_percent,
            "min_rr": self.min_rr,
            "sl_atr_multiplier": self.sl_atr_multiplier,
            "tp_atr_multiplier": self.tp_atr_multiplier,
            "max_lot": self.max_lot,
            "magic": self.magic,
            "expected_login": self.expected_login,
            "expected_server": self.expected_server,
            "emergency_stop": self.emergency_stop,
            "live_authorized": self.live_authorized,
            "live_authorized_at": self.live_authorized_at,
            "auto_enabled": self.auto_enabled,
        }


@dataclass
class TradingRuntime:
    peak_equity: float | None = None
    day_key: str = ""
    day_start_equity: float | None = None
    day_realized_loss: float = 0.0
    last_candle_key: str = ""
    last_cycle_at: str = ""


@dataclass(frozen=True)
class BrokerAccount:
    login: int
    name: str
    server: str
    company: str
    currency: str
    trade_mode: int
    is_demo: bool
    balance: float
    equity: float
    margin: float
    free_margin: float
    leverage: int
    trade_allowed: bool

    def public(self) -> dict[str, Any]:
        return {
            "login": self.login,
            "name": self.name,
            "server": self.server,
            "company": self.company,
            "currency": self.currency,
            "trade_mode": "demo" if self.is_demo else "live",
            "balance": self.balance,
            "equity": self.equity,
            "margin": self.margin,
            "free_margin": self.free_margin,
            "leverage": self.leverage,
            "trade_allowed": self.trade_allowed,
        }


@dataclass(frozen=True)
class SymbolSpec:
    symbol: str
    digits: int
    point: float
    volume_min: float
    volume_max: float
    volume_step: float
    stops_level: float
    tick_size: float
    tick_value: float
    trade_mode: int
    bid: float
    ask: float
    tick_time: int

    def public(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "digits": self.digits,
            "point": self.point,
            "volume_min": self.volume_min,
            "volume_max": self.volume_max,
            "volume_step": self.volume_step,
            "stops_level": self.stops_level,
            "bid": self.bid,
            "ask": self.ask,
            "tick_time": self.tick_time,
        }


@dataclass(frozen=True)
class OrderPlan:
    symbol: str
    side: str
    volume: float
    entry_price: float
    stop_loss: float
    take_profit: float
    risk_amount: float
    reason: str
    signal_key: str
    client_order_id: str = field(default_factory=lambda: "CT-" + uuid.uuid4().hex[:24])


# ---------------------------------------------------------------------------
# State persistence (additive tables only; never touches paper balances)
# ---------------------------------------------------------------------------

def _default_settings() -> TradingSettings:
    return TradingSettings(
        expected_login=int(os.getenv("MT5_EXPECTED_LOGIN") or 0) or None,
        expected_server=(os.getenv("MT5_EXPECTED_SERVER") or "").strip(),
        magic=int(os.getenv("MT5_MAGIC") or DEFAULT_MAGIC),
    )


def _load_state(
    user_id: int, *, db_path: Any = None, postgres: bool | None = None
) -> tuple[TradingSettings, TradingRuntime]:
    with connect(db_path, postgres=postgres) as connection:
        row = connection.execute(
            "SELECT payload FROM mt5_trading_state WHERE user_id = ?", (int(user_id),)
        ).fetchone()
    if row is None:
        return _default_settings(), TradingRuntime()
    payload = json.loads(row["payload"]) if isinstance(row["payload"], str) else dict(row["payload"])
    settings_payload = dict(payload.get("settings") or {})
    defaults = _default_settings().to_dict()
    defaults.update(settings_payload)
    if defaults["mode"] not in MODES:
        defaults["mode"] = DEMO_MODE
    settings = TradingSettings(**defaults)
    runtime_payload = dict(payload.get("runtime") or {})
    runtime = TradingRuntime(
        peak_equity=_safe_float(runtime_payload.get("peak_equity")),
        day_key=str(runtime_payload.get("day_key") or ""),
        day_start_equity=_safe_float(runtime_payload.get("day_start_equity")),
        day_realized_loss=float(runtime_payload.get("day_realized_loss") or 0.0),
        last_candle_key=str(runtime_payload.get("last_candle_key") or ""),
        last_cycle_at=str(runtime_payload.get("last_cycle_at") or ""),
    )
    return settings, runtime


def save_state(
    user_id: int,
    settings: TradingSettings,
    runtime: TradingRuntime,
    *,
    db_path: Any = None,
    postgres: bool | None = None,
) -> None:
    payload = json.dumps({"settings": settings.to_dict(), "runtime": runtime.__dict__})
    with connect(db_path, postgres=postgres) as connection:
        with connection:
            connection.execute(
                "INSERT INTO mt5_trading_state (user_id, payload, updated_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET payload = excluded.payload, "
                "updated_at = excluded.updated_at",
                (int(user_id), payload, _timestamp()),
            )


def record_signal(
    user_id: int,
    *,
    signal_key: str,
    symbol: str,
    timeframe: str,
    direction: str,
    candle_time: str,
    reason: str,
    indicators: dict[str, Any],
    mode: str,
    db_path: Any = None,
    postgres: bool | None = None,
) -> bool:
    """Persist one explained signal; returns False when it already exists."""
    with connect(db_path, postgres=postgres) as connection:
        try:
            with connection:
                connection.execute(
                    "INSERT INTO mt5_signals (signal_key, user_id, symbol, timeframe, "
                    "direction, candle_time, reason, indicators_json, mode, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        signal_key, int(user_id), symbol, timeframe, direction,
                        candle_time, reason, json.dumps(indicators, sort_keys=True),
                        mode, _timestamp(),
                    ),
                )
        except sqlite3.IntegrityError:
            return False
        except Exception as error:  # pragma: no cover - backend-specific unique errors
            if "unique" in str(error).lower() or "duplicate" in str(error).lower():
                return False
            raise
    return True


def record_execution(
    user_id: int,
    *,
    plan: OrderPlan,
    mode: str,
    broker_login: int,
    broker_server: str,
    order_ticket: int,
    deal_ticket: int,
    position_ticket: int | None,
    db_path: Any = None,
    postgres: bool | None = None,
) -> None:
    with connect(db_path, postgres=postgres) as connection:
        with connection:
            connection.execute(
                "INSERT INTO mt5_executions (user_id, client_order_id, mode, symbol, side, "
                "volume, price, sl, tp, order_ticket, deal_ticket, position_ticket, "
                "broker_login, broker_server, signal_key, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'confirmed', ?)",
                (
                    int(user_id), plan.client_order_id, mode, plan.symbol, plan.side,
                    plan.volume, plan.entry_price, plan.stop_loss, plan.take_profit,
                    int(order_ticket), int(deal_ticket), position_ticket,
                    int(broker_login), broker_server, plan.signal_key, _timestamp(),
                ),
            )


def list_signals(
    user_id: int, *, limit: int = 50, db_path: Any = None, postgres: bool | None = None
) -> list[dict[str, Any]]:
    bounded = max(1, min(200, int(limit)))
    with connect(db_path, postgres=postgres) as connection:
        rows = connection.execute(
            "SELECT signal_key, symbol, timeframe, direction, candle_time, reason, "
            "indicators_json, mode, created_at FROM mt5_signals WHERE user_id = ? "
            "ORDER BY created_at DESC, signal_key DESC LIMIT ?",
            (int(user_id), bounded),
        ).fetchall()
    return [
        {
            "signal_key": row["signal_key"],
            "symbol": row["symbol"],
            "timeframe": row["timeframe"],
            "direction": row["direction"],
            "candle_time": row["candle_time"],
            "reason": row["reason"],
            "indicators": json.loads(row["indicators_json"]),
            "mode": row["mode"],
            "created_at": row["created_at"],
        }
        for row in (rows or [])
    ]


def list_executions(
    user_id: int, *, limit: int = 50, db_path: Any = None, postgres: bool | None = None
) -> list[dict[str, Any]]:
    bounded = max(1, min(200, int(limit)))
    with connect(db_path, postgres=postgres) as connection:
        rows = connection.execute(
            "SELECT * FROM mt5_executions WHERE user_id = ? "
            "ORDER BY created_at DESC, client_order_id DESC LIMIT ?",
            (int(user_id), bounded),
        ).fetchall()
    return [dict(row) for row in (rows or [])]


# ---------------------------------------------------------------------------
# Verified broker bridge
# ---------------------------------------------------------------------------

def _last_error(mt5: Any) -> str:
    try:
        code, message = mt5.last_error()
    except Exception:  # noqa: BLE001
        return "The MetaTrader 5 terminal returned an error."
    text = str(message or "").strip()
    return f"The MetaTrader 5 terminal rejected the request (code {code})." if not text else text


def ensure_connected(mt5: Any, terminal_path: str | None = None) -> None:
    resolved_path = (
        terminal_path if terminal_path is not None else os.getenv("MT5_TERMINAL_PATH", "")
    ).strip()
    if resolved_path and not os.path.isfile(resolved_path):
        raise MT5TradingError(
            "terminal_unavailable",
            f"Configured MT5_TERMINAL_PATH does not exist: {resolved_path}",
        )
    try:
        ok = bool(mt5.initialize(path=resolved_path) if resolved_path else mt5.initialize())
    except Exception as error:  # noqa: BLE001
        raise MT5TradingError(
            "terminal_unavailable",
            "The local MetaTrader 5 terminal could not be initialized. Start the terminal "
            "and log in to the intended broker account inside it.",
        ) from error
    if not ok:
        raise MT5TradingError("terminal_unavailable", _last_error(mt5))


def reset_connection(mt5: Any) -> None:
    try:
        mt5.shutdown()
    except Exception:  # noqa: BLE001
        pass


def _with_recovery(mt5: Any, operation: Any, *args: Any, **kwargs: Any) -> Any:
    """Retry once after a lost terminal session; never retry order sends."""
    try:
        return operation(*args, **kwargs)
    except MT5TradingError:
        raise
    except Exception as error:  # noqa: BLE001
        reset_connection(mt5)
        try:
            ensure_connected(mt5)
        except MT5TradingError:
            raise error from None
        try:
            return operation(*args, **kwargs)
        except Exception as retry_error:  # noqa: BLE001
            raise MT5TradingError(
                "terminal_unavailable",
                "MetaTrader 5 connection failed. No order was placed and no state changed.",
            ) from retry_error


def read_account(mt5: Any) -> BrokerAccount:
    ensure_connected(mt5)
    info = _with_recovery(mt5, mt5.account_info)
    if info is None:
        raise MT5TradingError(
            "not_logged_in",
            "No broker account is logged in to the MetaTrader 5 terminal.",
        )
    login = getattr(info, "login", None)
    trade_mode = getattr(info, "trade_mode", None)
    balance = _safe_float(getattr(info, "balance", None))
    equity = _safe_float(getattr(info, "equity", None))
    if not login or trade_mode is None or balance is None or equity is None or balance <= 0 or equity <= 0:
        raise MT5TradingError(
            "account_unverified",
            "The broker did not return a complete, verified account identity and balance.",
        )
    margin = _safe_float(getattr(info, "margin", None)) or 0.0
    free_margin = _safe_float(getattr(info, "free_margin", None)) or 0.0
    return BrokerAccount(
        login=int(login),
        name=str(getattr(info, "name", "") or ""),
        server=str(getattr(info, "server", "") or ""),
        company=str(getattr(info, "company", "") or ""),
        currency=str(getattr(info, "currency", "") or ""),
        trade_mode=int(trade_mode),
        is_demo=int(trade_mode) == ACCOUNT_TRADE_MODE_DEMO,
        balance=balance,
        equity=equity,
        margin=margin,
        free_margin=free_margin,
        leverage=int(getattr(info, "leverage", 0) or 0),
        trade_allowed=bool(getattr(info, "trade_allowed", True)),
    )


def verify_mode(account: BrokerAccount, settings: TradingSettings) -> None:
    if settings.mode not in MODES:
        raise MT5TradingError("invalid_mode", "Trading mode must be demo or live.")
    if settings.expected_login and account.login != int(settings.expected_login):
        raise MT5TradingError(
            "account_mismatch",
            "The connected broker account differs from the authorized account. Trading is blocked.",
        )
    if settings.expected_server and account.server.strip().lower() != settings.expected_server.strip().lower():
        raise MT5TradingError(
            "account_mismatch",
            "The connected broker server differs from the authorized server. Trading is blocked.",
        )
    if settings.mode == DEMO_MODE and not account.is_demo:
        raise MT5TradingError(
            "demo_mode_requires_demo_account",
            "DEMO mode refuses to place orders on a real-money broker account.",
        )
    if settings.mode == LIVE_MODE:
        if account.is_demo:
            raise MT5TradingError(
                "live_mode_requires_real_account",
                "LIVE mode requires a real-money broker account reported by the terminal.",
            )
        if not settings.live_authorized:
            raise MT5TradingError(
                "live_authorization_required",
                "Live execution requires explicit user authorization before any order can be sent.",
            )
    if not account.trade_allowed:
        raise MT5TradingError(
            "trading_disabled",
            "The broker account does not allow trading at this time.",
        )


def read_symbol(mt5: Any, symbol: str) -> SymbolSpec:
    cleaned = str(symbol or "").strip()
    if not _SYMBOL_PATTERN.fullmatch(cleaned):
        raise MT5TradingError("invalid_symbol", "Symbol must be a valid broker instrument code.")
    ensure_connected(mt5)
    _with_recovery(mt5, mt5.symbol_select, cleaned, True)
    info = _with_recovery(mt5, mt5.symbol_info, cleaned)
    tick = _with_recovery(mt5, mt5.symbol_info_tick, cleaned)
    if info is None or tick is None:
        raise MT5TradingError("symbol_unavailable", f"Broker does not expose symbol {cleaned}.")
    trade_mode = int(getattr(info, "trade_mode", SYMBOL_TRADE_MODE_DISABLED))
    if trade_mode == SYMBOL_TRADE_MODE_DISABLED:
        raise MT5TradingError("symbol_unavailable", f"Broker disabled trading for {cleaned}.")
    bid = _safe_float(getattr(tick, "bid", None))
    ask = _safe_float(getattr(tick, "ask", None))
    now = _now_epoch()
    tick_time = int(getattr(tick, "time", 0) or 0)
    if bid is None or ask is None or bid <= 0 or ask <= bid:
        raise MT5TradingError("invalid_price", f"Broker returned an invalid quote for {cleaned}.")
    if tick_time <= 0 or now - tick_time > MAX_TICK_AGE_SECONDS:
        raise MT5TradingError("stale_price", f"Broker quote for {cleaned} is stale. No order sent.")
    digits = int(getattr(info, "digits", 0) or 0)
    point = _safe_float(getattr(info, "point", None)) or 10 ** (-digits)
    volume_min = _safe_float(getattr(info, "volume_min", None)) or 0.0
    volume_max = _safe_float(getattr(info, "volume_max", None)) or 0.0
    volume_step = _safe_float(getattr(info, "volume_step", None)) or 0.0
    stops_level = _safe_float(getattr(info, "trade_stops_level", None)) or 0.0
    tick_size = _safe_float(getattr(info, "trade_tick_size", None)) or point
    tick_value = _safe_float(getattr(info, "trade_tick_value", None)) or 0.0
    if volume_min <= 0 or volume_max < volume_min or volume_step <= 0 or tick_size <= 0 or tick_value <= 0:
        raise MT5TradingError("symbol_unverified", f"Broker contract details for {cleaned} are incomplete.")
    return SymbolSpec(
        symbol=cleaned, digits=digits, point=point, volume_min=volume_min,
        volume_max=volume_max, volume_step=volume_step, stops_level=stops_level,
        tick_size=tick_size, tick_value=tick_value, trade_mode=trade_mode,
        bid=bid, ask=ask, tick_time=tick_time,
    )


def completed_candles(mt5: Any, symbol: str, interval: str, count: int = 120) -> pd.DataFrame:
    seconds = {
        "1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600,
        "4h": 14400, "1d": 86400,
    }
    if interval not in seconds:
        raise MT5TradingError("invalid_timeframe", "Unsupported MT5 timeframe.")
    tf_attr = {
        "1m": "TIMEFRAME_M1", "5m": "TIMEFRAME_M5", "15m": "TIMEFRAME_M15",
        "30m": "TIMEFRAME_M30", "1h": "TIMEFRAME_H1", "4h": "TIMEFRAME_H4",
        "1d": "TIMEFRAME_D1",
    }[interval]
    timeframe = getattr(mt5, tf_attr, None)
    if timeframe is None:
        raise MT5TradingError("invalid_timeframe", "The MT5 bridge does not expose that timeframe.")
    ensure_connected(mt5)
    requested = max(MIN_CANDLES + 2, min(MAX_CANDLES, int(count)))
    rates = _with_recovery(mt5, mt5.copy_rates_from_pos, symbol, timeframe, 0, requested)
    if rates is None or len(rates) < MIN_CANDLES:
        raise MT5TradingError("insufficient_data", f"Not enough completed candles for {symbol}.")
    frame = pd.DataFrame(rates)
    for column in ("time", "open", "high", "low", "close"):
        if column not in frame.columns:
            raise MT5TradingError("invalid_data", "Broker candle data was incomplete.")
    frame["time"] = pd.to_numeric(frame["time"], errors="coerce")
    for column in ("open", "high", "low", "close"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame = frame.dropna(subset=["time", "open", "high", "low", "close"])
    frame = frame[(frame[["open", "high", "low", "close"]] > 0).all(axis=1)]
    frame = frame[~frame["time"].duplicated(keep="last")].sort_values("time")
    if len(frame) < MIN_CANDLES:
        raise MT5TradingError("insufficient_data", f"Not enough valid candles for {symbol}.")
    now = _now_epoch()
    step = seconds[interval]
    # Drop the currently forming candle; only completed candles drive signals.
    while len(frame) > 1 and now < int(frame.iloc[-1]["time"]) + step:
        frame = frame.iloc[:-1]
    if len(frame) < MIN_CANDLES:
        raise MT5TradingError("insufficient_data", f"Not enough completed candles for {symbol}.")
    if now - int(frame.iloc[-1]["time"]) > step + MAX_CANDLE_AGE_SECONDS:
        raise MT5TradingError("stale_data", f"Completed candle data for {symbol} is stale.")
    frame["volume"] = pd.to_numeric(
        frame["volume"] if "volume" in frame.columns else frame.get("tick_volume", 0),
        errors="coerce",
    ).fillna(0.0)
    return frame.reset_index(drop=True)


def broker_positions(mt5: Any, magic: int | None = None) -> list[dict[str, Any]]:
    ensure_connected(mt5)
    rows = _with_recovery(mt5, mt5.positions_get)
    items = [dict(row._asdict()) if hasattr(row, "_asdict") else dict(row) for row in (rows or [])]
    if magic is not None:
        items = [item for item in items if int(item.get("magic") or 0) == int(magic)]
    return items


def broker_deals(
    mt5: Any, *, start_epoch: int | None = None, end_epoch: int | None = None
) -> list[dict[str, Any]]:
    ensure_connected(mt5)
    end = int(end_epoch or (_now_epoch() + 60))
    start = int(start_epoch or (end - 86400 * 30))
    rows = _with_recovery(mt5, mt5.history_deals_get, start, end)
    return [dict(row._asdict()) if hasattr(row, "_asdict") else dict(row) for row in (rows or [])]


# ---------------------------------------------------------------------------
# Risk management
# ---------------------------------------------------------------------------

def _round_volume(value: float, spec: SymbolSpec) -> float:
    step = spec.volume_step
    rounded = math.floor(value / step + 1e-9) * step
    return round(_clamp(rounded, spec.volume_min, min(spec.volume_max, step * 100000)), 8)


def build_order_plan(
    *,
    direction: str,
    spec: SymbolSpec,
    account: BrokerAccount,
    settings: TradingSettings,
    reason: str,
    signal_key: str,
    atr: float,
    positions: list[dict[str, Any]],
    runtime: TradingRuntime,
) -> OrderPlan:
    """Validate every risk gate and size the order from verified broker data."""
    if settings.emergency_stop:
        raise MT5TradingError("emergency_stop", "Emergency stop is active. No order placed.")
    if direction not in {"buy", "sell"}:
        raise MT5TradingError("invalid_signal", "Signal direction must be buy or sell.")
    if int(settings.max_open_positions) < 1:
        raise MT5TradingError("risk_invalid", "Maximum open positions must be at least 1.")
    if not (0.05 <= float(settings.risk_percent) <= 5.0):
        raise MT5TradingError("risk_invalid", "Risk per trade must be between 0.05% and 5%.")
    if not (0.5 <= float(settings.max_daily_loss_percent) <= 20.0):
        raise MT5TradingError("risk_invalid", "Maximum daily loss must be between 0.5% and 20%.")
    if not (1.0 <= float(settings.max_drawdown_percent) <= 50.0):
        raise MT5TradingError("risk_invalid", "Maximum drawdown must be between 1% and 50%.")
    if not (0.5 <= float(settings.min_rr) <= 10.0):
        raise MT5TradingError("risk_invalid", "Minimum reward-to-risk must be between 0.5 and 10.")
    if not (0.1 <= float(settings.sl_atr_multiplier) <= 10.0):
        raise MT5TradingError("risk_invalid", "Stop-loss ATR multiplier is out of range.")
    if not (0.2 <= float(settings.tp_atr_multiplier) <= 30.0):
        raise MT5TradingError("risk_invalid", "Take-profit ATR multiplier is out of range.")
    if float(settings.tp_atr_multiplier) < float(settings.min_rr) * float(settings.sl_atr_multiplier):
        raise MT5TradingError(
            "risk_invalid", "Take-profit distance must satisfy the configured minimum reward-to-risk."
        )
    if float(settings.max_lot) <= 0:
        raise MT5TradingError("risk_invalid", "Maximum lot size must be positive.")

    own = [p for p in positions if int(p.get("magic") or 0) == int(settings.magic)]
    if len(own) >= int(settings.max_open_positions):
        raise MT5TradingError("max_open_positions", "Maximum open positions reached. No order placed.")
    for position in own:
        if str(position.get("symbol")) == spec.symbol:
            raise MT5TradingError(
                "duplicate_order", f"A broker position for {spec.symbol} is already open."
            )
    day = _utc_day()
    if runtime.day_key != day or runtime.day_start_equity is None:
        runtime.day_key = day
        runtime.day_start_equity = account.equity
        runtime.day_realized_loss = 0.0
    if runtime.peak_equity is None or account.equity > runtime.peak_equity:
        runtime.peak_equity = account.equity
    daily_limit = account.equity * float(settings.max_daily_loss_percent) / 100.0
    if runtime.day_realized_loss >= daily_limit:
        raise MT5TradingError("daily_loss_limit", "Daily loss limit reached. No new order placed.")
    drawdown = (
        (runtime.peak_equity - account.equity) / runtime.peak_equity * 100.0
        if runtime.peak_equity and runtime.peak_equity > 0 else 0.0
    )
    if drawdown >= float(settings.max_drawdown_percent):
        raise MT5TradingError("max_drawdown", "Maximum drawdown reached. No new order placed.")
    if account.free_margin <= 0:
        raise MT5TradingError("insufficient_margin", "Broker reported no free margin.")

    atr = _safe_float(atr) or 0.0
    if atr <= 0:
        raise MT5TradingError("invalid_data", "Average true range could not be calculated.")
    min_stop_distance = max(spec.stops_level * spec.point, spec.point)
    stop_distance = max(atr * float(settings.sl_atr_multiplier), min_stop_distance)
    target_distance = max(atr * float(settings.tp_atr_multiplier), stop_distance * float(settings.min_rr))
    digits = max(0, min(8, spec.digits))
    buy = direction == "buy"
    entry = spec.ask if buy else spec.bid
    stop_loss = round(entry - stop_distance if buy else entry + stop_distance, digits)
    take_profit = round(entry + target_distance if buy else entry - target_distance, digits)
    actual_stop = abs(entry - stop_loss)
    actual_target = abs(take_profit - entry)
    if actual_stop < min_stop_distance - 1e-12:
        raise MT5TradingError("invalid_stop_loss", "Stop-loss is closer than the broker minimum distance.")
    if buy and not (stop_loss < entry < take_profit):
        raise MT5TradingError("invalid_stop_loss", "Buy stop-loss/take-profit prices are invalid.")
    if not buy and not (take_profit < entry < stop_loss):
        raise MT5TradingError("invalid_stop_loss", "Sell stop-loss/take-profit prices are invalid.")
    if actual_target < actual_stop * float(settings.min_rr) - 1e-9:
        raise MT5TradingError("invalid_take_profit", "Take-profit does not meet minimum reward-to-risk.")

    # Fixed fractional risk on current equity; never scale up after losses.
    risk_amount = account.equity * float(settings.risk_percent) / 100.0
    value_per_lot_per_price = spec.tick_value / spec.tick_size
    raw_lots = risk_amount / (actual_stop * value_per_lot_per_price)
    volume = _round_volume(min(raw_lots, float(settings.max_lot)), spec)
    if volume < spec.volume_min:
        raise MT5TradingError("position_too_small", "Calculated lot size is below the broker minimum.")
    estimated_margin = volume * actual_stop * value_per_lot_per_price
    if estimated_margin > account.free_margin:
        raise MT5TradingError("insufficient_margin", "Sized position exceeds verified free margin.")
    return OrderPlan(
        symbol=spec.symbol, side=direction, volume=volume, entry_price=entry,
        stop_loss=stop_loss, take_profit=take_profit, risk_amount=risk_amount,
        reason=reason, signal_key=signal_key,
    )


def send_broker_order(
    mt5: Any,
    *,
    plan: OrderPlan,
    account: BrokerAccount,
    settings: TradingSettings,
) -> dict[str, Any]:
    """Send one order and require broker-side deal/position confirmation."""
    ensure_connected(mt5)
    order_type = mt5.ORDER_TYPE_BUY if plan.side == "buy" else mt5.ORDER_TYPE_SELL
    filling = getattr(mt5, "ORDER_FILLING_IOC", ORDER_FILLING_IOC)
    request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": plan.symbol,
        "volume": float(plan.volume),
        "type": order_type,
        "price": float(plan.entry_price),
        "sl": float(plan.stop_loss),
        "tp": float(plan.take_profit),
        "deviation": int(getattr(mt5, "MAX_DEVIATION", 20)),
        "magic": int(settings.magic),
        "comment": plan.client_order_id,
        "type_time": getattr(mt5, "ORDER_TIME_GTC", ORDER_TIME_GTC),
        "type_filling": filling,
    }
    try:
        result = mt5.order_send(request)
    except Exception as error:  # noqa: BLE001
        raise MT5TradingError("order_failed", "The broker terminal did not accept the order request.") from error
    retcode = int(getattr(result, "retcode", -1))
    done_codes = {
        int(getattr(mt5, "TRADE_RETCODE_DONE", TRADE_RETCODE_DONE)),
        int(getattr(mt5, "TRADE_RETCODE_PLACED", TRADE_RETCODE_PLACED)),
    }
    if result is None or retcode not in done_codes:
        comment = str(getattr(result, "comment", "") or "")[:160]
        raise MT5TradingError("order_rejected", f"Broker rejected the order: {comment or 'no reason given'}.")
    deal_ticket = int(getattr(result, "deal", 0) or 0)
    order_ticket = int(getattr(result, "order", 0) or 0)
    if deal_ticket <= 0 or order_ticket <= 0:
        raise MT5TradingError(
            "unconfirmed_order", "Broker did not return a deal/order ticket. Payment/order state unchanged."
        )
    # Broker-side confirmation: verify the actual deal reported by the terminal.
    deals = broker_deals(mt5, start_epoch=_now_epoch() - 600, end_epoch=_now_epoch() + 60)
    matching = [deal for deal in deals if int(deal.get("ticket") or 0) == deal_ticket]
    if not matching:
        raise MT5TradingError(
            "unconfirmed_order", "Broker did not confirm the executed deal in trade history."
        )
    deal = matching[0]
    if (
        str(deal.get("symbol")) != plan.symbol
        or abs(float(deal.get("volume") or 0) - plan.volume) > 1e-6
        or int(deal.get("magic") or 0) != int(settings.magic)
        or str(deal.get("comment") or "") != plan.client_order_id
    ):
        raise MT5TradingError(
            "unconfirmed_order", "Broker deal details did not match the submitted order."
        )
    position_ticket = int(deal.get("position_id") or 0) or None
    return {
        "order_ticket": order_ticket,
        "deal_ticket": deal_ticket,
        "position_ticket": position_ticket,
        "broker_price": float(deal.get("price") or plan.entry_price),
        "broker_login": int(getattr(result, "login", account.login) or account.login),
        "broker_server": account.server,
        "confirmed": True,
    }


def daily_realized_pnl(mt5: Any, *, magic: int, account: BrokerAccount) -> float:
    """Realized P/L from broker deals since UTC midnight, never invented."""
    midnight = int(datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    deals = broker_deals(mt5, start_epoch=midnight)
    total = 0.0
    for deal in deals:
        if int(deal.get("magic") or 0) != int(magic):
            continue
        if int(deal.get("entry") or -1) in {DEAL_ENTRY_OUT, DEAL_ENTRY_INOUT}:
            total += float(deal.get("profit") or 0.0) + float(deal.get("swap") or 0.0) + float(deal.get("commission") or 0.0)
    return round(total, 2)


def performance_stats(mt5: Any, *, magic: int, account: BrokerAccount) -> dict[str, Any]:
    """Actual broker-reported performance; empty history produces zero counts."""
    deals = broker_deals(mt5, start_epoch=_now_epoch() - 86400 * 365)
    closes = [
        deal for deal in deals
        if int(deal.get("magic") or 0) == int(magic)
        and int(deal.get("entry") or -1) in {DEAL_ENTRY_OUT, DEAL_ENTRY_INOUT}
    ]
    wins = [d for d in closes if float(d.get("profit") or 0) > 0]
    losses = [d for d in closes if float(d.get("profit") or 0) < 0]
    net = round(sum(float(d.get("profit") or 0) + float(d.get("swap") or 0) + float(d.get("commission") or 0) for d in closes), 2)
    return {
        "closed_trades": len(closes),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_percent": round(len(wins) / len(closes) * 100.0, 2) if closes else 0.0,
        "net_realized_profit": net,
        "currency": account.currency,
        "source": "broker_history_deals",
        "note": "Computed only from verified broker deal history. Unrealized profit is excluded.",
    }
