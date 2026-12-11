"""Read-only MetaTrader 5 local-terminal client.

This adapter uses MetaQuotes' official ``MetaTrader5`` Python package when it is
installed in the current Python environment. It only reads symbols, ticks and
OHLC rates from a running terminal. It never supplies credentials, logs in,
reads account/order data, changes the terminal, or sends an order.

No global or public MetaTrader server endpoint is used. If the Python package,
the terminal, or the broker connection is missing, this module reports an honest
unavailable state instead of inventing prices or symbols.
"""

from __future__ import annotations

import math
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import pandas as pd

PROVIDER_ID = "metatrader-5"
PROVIDER_NAME = "MetaTrader 5 (local terminal)"

SUPPORTED_INTERVALS = {
    "1m": "TIMEFRAME_M1",
    "5m": "TIMEFRAME_M5",
    "15m": "TIMEFRAME_M15",
    "30m": "TIMEFRAME_M30",
    "1h": "TIMEFRAME_H1",
    "4h": "TIMEFRAME_H4",
    "1d": "TIMEFRAME_D1",
    "1wk": "TIMEFRAME_W1",
    "1mo": "TIMEFRAME_MN1",
}
SUPPORTED_TIMEFRAMES = list(SUPPORTED_INTERVALS)
INTERVAL_SECONDS = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1_800,
    "1h": 3_600,
    "4h": 14_400,
    "1d": 86_400,
    "1wk": 604_800,
    "1mo": 2_592_000,
}
RANGE_SECONDS = {
    "1d": 86_400,
    "5d": 432_000,
    "1mo": 2_592_000,
    "3mo": 7_776_000,
    "6mo": 15_552_000,
    "1y": 31_536_000,
    "2y": 63_072_000,
    "5y": 157_680_000,
}
MAX_CANDLES = 5_000
MIN_CANDLES = 30
SYMBOL_CACHE_SECONDS = 30.0
TERMINAL_DETECTION_SECONDS = 60.0
MAX_SYMBOLS = 5_000

_SYMBOL_PATTERN = re.compile(r"^[^\s/\\\x00-\x1f]{1,64}$")

_ASSET_HINTS = (
    ("forex", "Forex"),
    ("currency", "Forex"),
    ("currencies", "Forex"),
    ("crypto", "Crypto"),
    ("stock", "Stocks"),
    ("share", "Stocks"),
    ("equit", "Stocks"),
    ("index", "Indices"),
    ("indices", "Indices"),
    ("commod", "Commodities"),
    ("metal", "Commodities"),
    ("energy", "Commodities"),
)


class MT5Error(ValueError):
    """Raised for an unavailable package, terminal, symbol or response."""


@dataclass(frozen=True)
class MT5Tick:
    symbol: str
    bid: float | None
    ask: float | None
    last: float | None
    price: float
    epoch: int | None
    received_at: str


@dataclass(frozen=True)
class MT5CandleResult:
    frame: pd.DataFrame
    symbol: str
    interval: str
    range: str
    note: str


_status_lock = threading.Lock()
_status: dict[str, Any] = {
    "last_success_at": None,
    "last_error": None,
    "last_symbol": None,
    "last_candle_count": 0,
    "success_count": 0,
}
_connection_lock = threading.RLock()
_initialized = False
_symbol_lock = threading.Lock()
_symbol_cache: dict[str, Any] = {
    "fetched_at": 0.0,
    "symbols": {},
    "asset_classes": {},
}
_terminal_lock = threading.Lock()
_terminal_cache: dict[str, Any] = {"fetched_at": 0.0, "installations": []}


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_symbol(symbol: str) -> str:
    """Validate a broker symbol without inventing or rewriting it."""
    cleaned = str(symbol or "").strip()
    if not _SYMBOL_PATTERN.fullmatch(cleaned):
        raise MT5Error(
            "MetaTrader symbol must be 1-64 visible characters with no spaces, "
            "slashes or control characters."
        )
    return cleaned


def safe_error(error: BaseException) -> str:
    """Return a short public reason without credentials or terminal internals."""
    if isinstance(error, MT5Error):
        return str(error)
    if isinstance(error, ImportError):
        return (
            "The official MetaTrader5 Python package is not installed in this "
            "Python environment."
        )
    if isinstance(error, (TimeoutError,)):
        return "The MetaTrader 5 terminal request timed out."
    if isinstance(error, (PermissionError, OSError)):
        return "The MetaTrader 5 terminal could not be reached."
    if isinstance(error, (ValueError, TypeError, KeyError)):
        return "The MetaTrader 5 response could not be parsed."
    return "The MetaTrader 5 request failed."


def record_success(symbol: str, candle_count: int) -> None:
    with _status_lock:
        _status["last_success_at"] = _timestamp()
        _status["last_error"] = None
        _status["last_symbol"] = symbol
        _status["last_candle_count"] = int(candle_count)
        _status["success_count"] += 1


def record_error(error: BaseException) -> None:
    with _status_lock:
        _status["last_error"] = safe_error(error)


def reset_status() -> None:
    """Testing/diagnostic helper: return to the honest unverified state."""
    with _status_lock:
        _status.update(
            {
                "last_success_at": None,
                "last_error": None,
                "last_symbol": None,
                "last_candle_count": 0,
                "success_count": 0,
            }
        )


def _import_module() -> Any:
    try:
        import MetaTrader5 as mt5  # type: ignore[import-not-found]
    except Exception as error:  # noqa: BLE001 - package absence is an honest state
        raise MT5Error(
            "The official MetaTrader5 Python package is not installed in this "
            "Python environment. Install it with a compatible Python version."
        ) from error
    return mt5


def package_available() -> bool:
    try:
        _import_module()
    except MT5Error:
        return False
    return True


def _registry_install_paths() -> list[str]:
    paths: list[str] = []
    try:
        import winreg  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 - non-Windows or restricted runtime
        return paths

    keys = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
        ),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    for root, key_path in keys:
        try:
            key = winreg.OpenKey(root, key_path)
        except OSError:
            continue
        with key:
            index = 0
            while True:
                try:
                    child_name = winreg.EnumKey(key, index)
                except OSError:
                    break
                index += 1
                try:
                    child = winreg.OpenKey(key, child_name)
                except OSError:
                    continue
                with child:
                    try:
                        display = str(winreg.QueryValueEx(child, "DisplayName")[0])
                    except OSError:
                        continue
                    if "metatrader 5" not in display.lower():
                        continue
                    try:
                        location = str(winreg.QueryValueEx(child, "InstallLocation")[0])
                    except OSError:
                        location = ""
                    if location:
                        paths.append(os.path.join(location, "terminal64.exe"))
    return paths


def find_terminal_installations(force: bool = False) -> list[str]:
    """Return existing ``terminal64.exe`` paths without exposing account data."""
    now = time.monotonic()
    with _terminal_lock:
        if (
            not force
            and _terminal_cache["installations"]
            and now - _terminal_cache["fetched_at"] < TERMINAL_DETECTION_SECONDS
        ):
            return list(_terminal_cache["installations"])

    candidates: list[str] = []
    candidates.extend(_registry_install_paths())
    for env_name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(env_name)
        if not root:
            continue
        candidates.extend(
            [
                os.path.join(root, "MetaTrader 5", "terminal64.exe"),
                os.path.join(root, "MetaQuotes", "MetaTrader 5", "terminal64.exe"),
                os.path.join(root, "Programs", "MetaTrader 5", "terminal64.exe"),
            ]
        )
    appdata = os.environ.get("APPDATA")
    if appdata:
        terminal_root = os.path.join(appdata, "MetaQuotes", "Terminal")
        try:
            for name in os.listdir(terminal_root):
                candidates.append(
                    os.path.join(terminal_root, name, "terminal64.exe")
                )
        except OSError:
            pass

    found: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        normalized = os.path.normcase(os.path.abspath(candidate))
        if normalized in seen:
            continue
        seen.add(normalized)
        if os.path.isfile(candidate):
            found.append(candidate)
    found.sort()

    with _terminal_lock:
        _terminal_cache["fetched_at"] = now
        _terminal_cache["installations"] = list(found)
    return found


def _mt5_error(mt5: Any) -> str:
    try:
        code, message = mt5.last_error()
    except Exception:  # noqa: BLE001 - best-effort provider text
        return "The terminal returned an error."
    text = str(message or "").strip()
    lowered = text.lower()
    if "not initialized" in lowered or not text:
        return "The MetaTrader 5 terminal is not initialized. Start it and log in."
    if "authoriz" in lowered or "login" in lowered or "account" in lowered:
        return (
            "The MetaTrader 5 terminal is not connected to an authorized broker "
            "account. Log in to a demo account in the terminal."
        )
    if "symbol" in lowered and ("not found" in lowered or "unknown" in lowered):
        return "The terminal does not recognise that symbol."
    if "history" in lowered:
        return "The terminal has no history available for that request."
    return f"The terminal rejected the request (code {code})."


def _ensure_connection(mt5: Any) -> None:
    global _initialized
    with _connection_lock:
        if _initialized:
            return
        try:
            ok = bool(mt5.initialize())
        except Exception as error:  # noqa: BLE001 - terminal absence is expected
            _initialized = False
            raise MT5Error(
                "The MetaTrader 5 terminal could not be initialized. Start the "
                "terminal and log in to a broker demo account."
            ) from error
        if not ok:
            _initialized = False
            raise MT5Error(_mt5_error(mt5))
        _initialized = True


def _reset_connection(mt5: Any) -> None:
    """Drop a failed local session so the next request reconnects cleanly."""
    global _initialized
    with _connection_lock:
        try:
            mt5.shutdown()
        except Exception:  # noqa: BLE001 - cleanup must not mask the real error
            pass
        _initialized = False


def _timeframe(mt5: Any, interval: str) -> Any:
    if interval not in SUPPORTED_INTERVALS:
        raise MT5Error(
            "MetaTrader 5 supports these timeframes: "
            + ", ".join(SUPPORTED_TIMEFRAMES)
            + "."
        )
    name = SUPPORTED_INTERVALS[interval]
    try:
        return getattr(mt5, name)
    except AttributeError as error:
        raise MT5Error("The MetaTrader5 package does not expose that timeframe.") from error


def requested_candle_count(interval: str, range_: str) -> int:
    if interval not in INTERVAL_SECONDS:
        raise MT5Error(
            "MetaTrader 5 supports these timeframes: "
            + ", ".join(SUPPORTED_TIMEFRAMES)
            + "."
        )
    if range_ not in RANGE_SECONDS:
        raise MT5Error(
            "Range must be one of: " + ", ".join(RANGE_SECONDS) + "."
        )
    needed = int(math.ceil(RANGE_SECONDS[range_] / INTERVAL_SECONDS[interval])) + 2
    return max(MIN_CANDLES, min(MAX_CANDLES, needed))


def _asset_class(path: str, description: str) -> str:
    text = f"{path} {description}".lower()
    for hint, label in _ASSET_HINTS:
        if hint in text:
            return label
    return "Other"


def _symbol_payload(symbol: Any) -> dict[str, Any] | None:
    name = str(getattr(symbol, "name", "") or "").strip()
    if not name:
        return None
    description = str(getattr(symbol, "description", "") or "").strip()
    path = str(getattr(symbol, "path", "") or "").strip()
    return {
        "name": name,
        "description": description,
        "path": path,
        "asset_class": _asset_class(path, description),
    }


def list_symbols(force: bool = False) -> list[dict[str, Any]]:
    """Read the terminal's visible symbol universe (never a fabricated list)."""
    mt5 = _import_module()
    _ensure_connection(mt5)
    try:
        raw = mt5.symbols_get()
    except Exception as error:  # noqa: BLE001 - reconnect once on a lost session
        _reset_connection(mt5)
        raise MT5Error(safe_error(error)) from error
    if raw is None:
        message = _mt5_error(mt5)
        _reset_connection(mt5)
        raise MT5Error(message)
    symbols: list[dict[str, Any]] = []
    for item in list(raw)[:MAX_SYMBOLS]:
        payload = _symbol_payload(item)
        if payload is None:
            continue
        if getattr(item, "visible", True) is False:
            continue
        symbols.append(payload)
    symbols.sort(key=lambda item: item["name"].upper())
    with _symbol_lock:
        _symbol_cache["fetched_at"] = time.monotonic()
        _symbol_cache["symbols"] = {
            item["name"]: item["name"] for item in symbols
        }
        _symbol_cache["asset_classes"] = {
            item["name"]: item["asset_class"] for item in symbols
        }
    return symbols


def symbol_catalog(*, force: bool = False) -> dict[str, dict[str, str]]:
    """Return cached ``{symbols, asset_classes}`` for registry integration."""
    with _symbol_lock:
        cache_age = time.monotonic() - _symbol_cache["fetched_at"]
        cached = {
            "symbols": dict(_symbol_cache["symbols"]),
            "asset_classes": dict(_symbol_cache["asset_classes"]),
        }
    if not force and cached["symbols"] and cache_age < SYMBOL_CACHE_SECONDS:
        return cached
    try:
        list_symbols(force=force)
    except Exception:  # noqa: BLE001 - descriptor discovery must stay honest
        return cached
    with _symbol_lock:
        return {
            "symbols": dict(_symbol_cache["symbols"]),
            "asset_classes": dict(_symbol_cache["asset_classes"]),
        }


def symbol_known(symbol: str) -> bool:
    try:
        normalized = normalize_symbol(symbol)
    except MT5Error:
        return False
    catalog = symbol_catalog()
    return normalized in catalog["symbols"]


def _frame_from_rates(rates: Any) -> pd.DataFrame:
    frame = pd.DataFrame(rates)
    if frame.empty:
        raise MT5Error("The terminal returned no candles.")
    required = {"time", "open", "high", "low", "close"}
    if not required.issubset(frame.columns):
        raise MT5Error("The terminal returned an unexpected candle shape.")
    index = pd.to_datetime(frame.pop("time"), unit="s", utc=True).dt.tz_convert(None)
    frame.index = pd.DatetimeIndex(index, name="time")
    for column in ("open", "high", "low", "close"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    tick_volume = (
        pd.to_numeric(frame["tick_volume"], errors="coerce").fillna(0)
        if "tick_volume" in frame
        else pd.Series(0.0, index=frame.index)
    )
    real_volume = (
        pd.to_numeric(frame["real_volume"], errors="coerce").fillna(0)
        if "real_volume" in frame
        else pd.Series(0.0, index=frame.index)
    )
    frame["volume"] = real_volume.where(real_volume > 0, tick_volume)
    frame = frame[["open", "high", "low", "close", "volume"]]
    frame = frame.dropna(subset=["open", "high", "low", "close"])
    frame = frame[~frame.index.duplicated(keep="last")].sort_index()
    if frame.empty:
        raise MT5Error("The terminal returned no usable candles.")
    return frame


def request_candles(
    symbol: str, interval: str, range_: str, *, timeout: float | None = None
) -> MT5CandleResult:
    """Read historical rates from the running terminal (read-only)."""
    normalized = normalize_symbol(symbol)
    timeframe = _timeframe(_import_module(), interval)
    count = requested_candle_count(interval, range_)
    mt5 = _import_module()
    _ensure_connection(mt5)

    info = None
    try:
        info = mt5.symbol_info(normalized)
    except Exception as error:  # noqa: BLE001 - reconnect once below
        _reset_connection(mt5)
        raise MT5Error(safe_error(error)) from error
    if info is None:
        raise MT5Error(
            f"The MetaTrader 5 terminal does not expose symbol {normalized}."
        )

    try:
        rates = mt5.copy_rates_from_pos(normalized, timeframe, 0, count)
    except Exception as error:  # noqa: BLE001 - lost session recovers next request
        _reset_connection(mt5)
        raise MT5Error(safe_error(error)) from error
    if rates is None or len(rates) == 0:
        raise MT5Error(
            f"The MetaTrader 5 terminal returned no candles for {normalized}. "
            "The symbol may be unavailable in Market Watch or history may not be loaded."
        )

    frame = _frame_from_rates(rates)
    note = (
        f"Read-only OHLC from the local MetaTrader 5 terminal for {normalized} "
        f"({interval}). Times are terminal-provided epoch timestamps converted to "
        "UTC. Volume is real volume when the broker supplies it, otherwise tick "
        "volume. No account credentials, balances or orders were read."
    )
    record_success(normalized, len(frame))
    return MT5CandleResult(
        frame=frame,
        symbol=normalized,
        interval=interval,
        range=range_,
        note=note,
    )


def latest_tick(symbol: str) -> MT5Tick:
    """Read one current quote snapshot from the terminal."""
    normalized = normalize_symbol(symbol)
    mt5 = _import_module()
    _ensure_connection(mt5)
    try:
        tick = mt5.symbol_info_tick(normalized)
    except Exception as error:  # noqa: BLE001
        _reset_connection(mt5)
        raise MT5Error(safe_error(error)) from error
    if tick is None:
        raise MT5Error(
            f"The MetaTrader 5 terminal returned no current quote for {normalized}."
        )
    bid = getattr(tick, "bid", None)
    ask = getattr(tick, "ask", None)
    last = getattr(tick, "last", None)
    finite = [
        float(value)
        for value in (last, bid, ask)
        if value is not None and math.isfinite(float(value)) and float(value) > 0
    ]
    if not finite:
        raise MT5Error(
            f"The MetaTrader 5 terminal returned no usable price for {normalized}."
        )
    if last is not None and float(last) > 0:
        price = float(last)
    elif bid is not None and ask is not None and float(bid) > 0 and float(ask) > 0:
        price = (float(bid) + float(ask)) / 2.0
    else:
        price = finite[0]
    epoch = getattr(tick, "time", None)
    record_success(normalized, 0)
    return MT5Tick(
        symbol=normalized,
        bid=float(bid) if bid is not None else None,
        ask=float(ask) if ask is not None else None,
        last=float(last) if last is not None else None,
        price=price,
        epoch=int(epoch) if epoch is not None else None,
        received_at=_timestamp(),
    )


def account_snapshot(mt5: Any | None = None) -> dict[str, Any]:
    """Recognize the account the local terminal is logged in to (read-only).

    Returns an honest state machine instead of inventing an account:

    * ``package_missing`` - the official MetaTrader5 package is absent.
    * ``terminal_not_installed`` - package present, no terminal64.exe found.
    * ``terminal_not_running`` - terminal not initialized/running.
    * ``terminal_disconnected`` - terminal running but not connected to its
      broker server (log in inside the terminal).
    * ``not_logged_in`` - terminal connected but no account is logged in.
    * ``connected`` - a real account identity was read from the terminal.

    Only login/server/company/currency/trade-mode recognition fields are
    returned. Balance, equity, margin and every credential are deliberately
    never read, returned or stored. Chattrader stays paper-trading only even
    when the recognized terminal account is a real-money account.
    """
    if not package_available():
        return {
            "state": "package_missing",
            "detail": (
                "The official MetaTrader5 Python package is not installed in "
                "this server's Python environment. Install a supported Python "
                "3.10-3.12 environment with the MetaTrader5 package, then "
                "install and start the MetaTrader 5 terminal."
            ),
            "account": None,
        }
    if not find_terminal_installations():
        return {
            "state": "terminal_not_installed",
            "detail": (
                "No local MetaTrader 5 terminal installation was detected on "
                "this machine. Install MetaTrader 5 from your broker or "
                "MetaQuotes, start it, and log in to your account inside the "
                "terminal itself — Chattrader never asks for your MT5 password."
            ),
            "account": None,
        }
    module = mt5 if mt5 is not None else _import_module()
    try:
        _ensure_connection(module)
    except MT5Error as error:
        return {
            "state": "terminal_not_running",
            "detail": (
                "MetaTrader 5 is installed but not running (or not initialized "
                "by this server). Start the terminal and log in to a broker "
                "account inside it, then try connecting again."
            ),
            "account": None,
            "error": str(error),
        }
    with _connection_lock:
        try:
            terminal = module.terminal_info()
        except Exception:  # noqa: BLE001 - recognition must stay honest
            terminal = None
        try:
            account = module.account_info()
        except Exception:  # noqa: BLE001
            account = None
    if terminal is not None and getattr(terminal, "connected", None) is False:
        return {
            "state": "terminal_disconnected",
            "detail": (
                "The MetaTrader 5 terminal is running but is not connected to "
                "your broker server. In the terminal, check File > Login to "
                "Trade Account and confirm your broker login there."
            ),
            "account": None,
        }
    login = getattr(account, "login", None) if account is not None else None
    if not login:
        return {
            "state": "not_logged_in",
            "detail": (
                "The MetaTrader 5 terminal is running but no broker account is "
                "logged in. Log in to your existing account inside the "
                "terminal (File > Login to Trade Account), then try again. "
                "Chattrader never collects or stores your MT5 password."
            ),
            "account": None,
        }
    trade_mode = getattr(account, "trade_mode", None)
    return {
        "state": "connected",
        "detail": (
            "The locally running MetaTrader 5 terminal reported a logged-in "
            "broker account. Only masked account recognition is used; no "
            "balance, order, deposit or withdrawal data is read, and "
            "Chattrader trading stays simulated (paper) only."
        ),
        "account": {
            "login": int(login),
            "name": str(getattr(account, "name", "") or ""),
            "server": str(getattr(account, "server", "") or ""),
            "company": str(getattr(account, "company", "") or ""),
            "currency": str(getattr(account, "currency", "") or ""),
            "trade_mode": int(trade_mode) if isinstance(trade_mode, (int, float)) else None,
            "is_demo": (int(trade_mode) == 0) if isinstance(trade_mode, (int, float)) else None,
        },
    }


def describe_stream() -> dict[str, Any]:
    return {
        "supported": False,
        "enabled": False,
        "enabled_in_charts": False,
        "authentication_required": False,
        "mechanism": "local_terminal_snapshot",
        "intervals": list(SUPPORTED_TIMEFRAMES),
        "note": (
            "MetaTrader 5 prices are read as on-demand snapshots from the local "
            "terminal. No websocket or persistent per-instrument connection is opened."
        ),
    }


def status_snapshot() -> dict[str, Any]:
    with _connection_lock:
        initialized = _initialized
    with _status_lock:
        status = dict(_status)
    installations = find_terminal_installations()
    package_ready = package_available()
    catalog = symbol_catalog() if package_ready else {"symbols": {}, "asset_classes": {}}
    symbol_count = len(catalog["symbols"])

    if status["last_error"]:
        state = "unavailable"
        detail = f"Last MetaTrader 5 request failed: {status['last_error']}"
    elif status["last_success_at"]:
        state = "connected"
        detail = (
            "Verified with a real read-only request to the local MetaTrader 5 "
            f"terminal; {symbol_count or status['last_candle_count']} market-data "
            "item(s) available. No account or order endpoint is used."
        )
    elif not package_ready:
        state = "unavailable"
        detail = (
            "The official MetaTrader5 Python package is not installed in this "
            "Python environment. Install it under a supported Python version and "
            "run a local MetaTrader 5 terminal."
        )
    elif not installations:
        state = "unavailable"
        detail = (
            "The MetaTrader5 package is available, but no local MetaTrader 5 "
            "terminal installation was detected. Install/start MetaTrader 5 and "
            "log in to a broker demo account."
        )
    else:
        state = "not_tested"
        detail = (
            "A local MetaTrader 5 terminal was detected, but this server process "
            "has not completed a real read-only request yet. Press Test connection."
        )

    return {
        "provider": PROVIDER_NAME,
        "status": state,
        "detail": detail,
        "last_success_at": status["last_success_at"],
        "last_error": status["last_error"],
        "last_symbol": status["last_symbol"],
        "last_candle_count": status["last_candle_count"],
        "success_count": status["success_count"],
        "authentication_required": False,
        "markets": ["Forex", "Stocks", "Indices", "Commodities", "Crypto"],
        "timeframes": list(SUPPORTED_TIMEFRAMES),
        "max_candles": MAX_CANDLES,
        "rate_limit_note": (
            "Local terminal requests are not a public API. Chattrader uses a "
            "10-second market-data cache and bounded polling; the terminal and "
            "broker terms govern history depth and symbol coverage."
        ),
        "streaming": describe_stream(),
        "supported_symbols": dict(catalog["symbols"]),
        "asset_classes": dict(catalog["asset_classes"]),
        "symbol_count": symbol_count,
        "package_available": package_ready,
        "terminal_detected": bool(installations),
        "initialized": initialized,
        "python_version": "%d.%d.%d" % sys.version_info[:3],
        "platform": sys.platform,
    }


def probe_connection() -> dict[str, Any]:
    """Make one real terminal market-data request; never assume success."""
    try:
        mt5 = _import_module()
        _ensure_connection(mt5)
        symbols = list_symbols(force=True)
        if not symbols:
            raise MT5Error(
                "The MetaTrader 5 terminal exposes no visible market symbols. "
                "Add instruments to Market Watch in the terminal."
            )
        symbol = symbols[0]["name"]
        # A quote or a single rate read proves the terminal is serving data.
        try:
            latest_tick(symbol)
        except MT5Error:
            result = request_candles(symbol, "1d", "1d")
            record_success(symbol, len(result.frame))
    except Exception as error:  # noqa: BLE001 - status must stay honest
        record_error(error)
        try:
            _reset_connection(_import_module())
        except Exception:  # noqa: BLE001
            pass
        return status_snapshot()
    return status_snapshot()
