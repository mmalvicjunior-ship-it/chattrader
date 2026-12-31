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
ORDER_FILLING_FOK = 0
ORDER_FILLING_IOC = 1
ORDER_FILLING_RETURN = 2
TRADE_RETCODE_PLACED = 10008
TRADE_RETCODE_DONE = 10009
TRADE_RETCODE_DONE_PARTIAL = 10010
TRADE_RETCODE_TIMEOUT = 10012
TRADE_RETCODE_CONNECTION = 10031

SYMBOL_TRADE_MODE_DISABLED = 0
SYMBOL_TRADE_MODE_LONGONLY = 1
SYMBOL_TRADE_MODE_SHORTONLY = 2
SYMBOL_TRADE_MODE_CLOSEONLY = 3
SYMBOL_TRADE_MODE_FULL = 4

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
# Fixed, server-enforced maximum estimated risk per DEMO order. This cap is
# intentionally not a user setting and cannot be raised through the API.
DEMO_MAX_RISK_USD = 10.0
DEFAULT_MAGIC = 20261224
MAX_TICK_AGE_SECONDS = 120.0
MAX_CANDLE_AGE_SECONDS = 300.0
MIN_CANDLES = 30
MAX_CANDLES = 500
MAX_STEPS_PER_CYCLE = 1

# Broker clock offset is stable for the life of a terminal session; cache it so a
# momentarily stale tick cannot manufacture a bogus small offset and break candle
# freshness (which used to surface as intermittent "stale_data" errors).
BROKER_OFFSET_CACHE_TTL_SECONDS = 300.0
BROKER_OFFSET_ADOPT_MAX_DELTA_SECONDS = 300.0
_broker_offset_cache = {"value": 0.0, "updated_at": 0.0}
_SYMBOL_PATTERN = re.compile(r"^[A-Za-z0-9._#-]{1,64}$")


class MT5TradingError(ValueError):
    """Typed, credential-free trading failure."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def _now_epoch() -> int:
    return int(time.time())


def _parse_iso_epoch(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _json_safe(value: Any) -> Any:
    """Convert bridge/numpy payloads into strict JSON (NaN/inf become None)."""
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if hasattr(value, "item") and callable(getattr(value, "item")):
        try:
            return _json_safe(value.item())
        except Exception:  # noqa: BLE001
            return str(value)
    number = _safe_float(value)
    return number if number is not None else str(value)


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
        mode_label = {
            ACCOUNT_TRADE_MODE_DEMO: "demo",
            ACCOUNT_TRADE_MODE_CONTEST: "contest",
            ACCOUNT_TRADE_MODE_REAL: "real",
        }.get(int(self.trade_mode), "unknown")
        return {
            "login": self.login,
            "name": self.name,
            "server": self.server,
            "company": self.company,
            "currency": self.currency,
            "trade_mode": "demo" if self.is_demo else "live",
            "trade_mode_code": int(self.trade_mode),
            "is_demo": bool(self.is_demo),
            "account_mode_label": mode_label,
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
    filling_mode: int = 3
    trade_exemode: int = 0
    contract_size: float = 100000.0

    def public(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "digits": self.digits,
            "point": self.point,
            "volume_min": self.volume_min,
            "volume_max": self.volume_max,
            "volume_step": self.volume_step,
            "stops_level": self.stops_level,
            "tick_size": self.tick_size,
            "tick_value": self.tick_value,
            "trade_mode": self.trade_mode,
            "trade_mode_label": {
                SYMBOL_TRADE_MODE_FULL: "full",
                SYMBOL_TRADE_MODE_LONGONLY: "long_only",
                SYMBOL_TRADE_MODE_SHORTONLY: "short_only",
                SYMBOL_TRADE_MODE_CLOSEONLY: "close_only",
            }.get(int(self.trade_mode), "disabled"),
            "filling_mode": int(self.filling_mode),
            "trade_exemode": int(self.trade_exemode),
            "contract_size": self.contract_size,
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
                cursor = connection.execute(
                    "INSERT INTO mt5_signals (signal_key, user_id, symbol, timeframe, "
                    "direction, candle_time, reason, indicators_json, mode, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(signal_key) DO NOTHING",
                    (
                        signal_key, int(user_id), symbol, timeframe, direction,
                        candle_time, reason, json.dumps(_json_safe(indicators), sort_keys=True),
                        mode, _timestamp(),
                    ),
                )
        except sqlite3.IntegrityError:
            return False
        except Exception as error:  # pragma: no cover - backend-specific unique errors
            if "unique" in str(error).lower() or "duplicate" in str(error).lower():
                return False
            raise
    return int(getattr(cursor, "rowcount", 1) or 0) != 0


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
    volume_override: float | None = None,
    price_override: float | None = None,
    status: str = "confirmed",
    db_path: Any = None,
    postgres: bool | None = None,
) -> bool:
    """Insert a broker-confirmed execution once per client_order_id (idempotent)."""
    volume = float(plan.volume if volume_override is None else volume_override)
    price = float(plan.entry_price if price_override is None else price_override)
    with connect(db_path, postgres=postgres) as connection:
        with connection:
            cursor = connection.execute(
                "INSERT INTO mt5_executions (user_id, client_order_id, mode, symbol, side, "
                "volume, price, sl, tp, order_ticket, deal_ticket, position_ticket, "
                "broker_login, broker_server, signal_key, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(client_order_id) DO NOTHING",
                (
                    int(user_id), plan.client_order_id, mode, plan.symbol, plan.side,
                    volume, price, plan.stop_loss, plan.take_profit,
                    int(order_ticket), int(deal_ticket),
                    int(position_ticket) if position_ticket else None,
                    int(broker_login), broker_server, plan.signal_key, str(status or "confirmed"),
                    _timestamp(),
                ),
            )
    return int(getattr(cursor, "rowcount", 1) or 0) != 0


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
    # MetaTrader5's AccountInfo names this field ``margin_free``; keep the
    # ``free_margin`` alias for broker adapters and test doubles.
    free_margin = _safe_float(getattr(info, "margin_free", None))
    if free_margin is None:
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
    if settings.mode == DEMO_MODE and (
        not account.is_demo or int(account.trade_mode) != ACCOUNT_TRADE_MODE_DEMO
    ):
        raise MT5TradingError(
            "demo_mode_requires_demo_account",
            "DEMO mode requires a verified broker DEMO account (ACCOUNT_TRADE_MODE_DEMO); "
            "REAL, CONTEST or unknown account modes are rejected.",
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


def _offset_from_tick(tick: Any) -> float:
    """Estimate broker server clock minus local UTC clock from a live tick.

    MT5 tick/bar/deal timestamps use the broker server clock (often UTC+2/+3).
    Rounding to 15s absorbs sampling latency while rejecting wild outliers.
    """
    tick_time = _safe_float(getattr(tick, "time", None)) or 0.0
    if tick_time <= 0:
        return 0.0
    raw = tick_time - time.time()
    # Broker servers of targeted demo brokers run at UTC or ahead by whole hours
    # (e.g. MetaQuotes-Demo UTC+2/+3). Round to 15s only when the tick is not
    # behind local UTC beyond the freshness window; a lagging tick must never
    # manufacture a negative clock offset that hides its own staleness.
    if raw < -MAX_TICK_AGE_SECONDS or raw > 15 * 3600:
        return 0.0
    if raw < 0:
        return 0.0
    return float(round(raw / 15.0) * 15.0)


def _observe_broker_offset(mt5: Any, symbol: str | None = None) -> float:
    """Sample a fresh broker-clock offset from a live tick; 0.0 if not usable."""
    candidates = [str(symbol).strip()] if symbol and str(symbol).strip() else []
    if "EURUSD" not in candidates:
        candidates.append("EURUSD")
    for candidate in candidates:
        try:
            tick = mt5.symbol_info_tick(candidate)
        except Exception:  # noqa: BLE001
            continue
        offset = _offset_from_tick(tick)
        if offset > 0:
            return offset
    return 0.0


def broker_time_offset_seconds(mt5: Any, symbol: str | None = None) -> float:
    """Broker server clock offset in seconds relative to local epoch seconds.

    The offset is cached because a demo broker's clock offset is stable for the
    session. A momentarily stale tick can otherwise report a bogus small offset
    (as the local clock catches up to a frozen tick time), which made completed
    candles look stale and surfaced as intermittent "stale_data" errors. A new
    sample is only adopted when the cache is empty or it is close to the cached
    value, so transient stale-tick readings are ignored.
    """
    now = time.time()
    cached = _broker_offset_cache
    if cached["value"] and (now - cached["updated_at"]) < BROKER_OFFSET_CACHE_TTL_SECONDS:
        return cached["value"]
    observed = _observe_broker_offset(mt5, symbol)
    if observed > 0:
        if not cached["value"] or abs(observed - cached["value"]) <= BROKER_OFFSET_ADOPT_MAX_DELTA_SECONDS:
            cached["value"] = observed
            cached["updated_at"] = now
            return observed
    return cached["value"] or 0.0


def check_symbol_side_allowed(spec: SymbolSpec, direction: str) -> None:
    mode = int(spec.trade_mode)
    if mode == SYMBOL_TRADE_MODE_CLOSEONLY:
        raise MT5TradingError(
            "symbol_close_only",
            f"{spec.symbol} is in CLOSE_ONLY mode; new positions cannot be opened.",
        )
    if mode == SYMBOL_TRADE_MODE_LONGONLY and direction != "buy":
        raise MT5TradingError(
            "symbol_long_only", f"{spec.symbol} is LONG_ONLY; sell orders are not allowed."
        )
    if mode == SYMBOL_TRADE_MODE_SHORTONLY and direction != "sell":
        raise MT5TradingError(
            "symbol_short_only", f"{spec.symbol} is SHORT_ONLY; buy orders are not allowed."
        )
    if mode not in (SYMBOL_TRADE_MODE_LONGONLY, SYMBOL_TRADE_MODE_SHORTONLY, SYMBOL_TRADE_MODE_FULL):
        raise MT5TradingError(
            "symbol_unavailable", f"Trading is not available for {spec.symbol} (trade mode {mode})."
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
    trade_mode = int(getattr(info, "trade_mode", SYMBOL_TRADE_MODE_DISABLED) or 0)
    if trade_mode not in (
        SYMBOL_TRADE_MODE_LONGONLY, SYMBOL_TRADE_MODE_SHORTONLY,
        SYMBOL_TRADE_MODE_CLOSEONLY, SYMBOL_TRADE_MODE_FULL,
    ):
        raise MT5TradingError("symbol_unavailable", f"Broker disabled trading for {cleaned}.")
    bid = _safe_float(getattr(tick, "bid", None))
    ask = _safe_float(getattr(tick, "ask", None))
    offset = _offset_from_tick(tick)
    tick_time = int(getattr(tick, "time", 0) or 0)
    if bid is None or ask is None or bid <= 0 or ask <= bid:
        raise MT5TradingError("invalid_price", f"Broker returned an invalid quote for {cleaned}.")
    tick_age = (_now_epoch() + offset) - tick_time
    if tick_time <= 0 or tick_age > MAX_TICK_AGE_SECONDS or tick_age < -MAX_TICK_AGE_SECONDS:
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
        filling_mode=int(getattr(info, "filling_mode", 0) or 0),
        trade_exemode=int(getattr(info, "trade_exemode", 0) or 0),
        contract_size=_safe_float(getattr(info, "trade_contract_size", None)) or 100000.0,
    )


def completed_candles(
    mt5: Any,
    symbol: str,
    interval: str,
    count: int = 120,
    *,
    server_offset: float | None = None,
) -> pd.DataFrame:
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
    offset = broker_time_offset_seconds(mt5, symbol) if server_offset is None else float(server_offset)
    now = _now_epoch() + offset
    step = seconds[interval]
    # Drop the currently forming candle; only completed candles drive signals.
    while len(frame) > 1 and now < int(frame.iloc[-1]["time"]) + step:
        frame = frame.iloc[:-1]
    if len(frame) < MIN_CANDLES:
        raise MT5TradingError("insufficient_data", f"Not enough completed candles for {symbol}.")
    # The last remaining bar is the most recently completed candle. Its open
    # time must fall within the previous two intervals on the server clock:
    # [step, 2*step + tolerance] accounts for both grid-aligned MT5 bars (where
    # the forming bar is present at index 0) and completed-bar-only feeds.
    last_open = int(frame.iloc[-1]["time"])
    age_of_open = int(now) - last_open
    if age_of_open < step - 60 or age_of_open > 2 * step + MAX_CANDLE_AGE_SECONDS:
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
    """Floor volume to the broker lot step; never round UP into excess risk."""
    step = spec.volume_step
    if step <= 0 or value <= 0:
        return 0.0
    rounded = math.floor(value / step + 1e-9) * step
    cap = min(spec.volume_max, step * 100000)
    rounded = min(rounded, cap)
    return round(rounded, 8) if rounded > 0 else 0.0


def _demo_risk_cap(settings: TradingSettings, account: BrokerAccount) -> float | None:
    """Return the fixed USD risk cap for DEMO orders, or None for LIVE mode.

    A non-USD DEMO account is fail-closed: without an FX conversion we cannot
    prove a $10 USD cap, so sizing refuses rather than silently bypassing it.
    """
    if settings.mode != DEMO_MODE:
        return None
    if str(account.currency or "USD").strip().upper() != "USD":
        raise MT5TradingError(
            "unsupported_risk_currency",
            "The $10 USD DEMO risk cap requires a USD broker account.",
        )
    return DEMO_MAX_RISK_USD


def _validate_risk_settings(settings: TradingSettings) -> None:
    if settings.emergency_stop:
        raise MT5TradingError("emergency_stop", "Emergency stop is active. No order placed.")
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


def _estimate_margin(
    mt5: Any,
    order_type: int,
    spec: SymbolSpec,
    volume: float,
    entry: float,
    *,
    value_per_lot_per_price: float,
    actual_stop: float,
) -> tuple[float, str]:
    if mt5 is not None and callable(getattr(mt5, "order_calc_margin", None)):
        try:
            raw = mt5.order_calc_margin(order_type, spec.symbol, float(volume), float(entry))
            margin = _safe_float(getattr(raw, "margin", raw)) if raw is not None else None
            if margin is not None and margin >= 0:
                return round(margin, 2), "order_calc_margin"
        except Exception:  # noqa: BLE001 - fall back to conservative stop-risk estimate
            pass
    fallback = volume * actual_stop * value_per_lot_per_price
    return round(fallback, 2), "stop_distance_estimate"


def _sized_risk(
    mt5: Any,
    order_type: int,
    spec: SymbolSpec,
    volume: float,
    entry: float,
    stop_loss: float,
    *,
    value_per_lot_per_price: float,
    actual_stop: float,
) -> tuple[float, str]:
    if mt5 is not None and callable(getattr(mt5, "order_calc_profit", None)):
        try:
            raw = mt5.order_calc_profit(order_type, spec.symbol, float(volume), float(entry), float(stop_loss))
            profit = _safe_float(getattr(raw, "profit", raw)) if raw is not None else None
            if profit is not None and abs(profit) > 0:
                return round(abs(profit), 2), "order_calc_profit"
        except Exception:  # noqa: BLE001
            pass
    return round(volume * actual_stop * value_per_lot_per_price, 2), "tick_value_estimate"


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
    mt5: Any = None,
    client_order_id: str | None = None,
) -> OrderPlan:
    """Validate every risk gate and size the order from verified broker data."""
    _validate_risk_settings(settings)
    if direction not in {"buy", "sell"}:
        raise MT5TradingError("invalid_signal", "Signal direction must be buy or sell.")
    check_symbol_side_allowed(spec, direction)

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

    # Fixed fractional risk on current equity, bounded by the fixed DEMO USD cap;
    # floor to lot step and never increase size after losses, to reach the broker
    # minimum lot, or to satisfy a larger configured risk percentage.
    risk_cap = _demo_risk_cap(settings, account)
    target_budget = account.equity * float(settings.risk_percent) / 100.0
    if risk_cap is not None:
        target_budget = min(target_budget, risk_cap)
    value_per_lot_per_price = spec.tick_value / spec.tick_size
    if value_per_lot_per_price <= 0:
        raise MT5TradingError("invalid_data", "Broker tick value or tick size is invalid.")
    raw_lots = target_budget / (actual_stop * value_per_lot_per_price)
    volume = _round_volume(min(raw_lots, float(settings.max_lot)), spec)
    tick_risk = volume * actual_stop * value_per_lot_per_price
    if risk_cap is not None and tick_risk > risk_cap + 1e-6:
        raise MT5TradingError(
            "risk_cap_exceeded",
            f"Estimated risk (${tick_risk:.2f}) exceeds the ${risk_cap:.2f} DEMO risk cap. No order prepared.",
            details={"estimated_risk": round(tick_risk, 2), "max_risk_usd": risk_cap},
        )
    if volume < spec.volume_min - 1e-9:
        min_volume_risk = spec.volume_min * actual_stop * value_per_lot_per_price
        if risk_cap is not None and min_volume_risk > risk_cap + 1e-6:
            raise MT5TradingError(
                "min_volume_exceeds_risk_cap",
                f"Broker minimum volume {spec.volume_min} lots would risk ${min_volume_risk:.2f} "
                f"at this stop distance, exceeding the ${risk_cap:.2f} DEMO risk cap. "
                "No order prepared; the cap cannot be bypassed by increasing lot size.",
                details={
                    "volume_min": spec.volume_min,
                    "min_volume_risk": round(min_volume_risk, 2),
                    "max_risk_usd": risk_cap,
                },
            )
        raise MT5TradingError(
            "position_too_small",
            f"Calculated lot size ({volume:.4f}) is below broker minimum {spec.volume_min}.",
        )
    order_type = int(
        getattr(mt5, "ORDER_TYPE_BUY" if buy else "ORDER_TYPE_SELL",
                ORDER_TYPE_BUY if buy else ORDER_TYPE_SELL)
    ) if mt5 is not None else (ORDER_TYPE_BUY if buy else ORDER_TYPE_SELL)
    estimated_margin, _margin_source = _estimate_margin(
        mt5, order_type, spec, volume, entry,
        value_per_lot_per_price=value_per_lot_per_price, actual_stop=actual_stop,
    )
    if estimated_margin > account.free_margin:
        raise MT5TradingError("insufficient_margin", "Sized position exceeds verified free margin.")
    sized_risk, _risk_source = _sized_risk(
        mt5, order_type, spec, volume, entry, stop_loss,
        value_per_lot_per_price=value_per_lot_per_price, actual_stop=actual_stop,
    )
    if risk_cap is not None and sized_risk > risk_cap + 1e-6:
        raise MT5TradingError(
            "risk_cap_exceeded",
            f"Broker-calculated risk (${sized_risk:.2f}) exceeds the ${risk_cap:.2f} DEMO risk cap. No order prepared.",
            details={"estimated_risk": sized_risk, "max_risk_usd": risk_cap},
        )
    kwargs: dict[str, Any] = {}
    if client_order_id is not None:
        kwargs["client_order_id"] = str(client_order_id)
    return OrderPlan(
        symbol=spec.symbol, side=direction, volume=volume, entry_price=entry,
        stop_loss=stop_loss, take_profit=take_profit, risk_amount=sized_risk,
        reason=reason, signal_key=signal_key, **kwargs,
    )


def select_filling_mode(mt5: Any, spec: SymbolSpec) -> int:
    """Choose ORDER_FILLING_* supported by the symbol's filling_mode bitmask.

    Symbol filling_mode: bit 0 (1) = FOK, bit 1 (2) = IOC. Hardcoding IOC on
    FOK-only symbols (e.g. EURUSD on MetaQuotes-Demo) causes retcode 10030.
    """
    fm = int(getattr(spec, "filling_mode", 0) or 0)
    if fm & 1:
        return int(getattr(mt5, "ORDER_FILLING_FOK", ORDER_FILLING_FOK))
    if fm & 2:
        return int(getattr(mt5, "ORDER_FILLING_IOC", ORDER_FILLING_IOC))
    return int(getattr(mt5, "ORDER_FILLING_RETURN", ORDER_FILLING_RETURN))


def terminal_algo_trading_allowed(mt5: Any) -> bool | None:
    """Terminal-level Auto/Algo Trading toggle (None when bridge cannot report it)."""
    getter = getattr(mt5, "terminal_info", None)
    if not callable(getter):
        return None
    try:
        info = getter()
    except Exception:  # noqa: BLE001
        return None
    if info is None:
        return None
    value = getattr(info, "trade_allowed", None)
    return None if value is None else bool(value)


def _compact_position(position: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(position, dict):
        return None
    return _json_safe({
        "ticket": int(position.get("ticket") or position.get("id") or 0),
        "identifier": int(position.get("identifier") or 0) or None,
        "symbol": str(position.get("symbol") or ""),
        "type": int(position.get("type") or 0) if position.get("type") is not None else None,
        "volume": _safe_float(position.get("volume")) or 0.0,
        "price_open": _safe_float(position.get("price_open")) or 0.0,
        "price_current": _safe_float(position.get("price_current")) or 0.0,
        "sl": _safe_float(position.get("sl")) or 0.0,
        "tp": _safe_float(position.get("tp")) or 0.0,
        "profit": _safe_float(position.get("profit")) or 0.0,
        "swap": _safe_float(position.get("swap")) or 0.0,
        "magic": int(position.get("magic") or 0),
        "time": int(position.get("time") or 0),
    })


def _plan_val(plan: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(plan, dict) and plan.get(name) is not None:
            return plan.get(name)
        if not isinstance(plan, dict) and hasattr(plan, name):
            value = getattr(plan, name)
            if value is not None:
                return value
    return default


def _order_plan_from_mapping(data: dict[str, Any]) -> OrderPlan:
    volume = float(_plan_val(data, "volume", default=0.0) or 0.0)
    entry = float(_plan_val(data, "entry_price", "price", default=0.0) or 0.0)
    sl = float(_plan_val(data, "stop_loss", "sl", default=0.0) or 0.0)
    tp = float(_plan_val(data, "take_profit", "tp", default=0.0) or 0.0)
    cid = str(_plan_val(data, "client_order_id", default="") or "")
    kwargs = {"client_order_id": cid} if cid else {}
    return OrderPlan(
        symbol=str(_plan_val(data, "symbol", default="") or ""),
        side=str(_plan_val(data, "side", default="") or ""),
        volume=volume,
        entry_price=entry,
        stop_loss=sl,
        take_profit=tp,
        risk_amount=float(_plan_val(data, "risk_amount", default=0.0) or 0.0),
        reason=str(_plan_val(data, "reason", default="") or ""),
        signal_key=str(_plan_val(data, "signal_key", default="") or ""),
        **kwargs,
    )


def reconcile_order(
    mt5: Any,
    *,
    client_order_id: str,
    plan: Any,
    account: BrokerAccount,
    settings: TradingSettings,
    order_ticket: int | None = None,
    deal_ticket: int | None = None,
    position_ticket: int | None = None,
) -> dict[str, Any]:
    """Read-only reconciliation of broker deals, orders and open positions.

    Matches by ``client_order_id`` comment, broker order/deal/position tickets,
    symbol and magic. Never sends, modifies or closes any order.
    """
    cid = str(client_order_id or _plan_val(plan, "client_order_id", default="") or "")
    symbol = str(_plan_val(plan, "symbol", default="") or "")
    magic = int(getattr(settings, "magic", 0) or 0)
    plan_vol = float(_plan_val(plan, "volume", default=0.0) or 0.0)
    want_sl = _safe_float(_plan_val(plan, "stop_loss", "sl"))
    want_tp = _safe_float(_plan_val(plan, "take_profit", "tp"))
    now = _now_epoch()
    errors: list[str] = []

    try:
        raw_deals = broker_deals(mt5, start_epoch=now - 7 * 86400, end_epoch=now + 2 * 86400)
    except Exception:  # noqa: BLE001 - reconciliation must not crash on read errors
        raw_deals = []
        errors.append("deals_unavailable")

    matching: list[dict[str, Any]] = []
    for deal in raw_deals:
        entry = int(deal.get("entry") if deal.get("entry") is not None else 0)
        if entry not in (DEAL_ENTRY_IN, DEAL_ENTRY_INOUT):
            continue
        if int(deal.get("magic") or 0) != magic:
            continue
        if symbol and str(deal.get("symbol") or "") != symbol:
            continue
        comment = str(deal.get("comment") or "")
        deal_order = int(deal.get("order") or 0)
        deal_ticket_val = int(deal.get("ticket") or 0)
        by_cid = bool(cid) and cid in comment
        by_order = bool(order_ticket) and int(order_ticket) > 0 and deal_order == int(order_ticket)
        by_deal = bool(deal_ticket) and int(deal_ticket) > 0 and deal_ticket_val == int(deal_ticket)
        if by_cid or by_order or by_deal:
            matching.append(deal)

    matching.sort(key=lambda d: (int(d.get("time") or 0), int(d.get("ticket") or 0)))
    filled_volume = round(sum(float(d.get("volume") or 0.0) for d in matching), 8)
    total_cost = sum(float(d.get("volume") or 0.0) * float(d.get("price") or 0.0) for d in matching)
    actual_price = round(total_cost / filled_volume, 8) if filled_volume > 0 else 0.0

    order_tickets = sorted({int(d.get("order") or 0) for d in matching if int(d.get("order") or 0) > 0})
    deal_tickets = [int(d.get("ticket") or 0) for d in matching if int(d.get("ticket") or 0) > 0]
    position_ids = [int(d.get("position_id") or 0) for d in matching if int(d.get("position_id") or 0) > 0]
    resolved_order = int(order_ticket or 0) or (order_tickets[0] if order_tickets else 0)
    resolved_deal = max(deal_tickets) if deal_tickets else int(deal_ticket or 0)
    resolved_position = int(position_ticket or 0) or (position_ids[0] if position_ids else None)

    try:
        raw_positions = broker_positions(mt5)
    except Exception:  # noqa: BLE001
        raw_positions = []
        errors.append("positions_unavailable")

    own_positions = [p for p in raw_positions if int(p.get("magic") or 0) == magic]
    matched_position: dict[str, Any] | None = None
    if resolved_position:
        for pos in raw_positions:
            if int(pos.get("ticket") or pos.get("id") or 0) == int(resolved_position):
                matched_position = pos
                break
    if matched_position is None and symbol:
        for pos in own_positions:
            if str(pos.get("symbol")) == symbol:
                matched_position = pos
                break

    position_snapshot = _compact_position(matched_position)
    position_open = position_snapshot is not None and float(position_snapshot.get("volume") or 0) > 0
    position_sl = float(position_snapshot["sl"]) if position_snapshot else None
    position_tp = float(position_snapshot["tp"]) if position_snapshot else None
    sl_tp_verified = False
    if position_open and want_sl and want_tp and position_sl is not None and position_tp is not None:
        try:
            spec_for_tol = read_symbol(mt5, symbol)
            tolerance = max(2 * spec_for_tol.tick_size, 10 * spec_for_tol.point)
        except Exception:  # noqa: BLE001
            tolerance = max(abs(want_sl) * 1e-5, 1e-5)
        sl_tp_verified = (
            position_sl > 0 and position_tp > 0
            and abs(position_sl - want_sl) <= tolerance
            and abs(position_tp - want_tp) <= tolerance
        )

    pending_order = False
    orders_get = getattr(mt5, "orders_get", None)
    if callable(orders_get):
        try:
            open_orders = orders_get() or []
            for item in open_orders:
                row = item._asdict() if hasattr(item, "_asdict") else dict(item)
                comment = str(row.get("comment") or "")
                row_ticket = int(row.get("ticket") or 0)
                if (cid and cid in comment) or (resolved_order > 0 and row_ticket == resolved_order):
                    pending_order = True
                    break
        except Exception:  # noqa: BLE001
            pass

    if filled_volume > 0 and filled_volume >= plan_vol - 1e-8:
        status = "executed"
    elif filled_volume > 0:
        status = "partial"
    elif pending_order:
        status = "pending"
    else:
        status = "reconciled_not_found"

    confirmed = bool(filled_volume > 0 and resolved_deal > 0 and resolved_order > 0)
    compact_deals = [
        _json_safe({
            "ticket": int(d.get("ticket") or 0),
            "order": int(d.get("order") or 0),
            "position_id": int(d.get("position_id") or 0),
            "volume": _safe_float(d.get("volume")) or 0.0,
            "price": _safe_float(d.get("price")) or 0.0,
            "time": int(d.get("time") or 0),
            "entry": int(d.get("entry") or 0),
            "profit": _safe_float(d.get("profit")) or 0.0,
            "commission": _safe_float(d.get("commission")) or 0.0,
        })
        for d in matching[:20]
    ]
    return _json_safe({
        "status": status,
        "client_order_id": cid,
        "confirmed": confirmed,
        "order_ticket": resolved_order,
        "deal_ticket": resolved_deal,
        "position_ticket": int(resolved_position) if resolved_position else None,
        "filled_volume": filled_volume,
        "actual_price": actual_price,
        "broker_price": actual_price,
        "broker_login": int(account.login),
        "broker_server": str(account.server),
        "sl_tp_verified": sl_tp_verified,
        "position_open": position_open,
        "position_volume": float(position_snapshot["volume"]) if position_snapshot else 0.0,
        "position_sl": position_sl,
        "position_tp": position_tp,
        "position_profit": (
            (position_snapshot.get("profit") or 0.0) + (position_snapshot.get("swap") or 0.0)
            if position_snapshot else 0.0
        ),
        "position": position_snapshot,
        "open_positions": [_compact_position(p) for p in own_positions[:20]],
        "pending_order_open": pending_order,
        "deals": compact_deals,
        "deals_count": len(matching),
        "errors": errors,
    })


def _confirmation_from_recon(recon: dict[str, Any], *, plan_volume: float, retcode: int | None = None, comment: str = "", extra: dict[str, Any] | None = None) -> dict[str, Any]:
    filled = float(recon.get("filled_volume") or 0.0)
    partial = bool(filled > 0 and (filled < plan_volume - 1e-8 or retcode == TRADE_RETCODE_DONE_PARTIAL))
    price = float(recon.get("actual_price") or recon.get("broker_price") or 0.0)
    result = {
        "confirmed": bool(recon.get("confirmed")) and filled > 0,
        "order_ticket": int(recon.get("order_ticket") or 0),
        "deal_ticket": int(recon.get("deal_ticket") or 0),
        "position_ticket": recon.get("position_ticket"),
        "broker_price": price,
        "broker_login": int(recon.get("broker_login") or 0),
        "broker_server": str(recon.get("broker_server") or ""),
        "sl_tp_verified": bool(recon.get("sl_tp_verified")),
        "filled_volume": filled,
        "partial": partial,
        "status": "partial" if partial else "executed",
        "retcode": int(retcode) if retcode is not None else None,
        "comment": str(comment or "")[:160],
    }
    if extra:
        result.update(extra)
    return result


def _poll_reconciliation(
    mt5: Any,
    *,
    client_order_id: str,
    plan: OrderPlan,
    account: BrokerAccount,
    settings: TradingSettings,
    order_ticket: int | None = None,
    deal_ticket: int | None = None,
    position_ticket: int | None = None,
    timeout_seconds: float = 2.5,
    step_seconds: float = 0.25,
    require_deal: bool = True,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    while True:
        recon = reconcile_order(
            mt5, client_order_id=client_order_id, plan=plan, account=account,
            settings=settings, order_ticket=order_ticket, deal_ticket=deal_ticket,
            position_ticket=position_ticket,
        )
        found = float(recon.get("filled_volume") or 0.0) > 0
        if (found if require_deal else recon.get("status") != "reconciled_not_found"):
            return recon
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return recon
        time.sleep(min(max(0.0, step_seconds), remaining))


def send_broker_order(
    mt5: Any,
    *,
    plan: OrderPlan,
    account: BrokerAccount,
    settings: TradingSettings,
    spec: SymbolSpec | None = None,
) -> dict[str, Any]:
    """Send exactly one order and require broker-side deal/position confirmation.

    Never retries ``order_send``: timeouts, connection loss, exceptions and
    ``PLACED`` without an immediate deal are reconciled read-only against MT5
    trade history before any outcome is reported.
    """
    ensure_connected(mt5)
    if settings.mode != DEMO_MODE or not account.is_demo or int(account.trade_mode) != ACCOUNT_TRADE_MODE_DEMO:
        raise MT5TradingError(
            "demo_mode_requires_demo_account",
            "Only a verified DEMO broker account is permitted for confirmed preview orders.",
        )
    algo_allowed = terminal_algo_trading_allowed(mt5)
    if algo_allowed is False:
        raise MT5TradingError(
            "algo_trading_disabled",
            "Algo Trading (AutoTrading) is disabled in the MT5 terminal toolbar. "
            "Enable Algo Trading in MetaTrader 5, then confirm again.",
        )
    fresh_spec = spec if spec is not None else read_symbol(mt5, plan.symbol)
    price = float(fresh_spec.ask if plan.side == "buy" else fresh_spec.bid)
    order_type = int(mt5.ORDER_TYPE_BUY if plan.side == "buy" else mt5.ORDER_TYPE_SELL)
    filling = select_filling_mode(mt5, fresh_spec)
    request = {
        "action": int(getattr(mt5, "TRADE_ACTION_DEAL", TRADE_ACTION_DEAL)),
        "symbol": plan.symbol,
        "volume": float(plan.volume),
        "type": order_type,
        "price": price,
        "sl": float(plan.stop_loss),
        "tp": float(plan.take_profit),
        "deviation": int(getattr(mt5, "MAX_DEVIATION", 20)),
        "magic": int(settings.magic),
        "comment": str(plan.client_order_id)[:31],
        "type_time": int(getattr(mt5, "ORDER_TIME_GTC", ORDER_TIME_GTC)),
        "type_filling": int(filling),
    }

    # ---- Everything below this line may reach the broker. Never resend. ----
    send_exception = False
    try:
        result = mt5.order_send(request)
    except Exception:  # noqa: BLE001 - outcome unknown; reconcile first
        result = None
        send_exception = True

    retcode = int(getattr(result, "retcode", -1) if result is not None else -1) if result is not None else -1
    comment = str(getattr(result, "comment", "") or "")[:160] if result is not None else "order_send raised an exception"
    res_order = int(getattr(result, "order", 0) or 0) if result is not None else 0
    res_deal = int(getattr(result, "deal", 0) or 0) if result is not None else 0
    res_position = (int(getattr(result, "position", 0) or 0) or None) if result is not None else None

    done_retcodes = {
        int(getattr(mt5, "TRADE_RETCODE_DONE", TRADE_RETCODE_DONE)),
        int(getattr(mt5, "TRADE_RETCODE_PLACED", TRADE_RETCODE_PLACED)),
        int(getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", TRADE_RETCODE_DONE_PARTIAL)),
    }
    uncertain_retcodes = {
        int(getattr(mt5, "TRADE_RETCODE_CONNECTION", TRADE_RETCODE_CONNECTION)),
        int(getattr(mt5, "TRADE_RETCODE_TIMEOUT", TRADE_RETCODE_TIMEOUT)),
        -1,
    }

    if not send_exception and result is not None and retcode not in done_retcodes and retcode not in uncertain_retcodes:
        # Definitive broker rejection; confirm no matching fill exists before returning.
        recon = reconcile_order(
            mt5, client_order_id=plan.client_order_id, plan=plan, account=account,
            settings=settings, order_ticket=res_order, deal_ticket=res_deal, position_ticket=res_position,
        )
        if float(recon.get("filled_volume") or 0.0) > 0:
            return _confirmation_from_recon(
                recon, plan_volume=plan.volume, retcode=retcode, comment=comment,
                extra={"reconciled": True, "retcode_meaning": "non_done_but_deal_found"},
            )
        raise MT5TradingError(
            "order_rejected",
            f"Broker rejected the order: {comment or 'no reason given'} (retcode {retcode}).",
            details=_json_safe({"retcode": retcode, "comment": comment, "reconciliation": recon}),
        )

    # DONE, DONE_PARTIAL, PLACED, or uncertain transport/timeout result: reconcile.
    recon = _poll_reconciliation(
        mt5, client_order_id=plan.client_order_id, plan=plan, account=account, settings=settings,
        order_ticket=res_order, deal_ticket=res_deal, position_ticket=res_position,
        timeout_seconds=2.5, step_seconds=0.25,
    )
    filled = float(recon.get("filled_volume") or 0.0)
    if filled > 0 and filled <= plan.volume + 1e-8 and recon.get("confirmed"):
        return _confirmation_from_recon(
            recon, plan_volume=plan.volume, retcode=retcode, comment=comment,
            extra={
                "reconciled": bool(send_exception or retcode in uncertain_retcodes or retcode == TRADE_RETCODE_PLACED),
                "filling_mode_used": filling,
            },
        )

    details = _json_safe({
        "retcode": retcode,
        "comment": comment,
        "reconciliation": recon,
        "client_order_id": plan.client_order_id,
    })
    if send_exception or retcode in uncertain_retcodes:
        raise MT5TradingError(
            "uncertain_order",
            "Order submission outcome is uncertain (transport error/timeout). Reconciling with MT5 is required; the order was not resent.",
            details=details,
        )
    raise MT5TradingError(
        "unconfirmed_order",
        "Broker accepted/placed the request but no matching executed deal is confirmed yet. Reconciliation required; never resent automatically.",
        details=details,
    )


def daily_realized_pnl(mt5: Any, *, magic: int, account: BrokerAccount) -> float:
    """Realized P/L from broker deals since UTC midnight, never invented."""
    midnight = int(datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    deals = broker_deals(mt5, start_epoch=midnight - 3 * 3600, end_epoch=_now_epoch() + 4 * 3600)
    total = 0.0
    for deal in deals:
        if int(deal.get("magic") or 0) != int(magic):
            continue
        deal_time = int(deal.get("time") or 0)
        if deal_time and deal_time < midnight - 3 * 3600:
            continue
        entry = int(deal.get("entry") if deal.get("entry") is not None else -1)
        profit = float(deal.get("profit") or 0.0)
        swap = float(deal.get("swap") or 0.0)
        commission = float(deal.get("commission") or 0.0)
        if entry in {DEAL_ENTRY_OUT, DEAL_ENTRY_INOUT}:
            total += profit + swap + commission
        elif entry == DEAL_ENTRY_IN:
            # Opening commissions are real realized costs on the account.
            total += commission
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


def evaluate_order_preview(mt5=None, *, settings, runtime, existing_signal_keys=None, candidates=None, client_order_id=None, symbol=None, timeframe=None):
    """Read-only preview evaluation (no order send).

    Scans the configured symbol/timeframe (or a symbol/timeframe scan) for a
    strategy signal, sizes one order plan from verified broker data and runs
    ``order_check`` only. Never calls ``order_send``.
    """
    from app.services import mt5_strategy  # lazy import (avoids circular import)

    base = settings.to_dict() if isinstance(settings, TradingSettings) else dict(settings or {})
    demo_settings = TradingSettings(**{
        **base,
        "mode": DEMO_MODE,
        "live_authorized": False,
        "auto_enabled": False,
    })
    if demo_settings.emergency_stop:
        return {
            "status": "blocked",
            "reason": "emergency_stop",
            "code": "emergency_stop",
            "detail": "Emergency stop is active. No preview prepared.",
        }
    if mt5 is None:
        raise MT5TradingError("terminal_unavailable", "A MetaTrader 5 bridge is required for preview evaluation.")
    account = read_account(mt5)
    verify_mode(account, demo_settings)
    # Hard account/risk gates first so blocked previews report the exact cause.
    _validate_risk_settings(demo_settings)
    runtime_checked = TradingRuntime(**vars(runtime))
    try:
        realized = daily_realized_pnl(mt5, magic=demo_settings.magic, account=account)
        runtime_checked.day_realized_loss = max(
            float(runtime_checked.day_realized_loss or 0.0), -float(realized)
        )
    except Exception:  # noqa: BLE001 - history is advisory; stored runtime still gates
        pass
    positions = broker_positions(mt5, magic=demo_settings.magic)
    own_positions = [
        p for p in positions if int(p.get("magic") or 0) == int(demo_settings.magic)
    ]
    if len(own_positions) >= int(demo_settings.max_open_positions):
        return {
            "status": "blocked", "reason": "max_open_positions",
            "code": "max_open_positions",
            "detail": "Maximum open positions reached. No order preview prepared.",
            "account": account.public(),
        }
    day = _utc_day()
    if runtime_checked.day_key != day or runtime_checked.day_start_equity is None:
        runtime_checked.day_key = day
        runtime_checked.day_start_equity = account.equity
        runtime_checked.day_realized_loss = 0.0
    daily_limit = account.equity * float(demo_settings.max_daily_loss_percent) / 100.0
    if float(runtime_checked.day_realized_loss or 0.0) >= daily_limit:
        return {
            "status": "blocked", "reason": "daily_loss_limit",
            "code": "daily_loss_limit",
            "detail": "Daily loss limit reached. No order preview prepared.",
            "account": account.public(),
        }
    if runtime_checked.peak_equity is None or account.equity > runtime_checked.peak_equity:
        runtime_checked.peak_equity = account.equity
    drawdown = (
        (runtime_checked.peak_equity - account.equity) / runtime_checked.peak_equity * 100.0
        if runtime_checked.peak_equity and runtime_checked.peak_equity > 0 else 0.0
    )
    if drawdown >= float(demo_settings.max_drawdown_percent):
        return {
            "status": "blocked", "reason": "max_drawdown",
            "code": "max_drawdown",
            "detail": "Maximum drawdown reached. No order preview prepared.",
            "account": account.public(),
        }
    if account.free_margin <= 0:
        return {
            "status": "blocked", "reason": "insufficient_margin",
            "code": "insufficient_margin",
            "detail": "Broker reported no free margin.",
            "account": account.public(),
        }
    open_symbols = {str(p.get("symbol") or "") for p in own_positions}
    if candidates is not None:
        pairs = [(str(c.get("symbol") or ""), str(c.get("timeframe") or "")) for c in candidates]
    elif symbol:
        tfs = [timeframe] if timeframe else ["15m", "5m", "30m", "1h"]
        pairs = [(str(symbol), tf) for tf in tfs]
    else:
        scan_symbols = ["XAUUSD", "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD"]
        tfs = ["15m", "5m", "1h"]
        pairs = [(s, tf) for s in scan_symbols for tf in tfs][:24]
    existing = set(existing_signal_keys or [])
    diagnostics: list[dict[str, Any]] = []
    last_error: MT5TradingError | None = None

    for sym, tf in pairs:
        if not sym:
            continue
        # During a symbol scan, skip instruments with our own open position;
        # for an explicit symbol request, let build_order_plan report the exact
        # duplicate_order blocker instead of a misleading no_signal.
        if sym in open_symbols and not symbol:
            continue
        try:
            spec = read_symbol(mt5, sym)
            offset = broker_time_offset_seconds(mt5, sym)
            frame = completed_candles(mt5, sym, tf, server_offset=offset)
            signal = mt5_strategy.generate_signal(
                frame, symbol=sym, timeframe=tf, mode=DEMO_MODE, settings=demo_settings,
            )
            if signal is None:
                continue
            signal_key = str(signal["signal_key"])
            if signal_key in existing:
                continue
            runtime_copy = TradingRuntime(**vars(runtime_checked))
            plan = build_order_plan(
                direction=signal["direction"], spec=spec, account=account,
                settings=demo_settings, reason=signal["reason"], signal_key=signal_key,
                atr=float(signal["indicators"]["atr"]), positions=positions,
                runtime=runtime_copy, mt5=mt5, client_order_id=client_order_id,
            )
            # order_check only; never order_send.
            order_type = int(getattr(mt5, "ORDER_TYPE_BUY", ORDER_TYPE_BUY) if plan.side == "buy" else getattr(mt5, "ORDER_TYPE_SELL", ORDER_TYPE_SELL))
            filling = select_filling_mode(mt5, spec)
            request = {
                "action": int(getattr(mt5, "TRADE_ACTION_DEAL", TRADE_ACTION_DEAL)),
                "symbol": plan.symbol,
                "volume": float(plan.volume),
                "type": order_type,
                "price": float(spec.ask if plan.side == "buy" else spec.bid),
                "sl": float(plan.stop_loss),
                "tp": float(plan.take_profit),
                "deviation": int(getattr(mt5, "MAX_DEVIATION", 20)),
                "magic": int(demo_settings.magic),
                "comment": str(plan.client_order_id)[:31],
                "type_time": int(getattr(mt5, "ORDER_TIME_GTC", ORDER_TIME_GTC)),
                "type_filling": int(filling),
            }
            order_check_info: dict[str, Any] = {"available": False}
            checker = getattr(mt5, "order_check", None)
            if callable(checker):
                try:
                    checked = checker(request)
                except Exception:  # noqa: BLE001
                    checked = None
                if checked is not None:
                    retcode = int(getattr(checked, "retcode", 0) or 0)
                    order_check_info = {
                        "available": True,
                        "retcode": retcode,
                        "comment": str(getattr(checked, "comment", "") or "")[:80],
                    }
                    done_rc = {0, int(getattr(mt5, "TRADE_RETCODE_DONE", TRADE_RETCODE_DONE))}
                    if retcode not in done_rc:
                        return {
                            "status": "blocked",
                            "reason": "order_check_failed",
                            "code": "order_check_failed",
                            "detail": "order_check rejected the preview request.",
                            "order_check": order_check_info,
                        }
            algo_allowed = terminal_algo_trading_allowed(mt5)
            algo_warning = ""
            if algo_allowed is False:
                algo_warning = (
                    "Algo Trading (AutoTrading) is disabled in the MT5 terminal toolbar. "
                    "Orders will be rejected unless the operator enables Algo Trading."
                )
            value_per_lot_per_price = spec.tick_value / spec.tick_size
            margin_estimate, margin_source = _estimate_margin(
                mt5, order_type, spec, plan.volume, plan.entry_price,
                value_per_lot_per_price=value_per_lot_per_price,
                actual_stop=abs(plan.entry_price - plan.stop_loss),
            )
            bar_time = int(frame.iloc[-1]["time"]) if len(frame) else 0
            candle_close_time_utc = (
                datetime.fromtimestamp(bar_time - int(offset), tz=timezone.utc).isoformat()
                if bar_time > 0 else ""
            )
            return _json_safe({
                "status": "previewed",
                "mode": DEMO_MODE,
                "symbol": plan.symbol,
                "side": plan.side,
                "direction": plan.side,
                "timeframe": tf,
                "entry_type": "market",
                "entry_price": plan.entry_price,
                "bid": spec.bid,
                "ask": spec.ask,
                "volume": plan.volume,
                "stop_loss": plan.stop_loss,
                "take_profit": plan.take_profit,
                "risk_amount": plan.risk_amount,
                "estimated_risk": plan.risk_amount,
                "target_risk_budget": min(
                    account.equity * float(demo_settings.risk_percent) / 100.0,
                    DEMO_MAX_RISK_USD,
                ),
                "risk_cap_usd": DEMO_MAX_RISK_USD,
                "risk_cap_applied": True,
                "risk_currency": account.currency,
                "atr": float(signal["indicators"]["atr"]),
                "margin_estimate": margin_estimate,
                "margin_estimate_source": margin_source,
                "min_rr": float(demo_settings.min_rr),
                "reason": signal["reason"],
                "signal": signal,
                "indicators": signal["indicators"],
                "signal_key": signal_key,
                "candle_time": signal["candle_time"],
                "candle_close_time_utc": candle_close_time_utc,
                "broker_time_offset_seconds": float(offset),
                "magic": int(demo_settings.magic),
                "account": account.public(),
                "symbol_spec": spec.public(),
                "open_positions": positions,
                "positions_count": len(positions),
                "algo_trading_enabled": algo_allowed,
                "algo_trading_warning": algo_warning,
                "order_check": order_check_info,
                "broker_login": int(account.login),
                "broker_server": str(account.server),
                "account_trade_mode_code": int(account.trade_mode),
                "mode_label": "demo",
                "client_order_id": plan.client_order_id,
            })
        except MT5TradingError as error:
            if len(diagnostics) < 20:
                diagnostics.append({"symbol": sym, "timeframe": tf, "reason": error.code})
            last_error = error
            continue
    if last_error is not None:
        blocked: dict[str, Any] = {
            "status": "blocked",
            "reason": last_error.code,
            "code": last_error.code,
            "detail": last_error.message,
            "diagnostics": diagnostics[:20],
        }
        if last_error.code in {"min_volume_exceeds_risk_cap", "risk_cap_exceeded", "unsupported_risk_currency"}:
            blocked["risk_cap_usd"] = DEMO_MAX_RISK_USD
            if last_error.details:
                blocked["details"] = _json_safe(last_error.details)
        return blocked
    return {
        "status": "blocked",
        "reason": "no_signal",
        "code": "no_signal",
        "detail": "No candidate symbol/timeframe combination met the strategy entry conditions.",
        "diagnostics": diagnostics[:20],
    }


PRE_SEND_ERROR_CODES = frozenset({
    "algo_trading_disabled", "stale_price", "invalid_price", "invalid_symbol",
    "symbol_unavailable", "symbol_unverified", "symbol_close_only",
    "symbol_long_only", "symbol_short_only", "trading_disabled",
    "account_mismatch", "demo_mode_requires_demo_account", "account_unverified",
    "not_logged_in", "terminal_unavailable", "package_missing", "risk_invalid",
    "min_volume_exceeds_risk_cap", "risk_cap_exceeded", "unsupported_risk_currency",
    "emergency_stop", "confirmation_required", "preview_expired",
})


def _demo_settings_from_mapping(data: Any) -> TradingSettings:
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


def execute_confirmed_order(mt5=None, *, payload: dict[str, Any]) -> dict[str, Any]:
    """Send exactly one explicit-confirmation DEMO order and require broker proof."""
    if not isinstance(payload, dict):
        raise MT5TradingError("confirmation_required", "A confirmed preview payload is required.")
    if payload.get("confirmed") is not True or payload.get("confirmation_phrase_verified") is not True:
        raise MT5TradingError(
            "confirmation_required",
            "Orders require explicit dashboard confirmation of a prepared DEMO preview.",
        )
    if str(payload.get("mode") or "") != DEMO_MODE:
        raise MT5TradingError("confirmation_required", "Only a confirmed DEMO preview may be executed.")
    expires = _parse_iso_epoch(payload.get("expires_at"))
    if expires is None or expires <= time.time():
        raise MT5TradingError("preview_expired", "The confirmed preview has expired. Prepare a new preview.")
    plan_d = dict(payload.get("plan") or {})
    signal_d = dict(payload.get("signal") or {})
    cid = str(plan_d.get("client_order_id") or payload.get("client_order_id") or "").strip()
    if not cid:
        raise MT5TradingError("confirmation_required", "A persistent client order ID is required.")
    settings = _demo_settings_from_mapping(payload.get("settings"))
    if settings.emergency_stop:
        raise MT5TradingError("emergency_stop", "Emergency stop is active. No order placed.")
    if mt5 is None:
        raise MT5TradingError("terminal_unavailable", "A MetaTrader 5 bridge is required for execution.")
    account = read_account(mt5)
    verify_mode(account, settings)
    symbol = str(plan_d.get("symbol") or signal_d.get("symbol") or "").strip()
    side = str(plan_d.get("side") or "").strip()
    if not symbol or side not in {"buy", "sell"}:
        raise MT5TradingError("confirmation_required", "The confirmed preview is missing symbol or side.")
    try:
        plan_price = float(plan_d.get("entry_price", plan_d.get("price", 0.0)) or 0.0)
        sl = float(plan_d.get("stop_loss", plan_d.get("sl", 0.0)) or 0.0)
        tp = float(plan_d.get("take_profit", plan_d.get("tp", 0.0)) or 0.0)
        preview_volume = float(plan_d.get("volume", 0.0) or 0.0)
    except (TypeError, ValueError) as error:
        raise MT5TradingError("confirmation_required", "The confirmed preview has invalid numeric fields.") from error
    if min(plan_price, sl, tp, preview_volume) <= 0:
        raise MT5TradingError("confirmation_required", "The confirmed preview has incomplete price or volume fields.")

    # Verify the live quote and confirmed SL/TP before touching the broker.
    spec = read_symbol(mt5, symbol)
    fresh_entry = spec.ask if side == "buy" else spec.bid
    stop_distance = abs(plan_price - sl)
    tolerance = max(0.25 * stop_distance, 0.001 * plan_price)
    min_stop = int(spec.stops_level) * spec.point
    valid_stops = (
        (sl < fresh_entry - min_stop and tp > fresh_entry + min_stop)
        if side == "buy" else
        (sl > fresh_entry + min_stop and tp < fresh_entry - min_stop)
    )
    if abs(fresh_entry - plan_price) > tolerance or not valid_stops:
        return _json_safe({
            "status": "aborted_price_moved",
            "reason": "price_moved",
            "detail": "Broker quote moved beyond the confirmed preview tolerance; no order sent. Prepare a new preview.",
            "confirmed": False,
            "broker_confirmed": False,
            "signal": signal_d,
            "account": account.public(),
            "mode": DEMO_MODE,
        })

    # Re-run hard risk gates on fresh own positions; never resubmit on failure.
    runtime_data = dict(payload.get("runtime") or {})
    runtime = TradingRuntime(
        peak_equity=_safe_float(runtime_data.get("peak_equity")),
        day_key=str(runtime_data.get("day_key") or ""),
        day_start_equity=_safe_float(runtime_data.get("day_start_equity")),
        day_realized_loss=float(runtime_data.get("day_realized_loss") or 0.0),
        last_candle_key=str(runtime_data.get("last_candle_key") or ""),
        last_cycle_at=str(runtime_data.get("last_cycle_at") or ""),
    )
    positions = broker_positions(mt5, magic=settings.magic)
    try:
        realized = daily_realized_pnl(mt5, magic=settings.magic, account=account)
        runtime.day_realized_loss = max(float(runtime.day_realized_loss or 0.0), -float(realized))
    except Exception:  # noqa: BLE001 - history is advisory
        realized = None
    try:
        fresh_plan = build_order_plan(
            direction=side, spec=spec, account=account, settings=settings,
            reason=str(signal_d.get("reason") or plan_d.get("reason") or ""),
            signal_key=str(signal_d.get("signal_key") or plan_d.get("signal_key") or ""),
            atr=float(
                (signal_d.get("indicators") or {}).get("atr")
                or abs(plan_price - sl) / float(settings.sl_atr_multiplier)
            ),
            positions=positions, runtime=runtime, mt5=mt5, client_order_id=cid,
        )
    except MT5TradingError as error:
        return _json_safe({
            "status": "rejected", "reason": error.code, "error_code": error.code,
            "detail": error.message, "confirmed": False, "broker_confirmed": False,
            "signal": signal_d, "account": account.public(), "mode": DEMO_MODE,
        })
    volume = _round_volume(min(preview_volume, float(fresh_plan.volume)), spec)
    if volume < spec.volume_min - 1e-9:
        return _json_safe({
            "status": "rejected", "reason": "position_too_small",
            "error_code": "position_too_small",
            "detail": "Sized volume fell below the broker minimum lot. No order sent.",
            "confirmed": False, "broker_confirmed": False,
            "signal": signal_d, "account": account.public(), "mode": DEMO_MODE,
        })
    if not str(signal_d.get("symbol") or ""):
        signal_d["symbol"] = symbol
    if not str(signal_d.get("signal_key") or ""):
        signal_d["signal_key"] = str(plan_d.get("signal_key") or "")
    # Recompute risk from the exact confirmed terms and final volume; never trust
    # a risk figure supplied by the preview payload, and never send above the cap.
    cap = _demo_risk_cap(settings, account)
    confirmed_stop = abs(plan_price - sl)
    value_per_lot_per_price = spec.tick_value / spec.tick_size
    order_type = int(
        getattr(mt5, "ORDER_TYPE_BUY" if side == "buy" else "ORDER_TYPE_SELL",
                ORDER_TYPE_BUY if side == "buy" else ORDER_TYPE_SELL)
    ) if mt5 is not None else (ORDER_TYPE_BUY if side == "buy" else ORDER_TYPE_SELL)
    broker_risk, _risk_source = _sized_risk(
        mt5, order_type, spec, volume, plan_price, sl,
        value_per_lot_per_price=value_per_lot_per_price, actual_stop=confirmed_stop,
    )
    raw_risk = max(volume * confirmed_stop * value_per_lot_per_price, broker_risk)
    effective_risk = round(raw_risk, 2)
    if cap is not None and raw_risk > cap + 1e-6:
        return _json_safe({
            "status": "rejected", "reason": "risk_cap_exceeded",
            "error_code": "risk_cap_exceeded",
            "detail": f"Confirmed order terms would risk ${raw_risk:.2f}, exceeding the "
                      f"${cap:.2f} DEMO risk cap. No order sent.",
            "confirmed": False, "broker_confirmed": False,
            "signal": signal_d, "account": account.public(), "mode": DEMO_MODE,
        })
    plan = OrderPlan(
        symbol=symbol, side=side, volume=volume, entry_price=plan_price,
        stop_loss=sl, take_profit=tp,
        risk_amount=effective_risk,
        reason=str(signal_d.get("reason") or plan_d.get("reason") or ""),
        signal_key=str(signal_d.get("signal_key") or plan_d.get("signal_key") or ""),
        client_order_id=cid,
    )
    plan_out = {
        "symbol": plan.symbol, "side": plan.side, "volume": plan.volume,
        "price": plan.entry_price, "entry_price": plan.entry_price,
        "sl": plan.stop_loss, "stop_loss": plan.stop_loss,
        "tp": plan.take_profit, "take_profit": plan.take_profit,
        "risk_amount": plan.risk_amount, "reason": plan.reason,
        "signal_key": plan.signal_key, "client_order_id": plan.client_order_id,
    }

    try:
        confirmation = send_broker_order(
            mt5, plan=plan, account=account, settings=settings, spec=spec
        )
    except MT5TradingError as error:
        details = dict(error.details or {})
        if error.code == "order_rejected":
            return _json_safe({
                "status": "rejected", "reason": "order_rejected",
                "error_code": "order_rejected", "detail": error.message,
                "retcode": details.get("retcode"),
                "comment": details.get("comment"),
                "confirmation": details.get("reconciliation") or {},
                "broker_confirmed": False, "confirmed": False,
                "signal": signal_d, "plan": plan_out, "account": account.public(),
                "mode": DEMO_MODE,
            })
        if error.code in {"uncertain_order", "unconfirmed_order"}:
            recon = _poll_reconciliation(
                mt5, client_order_id=cid, plan=plan, account=account, settings=settings,
                timeout_seconds=5.0, step_seconds=0.5,
            )
            filled = float(recon.get("filled_volume") or 0.0)
            if filled > 0 and recon.get("confirmed"):
                confirmation = _confirmation_from_recon(
                    recon, plan_volume=plan.volume, extra={"reconciled": True}
                )
                return _build_execution_success(
                    mt5, plan=plan, signal=signal_d, settings=settings,
                    account=account, confirmation=confirmation, recon=recon,
                    realized=realized,
                )
            return _json_safe({
                "status": "uncertain", "reason": error.code,
                "error_code": error.code, "detail": error.message,
                "confirmed": False, "broker_confirmed": False,
                "confirmation": recon, "reconciliation": recon,
                "signal": signal_d, "plan": plan_out, "account": account.public(),
                "mode": DEMO_MODE,
            })
        # Pre-send errors (algo_trading_disabled, stale_price, account_mismatch, ...)
        # never reached order_send; propagate them honestly.
        raise

    return _build_execution_success(
        mt5, plan=plan, signal=signal_d, settings=settings,
        account=account, confirmation=confirmation, recon=None, realized=realized,
    )


def _build_execution_success(
    mt5: Any, *, plan: OrderPlan, signal: dict[str, Any], settings: TradingSettings,
    account: BrokerAccount, confirmation: dict[str, Any],
    recon: dict[str, Any] | None = None, realized: float | None = None,
) -> dict[str, Any]:
    try:
        final_account = read_account(mt5)
    except Exception:  # noqa: BLE001 - use pre-send verified identity
        final_account = account
    if recon is None:
        recon = reconcile_order(
            mt5, client_order_id=plan.client_order_id, plan=plan,
            account=final_account, settings=settings,
            order_ticket=confirmation.get("order_ticket"),
            deal_ticket=confirmation.get("deal_ticket"),
            position_ticket=confirmation.get("position_ticket"),
        )
    filled = float(confirmation.get("filled_volume") or recon.get("filled_volume") or plan.volume)
    price = float(confirmation.get("broker_price") or recon.get("actual_price") or plan.entry_price)
    status = "partial" if confirmation.get("partial") else "executed"
    try:
        realized_value = daily_realized_pnl(mt5, magic=settings.magic, account=final_account) if realized is None else realized
    except Exception:  # noqa: BLE001
        realized_value = realized
    return _json_safe({
        "status": status,
        "mode": DEMO_MODE,
        "signal": signal,
        "plan": {
            "symbol": plan.symbol, "side": plan.side, "volume": filled,
            "price": price, "entry_price": price,
            "sl": plan.stop_loss, "stop_loss": plan.stop_loss,
            "tp": plan.take_profit, "take_profit": plan.take_profit,
            "risk_amount": plan.risk_amount, "reason": plan.reason,
            "signal_key": plan.signal_key, "client_order_id": plan.client_order_id,
        },
        "account": final_account.public(),
        "confirmation": {**confirmation, "confirmed": True, "broker_price": price,
                         "broker_login": int(final_account.login),
                         "broker_server": str(final_account.server),
                         "filled_volume": filled},
        "realized": realized_value,
        "sl_tp_verified": bool(confirmation.get("sl_tp_verified")),
        "broker_confirmed": True,
        "filled_volume": filled,
        "actual_price": price,
        "position": recon.get("position"),
        "open_positions": recon.get("open_positions") or [],
        "order_ticket": int(confirmation.get("order_ticket") or 0),
        "deal_ticket": int(confirmation.get("deal_ticket") or 0),
        "position_ticket": confirmation.get("position_ticket") or recon.get("position_ticket"),
        "retcode": confirmation.get("retcode"),
        "comment": confirmation.get("comment", ""),
        "symbol": plan.symbol,
        "side": plan.side,
        "volume": filled,
        "entry_price": price,
        "stop_loss": plan.stop_loss,
        "take_profit": plan.take_profit,
        "signal_key": plan.signal_key,
        "client_order_id": plan.client_order_id,
    })


def reconcile_confirmed_order(mt5=None, *, payload: dict[str, Any]) -> dict[str, Any]:
    """Read-only reconciliation of a previously confirmed DEMO order."""
    if not isinstance(payload, dict):
        raise MT5TradingError("confirmation_required", "A confirmation payload is required.")
    settings = _demo_settings_from_mapping(payload.get("settings"))
    if mt5 is None:
        raise MT5TradingError("terminal_unavailable", "A MetaTrader 5 bridge is required for reconciliation.")
    account = read_account(mt5)
    verify_mode(account, settings)
    plan = _order_plan_from_mapping(dict(payload.get("plan") or {}))
    signal = dict(payload.get("signal") or {})
    if not str(signal.get("symbol") or ""):
        signal["symbol"] = plan.symbol
    if not str(signal.get("signal_key") or ""):
        signal["signal_key"] = plan.signal_key
    cid = str(plan.client_order_id or payload.get("client_order_id") or "")
    recon = reconcile_order(
        mt5, client_order_id=cid, plan=plan, account=account, settings=settings,
        order_ticket=payload.get("order_ticket"),
        deal_ticket=payload.get("deal_ticket"),
        position_ticket=payload.get("position_ticket"),
    )
    filled = float(recon.get("filled_volume") or 0.0)
    price = float(recon.get("actual_price") or 0.0)
    confirmed = bool(filled > 0 and recon.get("confirmed"))
    if confirmed:
        confirmation = _confirmation_from_recon(recon, plan_volume=plan.volume)
        status = "executed" if filled >= plan.volume - 1e-8 else "partial"
    else:
        confirmation = {
            "confirmed": False,
            "order_ticket": int(recon.get("order_ticket") or 0),
            "deal_ticket": int(recon.get("deal_ticket") or 0),
            "position_ticket": recon.get("position_ticket"),
            "broker_price": price, "broker_login": int(account.login),
            "broker_server": str(account.server),
            "sl_tp_verified": bool(recon.get("sl_tp_verified")),
            "filled_volume": filled, "partial": False,
            "status": recon.get("status", "reconciled_not_found"),
            "retcode": None, "comment": "",
        }
        status = "uncertain"
    try:
        realized = daily_realized_pnl(mt5, magic=settings.magic, account=account)
    except Exception:  # noqa: BLE001
        realized = None
    return _json_safe({
        "status": status,
        "mode": DEMO_MODE,
        "signal": signal,
        "plan": {
            "symbol": plan.symbol, "side": plan.side,
            "volume": filled if filled > 0 else plan.volume,
            "price": price if price > 0 else plan.entry_price,
            "entry_price": price if price > 0 else plan.entry_price,
            "sl": plan.stop_loss, "stop_loss": plan.stop_loss,
            "tp": plan.take_profit, "take_profit": plan.take_profit,
            "risk_amount": plan.risk_amount, "reason": plan.reason,
            "signal_key": plan.signal_key, "client_order_id": cid,
        },
        "account": account.public(),
        "confirmation": confirmation,
        "reconciliation": recon,
        "broker_confirmed": confirmed,
        "confirmed": confirmed,
        "filled_volume": filled,
        "actual_price": price,
        "position": recon.get("position"),
        "open_positions": recon.get("open_positions") or [],
        "order_ticket": int(confirmation.get("order_ticket") or 0),
        "deal_ticket": int(confirmation.get("deal_ticket") or 0),
        "position_ticket": confirmation.get("position_ticket") or recon.get("position_ticket"),
        "sl_tp_verified": bool(recon.get("sl_tp_verified")),
        "realized": realized,
        "symbol": plan.symbol, "side": plan.side,
        "volume": filled, "entry_price": price,
        "stop_loss": plan.stop_loss, "take_profit": plan.take_profit,
        "signal_key": plan.signal_key, "client_order_id": cid,
    })
