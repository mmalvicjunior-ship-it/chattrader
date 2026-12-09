"""Read-only MetaTrader 4 local terminal bridge client.

MetaTrader 4 has no official public Python market-data API. This adapter uses a
deliberately small, read-only local file bridge: an MQL4 Expert Advisor writes
heartbeat/symbol files and answers explicit price/history requests inside the
terminal's own ``MQL4\\Files`` sandbox. Chattrader only reads those JSON files
and writes short request files in the same sandbox. It never reads account,
order or balance data, sends credentials, changes the terminal, or places an
order.

The bridge source lives in ``data/mt4_bridge/Chattrader_ReadOnly_Bridge.mq4``.
Without a compiled and running EA on an MT4 terminal, this adapter reports an
honest unavailable state; it never fabricates instruments or prices.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

PROVIDER_ID = "metatrader-4"
PROVIDER_NAME = "MetaTrader 4 (local bridge)"
BRIDGE_VERSION = 1

STATUS_FILE = "ct_status.json"
SYMBOLS_FILE = "ct_symbols.json"
REQUEST_PREFIX = "ct_req_"
RESPONSE_PREFIX = "ct_resp_"
BRIDGE_STALE_SECONDS = 20.0
SYMBOL_CACHE_SECONDS = 30.0
REQUEST_TIMEOUT_SECONDS = 8.0
MAX_CANDLES = 5_000
MIN_CANDLES = 30
MAX_SYMBOLS = 5_000

SUPPORTED_INTERVALS = {
    "1m": "PERIOD_M1",
    "5m": "PERIOD_M5",
    "15m": "PERIOD_M15",
    "30m": "PERIOD_M30",
    "1h": "PERIOD_H1",
    "4h": "PERIOD_H4",
    "1d": "PERIOD_D1",
    "1wk": "PERIOD_W1",
    "1mo": "PERIOD_MN1",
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


class MT4Error(ValueError):
    """Raised for a missing, stale, invalid or failed local bridge response."""


@dataclass(frozen=True)
class MT4Tick:
    symbol: str
    bid: float | None
    ask: float | None
    last: float | None
    price: float
    epoch: int | None
    received_at: str


@dataclass(frozen=True)
class MT4CandleResult:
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
_symbol_lock = threading.Lock()
_symbol_cache: dict[str, Any] = {
    "fetched_at": 0.0,
    "symbols": {},
    "asset_classes": {},
}


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_symbol(symbol: str) -> str:
    cleaned = str(symbol or "").strip()
    if not _SYMBOL_PATTERN.fullmatch(cleaned):
        raise MT4Error(
            "MetaTrader symbol must be 1-64 visible characters with no spaces, "
            "slashes or control characters."
        )
    return cleaned


def safe_error(error: BaseException) -> str:
    if isinstance(error, MT4Error):
        return str(error)
    if isinstance(error, (TimeoutError,)):
        return "The MetaTrader 4 bridge did not answer before the timeout."
    if isinstance(error, (json.JSONDecodeError, ValueError, TypeError, KeyError)):
        return "The MetaTrader 4 bridge response could not be parsed."
    if isinstance(error, OSError):
        return "The MetaTrader 4 bridge files could not be read."
    return "The MetaTrader 4 bridge request failed."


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


def _configured_bridge_dir() -> Path | None:
    for name in ("CHATTRADER_MT4_BRIDGE_DIR", "CHATTRADER_MT4_FILES_DIR"):
        value = os.getenv(name)
        if value and Path(value).is_dir():
            return Path(value)
    return None


def find_bridge_dirs() -> list[Path]:
    """Find existing MetaTrader 4 ``MQL4\\Files`` bridge directories."""
    candidates: list[Path] = []
    configured = _configured_bridge_dir()
    if configured is not None:
        candidates.append(configured)
    appdata = os.getenv("APPDATA")
    if appdata:
        terminal_root = Path(appdata) / "MetaQuotes" / "Terminal"
        try:
            for child in terminal_root.iterdir():
                candidate = child / "MQL4" / "Files"
                if candidate.is_dir():
                    candidates.append(candidate)
        except OSError:
            pass
    unique: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = os.path.normcase(str(candidate.resolve()))
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    unique.sort(key=lambda item: item.name.lower())
    return unique


def _freshness(path: Path) -> float | None:
    try:
        payload = _read_json(path)
    except Exception:  # noqa: BLE001 - file mtime still shows bridge activity
        try:
            return max(0.0, time.time() - path.stat().st_mtime)
        except OSError:
            return None
    epoch = payload.get("updated_at_epoch")
    if isinstance(epoch, (int, float)) and not isinstance(epoch, bool):
        return max(0.0, time.time() - float(epoch))
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return None


def active_bridge() -> tuple[Path | None, float | None]:
    """Return the freshest bridge directory and the heartbeat age in seconds."""
    best_dir: Path | None = None
    best_age: float | None = None
    for directory in find_bridge_dirs():
        status_path = directory / STATUS_FILE
        symbols_path = directory / SYMBOLS_FILE
        if not status_path.exists() and not symbols_path.exists():
            continue
        ages = []
        if status_path.exists():
            age = _freshness(status_path)
            if age is not None:
                ages.append(age)
        if symbols_path.exists():
            age = _freshness(symbols_path)
            if age is not None:
                ages.append(age)
        age = min(ages) if ages else None
        if age is None:
            continue
        if best_age is None or age < best_age:
            best_dir, best_age = directory, age
    return best_dir, best_age


def _read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise MT4Error("The MetaTrader 4 bridge response was not an object.")
    return payload


def _atomic_write(path: Path, content: str) -> None:
    temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    with temporary.open("w", encoding="ascii", newline="\n") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _asset_class(path: str, description: str) -> str:
    text = f"{path} {description}".lower()
    for hint, label in _ASSET_HINTS:
        if hint in text:
            return label
    return "Other"


def list_symbols(*, force: bool = False) -> list[dict[str, Any]]:
    """Read the EA's Market Watch snapshot without inventing symbols."""
    directory, age = active_bridge()
    if directory is None:
        raise MT4Error(
            "No MetaTrader 4 read-only bridge was found. Install/start MT4, "
            "compile the Chattrader bridge EA and attach it to a chart."
        )
    if age is None or age > BRIDGE_STALE_SECONDS:
        shown = "unknown" if age is None else f"{age:.0f}s"
        raise MT4Error(
            f"The MetaTrader 4 bridge heartbeat is stale ({shown}). Ensure the "
            "bridge EA is attached and its timer is running."
        )
    payload = _read_json(directory / SYMBOLS_FILE)
    if int(payload.get("schema", BRIDGE_VERSION)) != BRIDGE_VERSION:
        raise MT4Error("The MetaTrader 4 bridge uses an incompatible schema.")
    raw_symbols = payload.get("symbols")
    if not isinstance(raw_symbols, list) or not raw_symbols:
        raise MT4Error(
            "The MetaTrader 4 bridge has no Market Watch symbols. Add "
            "instruments to Market Watch in the terminal."
        )
    symbols: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_symbols[:MAX_SYMBOLS]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip()
        if not name or name.upper() in seen:
            continue
        seen.add(name.upper())
        description = str(item.get("description", "") or "").strip()
        path = str(item.get("path", "") or "").strip()
        symbols.append(
            {
                "name": name,
                "description": description,
                "path": path,
                "asset_class": _asset_class(path, description),
            }
        )
    symbols.sort(key=lambda item: item["name"].upper())
    with _symbol_lock:
        _symbol_cache["fetched_at"] = time.monotonic()
        _symbol_cache["symbols"] = {item["name"]: item["name"] for item in symbols}
        _symbol_cache["asset_classes"] = {
            item["name"]: item["asset_class"] for item in symbols
        }
    return symbols


def symbol_catalog(*, force: bool = False) -> dict[str, dict[str, str]]:
    with _symbol_lock:
        age = time.monotonic() - _symbol_cache["fetched_at"]
        cached = {
            "symbols": dict(_symbol_cache["symbols"]),
            "asset_classes": dict(_symbol_cache["asset_classes"]),
        }
    if not force and cached["symbols"] and age < SYMBOL_CACHE_SECONDS:
        return cached
    try:
        list_symbols(force=force)
    except Exception:  # noqa: BLE001 - discovery must not invent a fallback list
        return cached
    with _symbol_lock:
        return {
            "symbols": dict(_symbol_cache["symbols"]),
            "asset_classes": dict(_symbol_cache["asset_classes"]),
        }


def symbol_known(symbol: str) -> bool:
    try:
        normalized = normalize_symbol(symbol)
    except MT4Error:
        return False
    return normalized in symbol_catalog()["symbols"]


def requested_candle_count(interval: str, range_: str) -> int:
    if interval not in INTERVAL_SECONDS:
        raise MT4Error(
            "MetaTrader 4 supports these timeframes: "
            + ", ".join(SUPPORTED_TIMEFRAMES)
            + "."
        )
    if range_ not in RANGE_SECONDS:
        raise MT4Error("Range must be one of: " + ", ".join(RANGE_SECONDS) + ".")
    needed = int(math.ceil(RANGE_SECONDS[range_] / INTERVAL_SECONDS[interval])) + 2
    return max(MIN_CANDLES, min(MAX_CANDLES, needed))


def _request(directory: Path, request: dict[str, Any]) -> dict[str, Any]:
    request_id = uuid.uuid4().hex
    request_file = directory / f"{REQUEST_PREFIX}{request_id}.txt"
    response_file = directory / f"{RESPONSE_PREFIX}{request_id}.json"
    lines = [f"schema={BRIDGE_VERSION}", f"id={request_id}"]
    for key, value in request.items():
        lines.append(f"{key}={value}")
    lines.append(f"requested_at={_timestamp()}")
    _atomic_write(request_file, "\n".join(lines) + "\n")

    deadline = time.monotonic() + REQUEST_TIMEOUT_SECONDS
    payload: dict[str, Any] | None = None
    try:
        while time.monotonic() < deadline:
            if response_file.exists():
                try:
                    payload = _read_json(response_file)
                    break
                except (json.JSONDecodeError, MT4Error):
                    time.sleep(0.05)
                    continue
            time.sleep(0.05)
    finally:
        try:
            request_file.unlink(missing_ok=True)
        except OSError:
            pass

    if payload is None:
        try:
            response_file.unlink(missing_ok=True)
        except OSError:
            pass
        raise MT4Error(
            "The MetaTrader 4 bridge did not answer. Ensure the bridge EA is "
            "attached to a chart and its OnTimer handler is running."
        )
    try:
        response_file.unlink(missing_ok=True)
    except OSError:
        pass

    if str(payload.get("id", "")) != request_id:
        raise MT4Error("The MetaTrader 4 bridge response did not match the request.")
    if payload.get("error"):
        raise MT4Error(str(payload["error"])[:200])
    if int(payload.get("schema", BRIDGE_VERSION)) != BRIDGE_VERSION:
        raise MT4Error("The MetaTrader 4 bridge uses an incompatible schema.")
    return payload


def _require_bridge() -> tuple[Path, dict[str, Any]]:
    directory, age = active_bridge()
    if directory is None:
        raise MT4Error(
            "No MetaTrader 4 read-only bridge was found. Install/start MT4, "
            "compile the Chattrader bridge EA and attach it to a chart."
        )
    try:
        status = _read_json(directory / STATUS_FILE)
    except OSError as error:
        raise MT4Error("The MetaTrader 4 bridge has no heartbeat file.") from error
    if age is None or age > BRIDGE_STALE_SECONDS:
        shown = "unknown" if age is None else f"{age:.0f}s"
        raise MT4Error(
            f"The MetaTrader 4 bridge heartbeat is stale ({shown}). Ensure the "
            "bridge EA is attached and its timer is running."
        )
    return directory, status


def _frame_from_rates(symbol: str, raw_rates: Any) -> pd.DataFrame:
    if not isinstance(raw_rates, list) or not raw_rates:
        raise MT4Error("The MetaTrader 4 bridge returned no candles.")
    rows: list[dict[str, float]] = []
    for item in raw_rates:
        if not isinstance(item, list) or len(item) < 6:
            continue
        try:
            epoch, open_, high, low, close, volume = (float(value) for value in item[:6])
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(value) for value in (epoch, open_, high, low, close)):
            continue
        rows.append(
            {
                "time": epoch,
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume if math.isfinite(volume) else 0.0,
            }
        )
    if not rows:
        raise MT4Error("The MetaTrader 4 bridge returned no usable candles.")
    frame = pd.DataFrame(rows)
    index = pd.to_datetime(frame.pop("time"), unit="s", utc=True).dt.tz_convert(None)
    frame.index = pd.DatetimeIndex(index, name="time")
    frame = frame[["open", "high", "low", "close", "volume"]]
    frame = frame[~frame.index.duplicated(keep="last")].sort_index()
    if frame.empty:
        raise MT4Error("The MetaTrader 4 bridge returned no usable candles.")
    return frame


def request_candles(
    symbol: str, interval: str, range_: str, *, timeout: float | None = None
) -> MT4CandleResult:
    """Read historical OHLCV from the EA bridge (read-only)."""
    normalized = normalize_symbol(symbol)
    if interval not in SUPPORTED_INTERVALS:
        raise MT4Error(
            "MetaTrader 4 supports these timeframes: "
            + ", ".join(SUPPORTED_TIMEFRAMES)
            + "."
        )
    count = requested_candle_count(interval, range_)
    directory, _status_payload = _require_bridge()
    payload = _request(
        directory,
        {
            "type": "rates",
            "symbol": normalized,
            "timeframe": interval,
            "count": count,
        },
    )
    returned_symbol = str(payload.get("symbol", "")).strip()
    if returned_symbol.upper() != normalized.upper():
        raise MT4Error("The MetaTrader 4 bridge returned a different symbol.")
    if str(payload.get("timeframe", "")).strip().lower() != interval:
        raise MT4Error("The MetaTrader 4 bridge returned a different timeframe.")
    frame = _frame_from_rates(normalized, payload.get("rates"))
    note = (
        f"Read-only OHLCV from the local MetaTrader 4 bridge EA for {normalized} "
        f"({interval}). Times are terminal-provided epoch timestamps converted to "
        "UTC. Volume is supplied by the terminal. No account credentials, balances "
        "or orders were read."
    )
    record_success(normalized, len(frame))
    return MT4CandleResult(
        frame=frame,
        symbol=normalized,
        interval=interval,
        range=range_,
        note=note,
    )


def latest_tick(symbol: str) -> MT4Tick:
    """Read one current quote snapshot from the EA bridge."""
    normalized = normalize_symbol(symbol)
    directory, _status_payload = _require_bridge()
    payload = _request(directory, {"type": "tick", "symbol": normalized})
    returned_symbol = str(payload.get("symbol", "")).strip()
    if returned_symbol.upper() != normalized.upper():
        raise MT4Error("The MetaTrader 4 bridge returned a different symbol.")

    def value(name: str) -> float | None:
        raw = payload.get(name)
        try:
            number = float(raw)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) and number > 0 else None

    bid, ask, last = value("bid"), value("ask"), value("last")
    finite = [item for item in (last, bid, ask) if item is not None]
    if not finite:
        raise MT4Error(
            f"The MetaTrader 4 bridge returned no usable price for {normalized}."
        )
    if last is not None:
        price = last
    elif bid is not None and ask is not None:
        price = (bid + ask) / 2.0
    else:
        price = finite[0]
    epoch = payload.get("epoch")
    record_success(normalized, 0)
    return MT4Tick(
        symbol=normalized,
        bid=bid,
        ask=ask,
        last=last,
        price=price,
        epoch=int(epoch) if isinstance(epoch, (int, float)) else None,
        received_at=_timestamp(),
    )


def describe_stream() -> dict[str, Any]:
    return {
        "supported": False,
        "enabled": False,
        "enabled_in_charts": False,
        "authentication_required": False,
        "mechanism": "local_read_only_file_bridge",
        "intervals": list(SUPPORTED_TIMEFRAMES),
        "note": (
            "MetaTrader 4 quotes are read as on-demand snapshots through a local "
            "MQL4 bridge EA. No websocket, account or order connection is used."
        ),
    }


def status_snapshot() -> dict[str, Any]:
    with _status_lock:
        status = dict(_status)
    directory, age = active_bridge()
    catalog = symbol_catalog()
    symbol_count = len(catalog["symbols"])

    if directory is None:
        state = "unavailable"
        detail = (
            "No MetaTrader 4 read-only bridge was found. Install/start MT4, "
            "compile data/mt4_bridge/Chattrader_ReadOnly_Bridge.mq4 and attach it "
            "to a chart. Chattrader reads only the files the EA writes."
        )
    elif age is None or age > BRIDGE_STALE_SECONDS:
        shown = "unknown" if age is None else f"{age:.0f}s"
        state = "unavailable"
        detail = (
            f"The MetaTrader 4 bridge heartbeat is stale ({shown}). Attach the "
            "bridge EA to a chart and keep its timer running."
        )
    elif status["last_error"]:
        state = "unavailable"
        detail = f"Last MetaTrader 4 bridge request failed: {status['last_error']}"
    elif status["last_success_at"]:
        state = "connected"
        detail = (
            "Verified with a real read-only bridge request; "
            f"{symbol_count or status['last_candle_count']} market-data item(s) "
            "available. No account or order endpoint is used."
        )
    else:
        state = "not_tested"
        detail = (
            "A live MetaTrader 4 bridge heartbeat was found, but this server "
            "process has not completed a real read-only request yet. "
            "Press Test connection."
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
            "Local bridge requests are not a public API. Chattrader uses a "
            "10-second market-data cache, bounded polling and no permanent "
            "per-instrument connection."
        ),
        "streaming": describe_stream(),
        "supported_symbols": dict(catalog["symbols"]),
        "asset_classes": dict(catalog["asset_classes"]),
        "symbol_count": symbol_count,
        "bridge_detected": directory is not None,
        "bridge_heartbeat_age_seconds": age,
        "bridge_schema": BRIDGE_VERSION,
    }


def probe_connection() -> dict[str, Any]:
    """Make one real bridge market-data request; never assume success."""
    try:
        symbols = list_symbols(force=True)
        if not symbols:
            raise MT4Error("The MetaTrader 4 bridge exposes no Market Watch symbols.")
        symbol = symbols[0]["name"]
        try:
            latest_tick(symbol)
        except MT4Error:
            result = request_candles(symbol, "1d", "1d")
            record_success(symbol, len(result.frame))
    except Exception as error:  # noqa: BLE001
        record_error(error)
        return status_snapshot()
    return status_snapshot()
