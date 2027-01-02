"""Official Deriv API DEMO-only automated trading engine.

Scope and safety invariants (every one enforced in code, not just in the UI):

* Only Deriv accounts reported as ``account_type: "demo"`` by
  ``GET /trading/v1/options/accounts`` may be connected. Real accounts are
  rejected with an explicit error; there is no live-trading mode or switch.
* Every authenticated WebSocket session is created from a fresh one-time URL
  returned by ``POST /trading/v1/options/accounts/{accountId}/otp`` and must
  be scoped to ``/trading/v1/options/ws/demo`` before any message is sent.
* Credentials are encrypted at rest with a key derived from ``AUTH_SECRET``
  and are never returned in API responses, events, errors, or logs.
* Orders use a public ``proposal`` -> ``buy`` (by proposal ID) flow with a
  persisted unique idempotency key, a unique proposal ID, and a single
  ``buy`` attempt. Ambiguous transport failures are reconciled against
  ``statement`` before any resend is considered (and are never auto-resent).
* Quotes and candles must be fresh; stale data blocks entry just like the
  MT5 demo stale-price guard. Stake is capped server-side at the existing
  ``DEMO_MAX_RISK_USD`` ($10) limit.
* Demo Simulation, Paper Trading and MT5 ledgers are never imported, read,
  written or funded by this module.
"""

from __future__ import annotations

import base64
import hashlib
from collections import deque
import hmac
import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from app.data import deriv_client
from app.data.deriv_client import DerivError
from app.services import mt5_strategy, mt5_trading
from app.services.auth_storage import (
    get_auth_secret,
    hash_token,
    resolve_auth_db_path,
)
from app.services.database import (
    SchemaInitializer,
    connect_postgres,
    database_key,
    using_postgres,
)
from app.services.provider_connections import mask_account_identifier

# Reuse the existing fixed server-side DEMO risk cap from mt5_trading.
DEMO_MAX_STAKE_USD = float(mt5_trading.DEMO_MAX_RISK_USD)
MAX_SPOT_AGE_SECONDS = 60.0
MAX_CANDLE_AGE_SECONDS = float(mt5_trading.MAX_CANDLE_AGE_SECONDS)
DERIV_DEMO_MAGIC = 20270102

DEFAULT_SETTINGS: dict[str, Any] = {
    "symbol": "R_50",
    "timeframe": "1m",
    "stake_usd": 1.0,
    "duration": 5,
    "duration_unit": "m",
    "multiplier": 100,
    "stop_loss_ratio": 0.5,
    "take_profit_ratio": 1.0,
    "max_open_positions": 1,
    "cycle_seconds": 20.0,
}
_MIN_CYCLE_SECONDS = 10.0

# Documented Deriv WebSocket request buckets (requests per 60 seconds) and the
# per-user REST limit (80/min). Short-lived OTP sessions are created per
# operation, so pacing is keyed per user across sessions rather than per socket.
_WS_BUCKET_LIMITS: dict[str, tuple[str, int]] = {
    "portfolio": ("slow", 30),
    "profit_table": ("slow", 30),
    "statement": ("slow", 30),
    "proposal": ("trading", 80),
    "proposal_open_contract": ("trading", 80),
    "buy": ("trading", 80),
    "sell": ("trading", 80),
    "cancel": ("trading", 80),
    "contract_update": ("trading", 80),
}
_WS_DEFAULT_BUCKET = ("fast", 220)
_REST_OTP_PER_MINUTE = 80
_PACER_WINDOW_SECONDS = 60.0


class _BucketPacer:
    """Simple sliding-window pacer shared by all sessions of one user."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def before(self, key: str, limit: int) -> None:
        with self._lock:
            now = time.monotonic()
            hits = self._hits.setdefault(key, deque())
            cutoff = now - _PACER_WINDOW_SECONDS
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= limit:
                wait = max(0.0, hits[0] + _PACER_WINDOW_SECONDS - now)
                if wait > 0:
                    time.sleep(wait)
                now = time.monotonic()
                while hits and hits[0] <= now - _PACER_WINDOW_SECONDS:
                    hits.popleft()
            hits.append(now)

    @staticmethod
    def for_message(payload: dict[str, Any]) -> tuple[str, int]:
        for key in _WS_BUCKET_LIMITS:
            if key in payload:
                return _WS_BUCKET_LIMITS[key]
        return _WS_DEFAULT_BUCKET


_pacers_lock = threading.Lock()
_user_pacers: dict[int, _BucketPacer] = {}


def _pacer_for_user(user_id: int) -> _BucketPacer:
    with _pacers_lock:
        pacer = _user_pacers.get(int(user_id))
        if pacer is None:
            pacer = _BucketPacer()
            _user_pacers[int(user_id)] = pacer
        return pacer
_MAX_CYCLE_SECONDS = 120.0
_LIMIT_ORDER_CONTRACTS = frozenset({"MULTUP", "MULTDOWN", "ACCU"})
_SUPPORTED_DURATION_UNITS = frozenset({"m", "h", "t"})
_TRANSPORT_ERROR_MARKERS = (
    "timed out",
    "connection closed",
    "connection failed",
    "network error",
    "otp",
    "connection was rejected",
)

_SQLITE_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS deriv_trading_connections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        account_key_hash TEXT NOT NULL,
        account_id_enc TEXT NOT NULL,
        token_enc TEXT NOT NULL,
        app_id TEXT,
        auth_method TEXT NOT NULL,
        masked_identifier TEXT NOT NULL,
        display_name TEXT NOT NULL,
        account_type TEXT NOT NULL CHECK (account_type = 'demo'),
        currency TEXT,
        status TEXT NOT NULL DEFAULT 'connected',
        last_error TEXT,
        balance REAL,
        balance_updated_at TEXT,
        emergency_stop INTEGER NOT NULL DEFAULT 0,
        running INTEGER NOT NULL DEFAULT 0,
        settings_json TEXT NOT NULL DEFAULT '{}',
        last_signal_json TEXT,
        positions_json TEXT,
        last_history_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        last_verified_at TEXT NOT NULL,
        last_sync_at TEXT,
        UNIQUE (user_id, account_key_hash)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS deriv_trading_orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        connection_id INTEGER NOT NULL,
        proposal_id TEXT,
        idempotency_key TEXT NOT NULL,
        contract_id INTEGER,
        symbol TEXT,
        direction TEXT,
        contract_type TEXT,
        stake REAL,
        stop_loss REAL,
        take_profit REAL,
        status TEXT NOT NULL,
        reason TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        signal_key TEXT,
        UNIQUE (user_id, idempotency_key),
        UNIQUE (user_id, proposal_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS deriv_trading_signals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        signal_key TEXT NOT NULL,
        symbol TEXT NOT NULL,
        timeframe TEXT NOT NULL,
        direction TEXT NOT NULL,
        reason TEXT,
        indicators_json TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (user_id, signal_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS deriv_trading_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        event_type TEXT NOT NULL,
        message TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_deriv_trading_orders_user "
    "ON deriv_trading_orders(user_id, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_deriv_trading_events_user "
    "ON deriv_trading_events(user_id, id DESC)",
)

_PG_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS deriv_trading_connections (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        account_key_hash TEXT NOT NULL,
        account_id_enc TEXT NOT NULL,
        token_enc TEXT NOT NULL,
        app_id TEXT,
        auth_method TEXT NOT NULL,
        masked_identifier TEXT NOT NULL,
        display_name TEXT NOT NULL,
        account_type TEXT NOT NULL CHECK (account_type = 'demo'),
        currency TEXT,
        status TEXT NOT NULL DEFAULT 'connected',
        last_error TEXT,
        balance DOUBLE PRECISION,
        balance_updated_at TEXT,
        emergency_stop INTEGER NOT NULL DEFAULT 0,
        running INTEGER NOT NULL DEFAULT 0,
        settings_json TEXT NOT NULL DEFAULT '{}',
        last_signal_json TEXT,
        positions_json TEXT,
        last_history_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        last_verified_at TEXT NOT NULL,
        last_sync_at TEXT,
        UNIQUE (user_id, account_key_hash)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS deriv_trading_orders (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        connection_id BIGINT NOT NULL,
        proposal_id TEXT,
        idempotency_key TEXT NOT NULL,
        contract_id BIGINT,
        symbol TEXT,
        direction TEXT,
        contract_type TEXT,
        stake DOUBLE PRECISION,
        stop_loss DOUBLE PRECISION,
        take_profit DOUBLE PRECISION,
        status TEXT NOT NULL,
        reason TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        signal_key TEXT,
        UNIQUE (user_id, idempotency_key),
        UNIQUE (user_id, proposal_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS deriv_trading_signals (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        signal_key TEXT NOT NULL,
        symbol TEXT NOT NULL,
        timeframe TEXT NOT NULL,
        direction TEXT NOT NULL,
        reason TEXT,
        indicators_json TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (user_id, signal_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS deriv_trading_events (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        event_type TEXT NOT NULL,
        message TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_deriv_trading_orders_user "
    "ON deriv_trading_orders(user_id, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_deriv_trading_events_user "
    "ON deriv_trading_events(user_id, id DESC)",
)

_pg_schema = SchemaInitializer("deriv-trading")


class DerivTradingError(Exception):
    """Safe user-facing error; never carries a token, OTP URL, or raw account ID."""

    def __init__(
        self,
        message: str,
        *,
        state: str = "trading_failed",
        status_code: int = 400,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.state = state
        self.status_code = status_code


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _utc_now() -> float:
    return time.time()


def _timeout() -> float:
    try:
        return min(30.0, max(2.0, float(os.getenv("DERIV_TIMEOUT_SECONDS", "10"))))
    except ValueError:
        return 10.0


def _safe_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _derive_keys(user_id: int, record_key: str, salt: bytes) -> tuple[bytes, bytes]:
    secret = get_auth_secret()
    if isinstance(secret, str):
        secret = secret.encode("utf-8")
    base = hmac.new(
        secret,
        f"deriv-trading:v1:{int(user_id)}:{record_key}".encode("utf-8") + salt,
        hashlib.sha256,
    ).digest()
    return (
        hashlib.sha256(b"deriv-enc:" + base).digest(),
        hashlib.sha256(b"deriv-mac:" + base).digest(),
    )


def encrypt_secret(plaintext: str, *, user_id: int, record_key: str) -> str:
    """Authenticated, keyed encryption for one Deriv credential at rest."""
    salt = os.urandom(16)
    enc_key, mac_key = _derive_keys(user_id, record_key, salt)
    raw = str(plaintext).encode("utf-8")
    keystream = bytearray()
    counter = 0
    while len(keystream) < len(raw):
        keystream.extend(hashlib.sha256(enc_key + counter.to_bytes(4, "big")).digest())
        counter += 1
    ciphertext = bytes(a ^ b for a, b in zip(raw, keystream))
    tag = hmac.new(mac_key, b"deriv-v1" + salt + ciphertext, hashlib.sha256).digest()
    blob = salt + ciphertext + tag
    return "v1:" + base64.urlsafe_b64encode(blob).decode("ascii")


def decrypt_secret(encoded: str, *, user_id: int, record_key: str) -> str:
    """Reverse :func:`encrypt_secret`, refusing tampered or stale-key blobs."""
    try:
        version, blob_b64 = str(encoded).split(":", 1)
        if version != "v1":
            raise ValueError("unknown version")
        blob = base64.urlsafe_b64decode(blob_b64.encode("ascii"))
        if len(blob) < 16 + 32:
            raise ValueError("short blob")
        salt, ciphertext, tag = blob[:16], blob[16:-32], blob[-32:]
    except (ValueError, TypeError, UnicodeDecodeError) as error:
        raise DerivTradingError(
            "The stored Deriv credential cannot be read. Reconnect your demo account.",
            state="credential_unavailable",
            status_code=409,
        ) from error
    enc_key, mac_key = _derive_keys(user_id, record_key, salt)
    expected = hmac.new(mac_key, b"deriv-v1" + salt + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, tag):
        raise DerivTradingError(
            "The stored Deriv credential cannot be verified. Reconnect your demo account.",
            state="credential_unavailable",
            status_code=409,
        )
    keystream = bytearray()
    counter = 0
    while len(keystream) < len(ciphertext):
        keystream.extend(hashlib.sha256(enc_key + counter.to_bytes(4, "big")).digest())
        counter += 1
    return bytes(a ^ b for a, b in zip(ciphertext, keystream)).decode("utf-8")


def _from_deriv_error(error: BaseException, *, default: str = "Deriv request failed.") -> DerivTradingError:
    message = str(error)
    if isinstance(error, DerivError):
        return DerivTradingError(message, state="provider_error", status_code=400)
    if isinstance(error, DerivTradingError):
        return error
    if "timed out" in message.lower():
        return DerivTradingError("Deriv request timed out.", state="timeout", status_code=504)
    if "connection" in message.lower() or "network" in message.lower():
        return DerivTradingError("Deriv connection failed.", state="connection_error", status_code=502)
    return DerivTradingError(default, state="provider_error", status_code=400)


def _is_ambiguous_error(error: DerivTradingError) -> bool:
    text = error.message.lower()
    return any(marker in text for marker in _TRANSPORT_ERROR_MARKERS)


def _is_unique_violation(error: BaseException) -> bool:
    if isinstance(error, sqlite3.IntegrityError):
        return True
    text = str(error).lower()
    return "unique" in text or "duplicate key" in text


def validate_settings(values: dict[str, Any]) -> dict[str, Any]:
    """Clamp and validate user settings; live/real modes are always refused."""
    if not isinstance(values, dict):
        raise DerivTradingError("Enter valid trading settings.", state="invalid_settings")
    forbidden = {"mode", "account_type", "live_authorized", "real", "is_virtual"}
    if any(key in values for key in forbidden):
        raise DerivTradingError(
            "Live and real-account trading are disabled. Only Deriv demo execution is supported.",
            state="live_trading_disabled",
            status_code=403,
        )
    merged = dict(DEFAULT_SETTINGS)
    allowed = set(DEFAULT_SETTINGS)
    for key, value in values.items():
        if key not in allowed:
            continue
        if key == "symbol":
            symbol = str(value or "").strip()
            if not deriv_client._SYMBOL_PATTERN.fullmatch(symbol):
                raise DerivTradingError("Provider does not recognise that symbol.", state="invalid_settings")
            merged[key] = symbol
        elif key == "timeframe":
            timeframe = str(value or "").strip()
            if timeframe not in deriv_client.SUPPORTED_GRANULARITIES:
                raise DerivTradingError("Provider does not support that timeframe.", state="invalid_settings")
            merged[key] = timeframe
        elif key == "duration_unit":
            unit = str(value or "").strip()
            if unit not in _SUPPORTED_DURATION_UNITS:
                raise DerivTradingError("Unsupported contract duration unit.", state="invalid_settings")
            merged[key] = unit
        elif key == "stake_usd":
            stake = _safe_float(value)
            if stake is None or stake <= 0 or stake > DEMO_MAX_STAKE_USD:
                raise DerivTradingError(
                    f"Demo stake must be between 0.01 and {DEMO_MAX_STAKE_USD:.2f} USD.",
                    state="risk_cap_exceeded",
                    status_code=400,
                )
            merged[key] = round(stake, 2)
        elif key == "duration":
            duration = _safe_int(value)
            if duration is None or duration < 1 or duration > 60:
                raise DerivTradingError("Contract duration must be between 1 and 60.", state="invalid_settings")
            merged[key] = duration
        elif key == "multiplier":
            multiplier = _safe_int(value)
            if multiplier is None or multiplier < 10 or multiplier > 1000:
                raise DerivTradingError("Multiplier must be between 10 and 1000.", state="invalid_settings")
            merged[key] = multiplier
        elif key == "max_open_positions":
            count = _safe_int(value)
            if count is None or count < 1 or count > 3:
                raise DerivTradingError("Maximum open positions must be between 1 and 3.", state="invalid_settings")
            merged[key] = count
        elif key == "cycle_seconds":
            cycle = _safe_float(value)
            if cycle is None or cycle < _MIN_CYCLE_SECONDS or cycle > _MAX_CYCLE_SECONDS:
                raise DerivTradingError(
                    f"Cycle interval must be between {_MIN_CYCLE_SECONDS:.0f} and {_MAX_CYCLE_SECONDS:.0f} seconds.",
                    state="invalid_settings",
                )
            merged[key] = round(cycle, 1)
        else:
            ratio = _safe_float(value)
            if ratio is None or ratio <= 0 or ratio > 2.0:
                raise DerivTradingError("Limit order ratios must be between 0 and 2.", state="invalid_settings")
            merged[key] = round(ratio, 2)
    return merged


class DerivDemoSession:
    """One OTP-authenticated, demo-scoped Deriv WebSocket session.

    All calls go through ``request`` with ``req_id`` correlation. The OTP URL
    is held only in memory for the lifetime of this object and is discarded on
    close. ``ws_factory`` and ``rest_fn`` allow deterministic fake transports
    in tests without contacting Deriv.
    """

    def __init__(
        self,
        token: str,
        *,
        app_id: str | None,
        account_id: str,
        rest_fn: Any | None = None,
        ws_factory: Any | None = None,
        timeout: float | None = None,
        pacer: _BucketPacer | None = None,
    ) -> None:
        self._token = token
        self.app_id = app_id
        self.account_id = str(account_id)
        self.timeout = timeout or _timeout()
        self._rest_fn = rest_fn or deriv_client.rest_request_otp
        self._ws_factory = ws_factory
        self._pacer = pacer
        self._transport: Any | None = None
        self._demo_scoped = False
        self._next_req_id = 1
        self._lock = threading.RLock()

    def __enter__(self) -> "DerivDemoSession":
        self.connect()
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def connect(self) -> "DerivDemoSession":
        with self._lock:
            self.close()
            try:
                if self._pacer is not None:
                    self._pacer.before("rest_otp", _REST_OTP_PER_MINUTE)
                otp_url = self._rest_fn(self._token, self.account_id, app_id=self.app_id)
                # Hard gate: refuse anything that is not a demo OTP URL.
                deriv_client.validate_demo_otp_url(otp_url)
            except DerivError as error:
                if "real" in str(error).lower():
                    raise DerivTradingError(
                        "Real-money trading sessions are disabled.",
                        state="real_account_rejected",
                        status_code=403,
                    ) from None
                raise _from_deriv_error(error) from None
            factory = self._ws_factory or (
                lambda url, limit: deriv_client._MiniWebSocket(url, limit, persistent=True)
            )
            transport = factory(otp_url, self.timeout)
            self._transport = transport
            try:
                connect = getattr(transport, "connect", None)
                if callable(connect):
                    connect()
                self._demo_scoped = True
            except Exception:
                self.close()
                raise _from_deriv_error(Exception("Deriv connection failed.")) from None
            return self

    def _assert_demo(self) -> None:
        if not self._demo_scoped or self._transport is None:
            raise DerivTradingError(
                "Deriv demo session is not connected.",
                state="session_unavailable",
                status_code=409,
            )

    def request(self, payload: dict[str, Any], *, allow_reconnect: bool = False) -> dict[str, Any]:
        """Send one request on the demo-scoped socket and await its ``req_id``."""
        with self._lock:
            self._assert_demo()
            req_id = self._next_req_id
            self._next_req_id += 1
            message = dict(payload)
            message["req_id"] = req_id
            if self._pacer is not None:
                bucket, limit = self._pacer.for_message(message)
                self._pacer.before(bucket, limit)
            assert self._transport is not None
            try:
                self._transport.send_json(message)
                while True:
                    text = self._transport.receive_text()
                    try:
                        parsed = json.loads(text)
                    except (ValueError, TypeError) as error:
                        raise DerivTradingError("Deriv response could not be parsed.") from error
                    if not isinstance(parsed, dict):
                        raise DerivTradingError("Deriv response could not be parsed.")
                    if parsed.get("error") or parsed.get("msg_type") == "error":
                        raise DerivTradingError(
                            deriv_client._error_message(parsed),
                            state="provider_rejected",
                            status_code=400,
                        )
                    if parsed.get("req_id") == req_id:
                        return parsed
            except DerivTradingError:
                raise
            except Exception as error:  # noqa: BLE001 - transport failures become safe errors
                safe = _from_deriv_error(error)
                if allow_reconnect and not isinstance(error, DerivTradingError):
                    try:
                        self.connect()
                        return self.request(payload, allow_reconnect=False)
                    except DerivTradingError:
                        pass
                raise safe from None

    def close(self) -> None:
        transport, self._transport = self._transport, None
        self._demo_scoped = False
        if transport is not None:
            try:
                transport.close()
            except Exception:  # noqa: BLE001 - closing must never mask a result
                pass


class DerivDemoTradingService:
    """Per-user Deriv demo connection, risk-guarded cycle engine and audit log."""

    def __init__(
        self,
        user_id: int,
        *,
        rest_fn: Any | None = None,
        ws_factory: Any | None = None,
    ) -> None:
        self.user_id = int(user_id)
        if self.user_id <= 0:
            raise ValueError("Deriv demo trading requires an authenticated user.")
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        # Optional injected transports for deterministic tests; production uses
        # the documented Deriv REST/OTP + demo WebSocket only.
        self._default_rest_fn = rest_fn
        self._default_ws_factory = ws_factory

    # ── storage ──────────────────────────────────────────────────────────

    @contextmanager
    def _connection(self) -> Iterator[Any]:
        if using_postgres():
            connection = connect_postgres()
            try:
                _pg_schema.ensure(_PG_SCHEMA_SQL, connection)
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()
            return
        db_path = resolve_auth_db_path()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                for statement in _SQLITE_SCHEMA_SQL:
                    connection.execute(statement)
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _row(row: Any) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["id"] = int(data["id"])
        data["user_id"] = int(data["user_id"])
        return data

    def _get_connection_row(self) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM deriv_trading_connections "
                "WHERE user_id = ? AND account_type = 'demo' ORDER BY id DESC LIMIT 1",
                (self.user_id,),
            ).fetchone()
        return self._row(row)

    def _log_event(self, event_type: str, message: str) -> None:
        safe = str(message or "")[:400]
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO deriv_trading_events (user_id, event_type, message, created_at) "
                "VALUES (?, ?, ?, ?)",
                (self.user_id, event_type, safe, _timestamp()),
            )
            connection.execute(
                "DELETE FROM deriv_trading_events WHERE user_id = ? AND id NOT IN ("
                "SELECT id FROM deriv_trading_events WHERE user_id = ? ORDER BY id DESC LIMIT 200)",
                (self.user_id, self.user_id),
            )

    def _settings(self, row: dict[str, Any]) -> dict[str, Any]:
        try:
            stored = json.loads(row.get("settings_json") or "{}")
        except (TypeError, ValueError):
            stored = {}
        return validate_settings({**DEFAULT_SETTINGS, **(stored if isinstance(stored, dict) else {})})

    def _last_signal(self, row: dict[str, Any]) -> dict[str, Any] | None:
        try:
            parsed = json.loads(row.get("last_signal_json") or "null")
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None

    def _positions_snapshot(self, row: dict[str, Any]) -> list[dict[str, Any]]:
        try:
            parsed = json.loads(row.get("positions_json") or "[]")
        except (TypeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []

    def _history_snapshot(self, row: dict[str, Any]) -> list[dict[str, Any]]:
        try:
            parsed = json.loads(row.get("last_history_json") or "[]")
        except (TypeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []

    def _public_connection(self, row: dict[str, Any] | None) -> dict[str, Any]:
        if row is None:
            return {}
        return {
            "id": row["id"],
            "masked_identifier": row["masked_identifier"],
            "display_name": row["display_name"],
            "account_type": row["account_type"],
            "currency": row["currency"],
            "auth_method": row["auth_method"],
            "status": row["status"],
            "last_error": row["last_error"],
            "balance": row["balance"],
            "balance_updated_at": row["balance_updated_at"],
            "emergency_stop": bool(row["emergency_stop"]),
            "running": bool(row["running"]),
            "last_verified_at": row["last_verified_at"],
            "last_sync_at": row["last_sync_at"],
        }

    def _decrypt_credentials(self, row: dict[str, Any]) -> tuple[str, str, str | None]:
        record_key = str(row["id"])
        token = decrypt_secret(row["token_enc"], user_id=self.user_id, record_key=record_key)
        account_id = decrypt_secret(row["account_id_enc"], user_id=self.user_id, record_key=record_key)
        if row["account_type"] != "demo":
            raise DerivTradingError(
                "Real-money trading is disabled.",
                state="real_account_rejected",
                status_code=403,
            )
        return token, account_id, row.get("app_id")

    def _open_session(
        self,
        row: dict[str, Any],
        *,
        rest_fn: Any | None = None,
        ws_factory: Any | None = None,
    ) -> DerivDemoSession:
        token, account_id, app_id = self._decrypt_credentials(row)
        return DerivDemoSession(
            token,
            app_id=app_id,
            account_id=account_id,
            rest_fn=rest_fn or self._default_rest_fn,
            ws_factory=ws_factory or self._default_ws_factory,
            pacer=_pacer_for_user(self.user_id),
        )

    # ── connection lifecycle ─────────────────────────────────────────────

    def connect(
        self,
        api_token: str,
        *,
        app_id: str | None = None,
        account_id: str | None = None,
        rest_accounts: Any | None = None,
        rest_otp: Any | None = None,
    ) -> dict[str, Any]:
        """Verify a DEMO account and store its encrypted trade-scoped credential."""
        self.stop()
        token = deriv_client.validate_deriv_token(api_token, app_id=app_id)
        try:
            accounts_fn = rest_accounts or deriv_client.rest_get_accounts
            accounts = accounts_fn(token, app_id=app_id)
        except DerivError as error:
            raise DerivTradingError(
                "Deriv rejected that API token. Create a token with the trade scope.",
                state="authorize_failed",
                status_code=400,
            ) from error
        if not isinstance(accounts, list):
            raise DerivTradingError("Provider response could not be parsed.", state="provider_error")
        demo_accounts = [
            item
            for item in accounts
            if isinstance(item, dict)
            and item.get("account_type") == "demo"
            and str(item.get("status") or "active").lower() == "active"
        ]
        selected: dict[str, Any] | None = None
        if account_id:
            selected = next(
                (item for item in demo_accounts if str(item.get("account_id")) == str(account_id)),
                None,
            )
            if selected is None:
                raise DerivTradingError(
                    "Only Deriv DEMO accounts may be connected for automated trading. "
                    "Real accounts are disabled.",
                    state="real_account_rejected",
                    status_code=403,
                )
        elif demo_accounts:
            selected = demo_accounts[0]
        else:
            raise DerivTradingError(
                "No active Deriv DEMO account was found for this token. "
                "Real accounts are disabled; open a Deriv demo account and try again.",
                state="real_account_rejected",
                status_code=403,
            )
        demo_id = str(selected["account_id"])
        try:
            otp_fn = rest_otp or deriv_client.rest_request_otp
            otp_url = otp_fn(token, demo_id, app_id=app_id)
            deriv_client.validate_demo_otp_url(otp_url)
        except DerivError as error:
            if "real" in str(error).lower():
                raise DerivTradingError(
                    "Deriv did not issue a demo trading session. Real accounts are disabled.",
                    state="real_account_rejected",
                    status_code=403,
                ) from None
            raise DerivTradingError(
                "Deriv did not issue a demo trading session.",
                state="otp_failed",
                status_code=400,
            ) from None
        # The OTP URL is deliberately discarded; each trading operation requests
        # its own fresh OTP URL bound to the demo account.
        del otp_url

        key_hash = hash_token(f"deriv-demo:{self.user_id}:{demo_id}")
        masked = mask_account_identifier(demo_id)
        currency = selected.get("currency")
        now = _timestamp()
        with self._lock, self._connection() as connection:
            existing = connection.execute(
                "SELECT id FROM deriv_trading_connections WHERE user_id = ? AND account_key_hash = ?",
                (self.user_id, key_hash),
            ).fetchone()
            if existing is None:
                connection.execute(
                    "UPDATE deriv_trading_connections SET running = 0 WHERE user_id = ?",
                    (self.user_id,),
                )
                connection.execute(
                    "INSERT INTO deriv_trading_connections "
                    "(user_id, account_key_hash, account_id_enc, token_enc, app_id, auth_method, "
                    " masked_identifier, display_name, account_type, currency, status, emergency_stop, "
                    " running, settings_json, created_at, updated_at, last_verified_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'demo', ?, 'connected', 0, 0, ?, ?, ?, ?)",
                    (
                        self.user_id,
                        key_hash,
                        "",
                        "",
                        app_id or None,
                        "pat" if app_id else "oauth",
                        masked,
                        "Deriv demo account",
                        currency,
                        json.dumps(DEFAULT_SETTINGS),
                        now,
                        now,
                        now,
                    ),
                )
                record_id = int(
                    connection.execute(
                        "SELECT id FROM deriv_trading_connections "
                        "WHERE user_id = ? AND account_key_hash = ?",
                        (self.user_id, key_hash),
                    ).fetchone()["id"]
                )
                account_enc = encrypt_secret(demo_id, user_id=self.user_id, record_key=str(record_id))
                token_enc = encrypt_secret(token, user_id=self.user_id, record_key=str(record_id))
                connection.execute(
                    "UPDATE deriv_trading_connections SET account_id_enc = ?, token_enc = ? WHERE id = ?",
                    (account_enc, token_enc, record_id),
                )
            else:
                record_id = int(existing["id"])
                connection.execute(
                    "UPDATE deriv_trading_connections SET running = 0 WHERE user_id = ?",
                    (self.user_id,),
                )
                connection.execute(
                    "UPDATE deriv_trading_connections "
                    "SET account_id_enc = ?, token_enc = ?, app_id = ?, auth_method = ?, "
                    " currency = ?, status = 'connected', last_error = NULL, "
                    " emergency_stop = 0, updated_at = ?, last_verified_at = ? WHERE id = ?",
                    (
                        encrypt_secret(demo_id, user_id=self.user_id, record_key=str(record_id)),
                        encrypt_secret(token, user_id=self.user_id, record_key=str(record_id)),
                        app_id or None,
                        "pat" if app_id else "oauth",
                        currency,
                        now,
                        now,
                        record_id,
                    ),
                )
        self._log_event("connected", f"Deriv DEMO account {masked} connected (encrypted token).")
        return self.status()

    def disconnect(self) -> dict[str, Any]:
        self.stop()
        with self._lock, self._connection() as connection:
            connection.execute("DELETE FROM deriv_trading_connections WHERE user_id = ?", (self.user_id,))
        self._log_event("disconnected", "Deriv demo connection and encrypted credential removed.")
        return self.status()

    def update_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        settings = validate_settings(values)
        with self._lock, self._connection() as connection:
            cursor = connection.execute(
                "UPDATE deriv_trading_connections SET settings_json = ?, updated_at = ? "
                "WHERE user_id = ? AND account_type = 'demo'",
                (json.dumps(settings), _timestamp(), self.user_id),
            )
            if int(getattr(cursor, "rowcount", 0) or 0) == 0:
                raise DerivTradingError(
                    "Connect a Deriv demo account before changing settings.",
                    state="not_connected",
                    status_code=409,
                )
        self._log_event("settings_updated", "Deriv demo trading settings updated within safety limits.")
        return self.status()

    # ── engine control ───────────────────────────────────────────────────

    def start(self) -> dict[str, Any]:
        with self._lock:
            row = self._get_connection_row()
            if row is None:
                raise DerivTradingError(
                    "Connect a Deriv demo account before starting automated trading.",
                    state="not_connected",
                    status_code=409,
                )
            if row["account_type"] != "demo":
                raise DerivTradingError(
                    "Real-money trading is disabled.",
                    state="real_account_rejected",
                    status_code=403,
                )
            if row["emergency_stop"]:
                raise DerivTradingError(
                    "Emergency stop is active. Clear it explicitly before restarting.",
                    state="emergency_stop_active",
                    status_code=409,
                )
            if self._thread is not None and self._thread.is_alive():
                return self.status()
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._worker,
                name=f"deriv-demo-{self.user_id}",
                daemon=True,
            )
            with self._connection() as connection:
                connection.execute(
                    "UPDATE deriv_trading_connections SET running = 1, status = 'connected', "
                    "last_error = NULL, updated_at = ? WHERE user_id = ?",
                    (_timestamp(), self.user_id),
                )
            self._thread.start()
        self._log_event("engine_started", "Deriv DEMO automation started.")
        return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._stop_event.set()
            thread, self._thread = self._thread, None
            with self._connection() as connection:
                connection.execute(
                    "UPDATE deriv_trading_connections SET running = 0, updated_at = ? "
                    "WHERE user_id = ?",
                    (_timestamp(), self.user_id),
                )
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        return self.status()

    def emergency_stop(self, *, close_positions: bool = False) -> dict[str, Any]:
        self.stop()
        with self._lock, self._connection() as connection:
            connection.execute(
                "UPDATE deriv_trading_connections SET emergency_stop = 1, running = 0, "
                "status = 'emergency_stopped', updated_at = ? WHERE user_id = ?",
                (_timestamp(), self.user_id),
            )
        self._log_event("emergency_stop", "Emergency stop engaged; no new orders may be placed.")
        closed: list[dict[str, Any]] = []
        failures: list[str] = []
        if close_positions:
            try:
                positions = self.sync()["positions"]
                for position in positions:
                    contract_id = _safe_int(position.get("contract_id"))
                    if contract_id is None:
                        continue
                    try:
                        closed.append(self.close_contract(contract_id))
                    except DerivTradingError as error:
                        failures.append(error.message)
            except DerivTradingError as error:
                failures.append(error.message)
        return {**self.status(), "closed_positions": closed, "close_failures": failures}

    def clear_emergency_stop(self) -> dict[str, Any]:
        with self._lock, self._connection() as connection:
            cursor = connection.execute(
                "UPDATE deriv_trading_connections SET emergency_stop = 0, status = 'connected', "
                "updated_at = ? WHERE user_id = ?",
                (_timestamp(), self.user_id),
            )
            if int(getattr(cursor, "rowcount", 0) or 0) == 0:
                raise DerivTradingError(
                    "No Deriv demo connection to resume.",
                    state="not_connected",
                    status_code=409,
                )
        self._log_event("emergency_stop_cleared", "Emergency stop cleared; automation remains paused until started.")
        return self.status()

    def shutdown(self) -> None:
        self.stop()

    def _worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                row = self._get_connection_row()
                if row is None or row["emergency_stop"] or not row["running"]:
                    break
                self.run_cycle()
            except DerivTradingError as error:
                self._record_error(error.message)
                self._log_event("cycle_error", error.message)
            except Exception:  # noqa: BLE001 - never kill the worker with a raw exception
                self._record_error("Deriv demo cycle failed.")
                self._log_event("cycle_error", "Deriv demo cycle failed.")
            settings = self._settings(row or {})
            wait = max(_MIN_CYCLE_SECONDS, min(_MAX_CYCLE_SECONDS, float(settings["cycle_seconds"])))
            if self._stop_event.wait(wait):
                break

    def _record_error(self, message: str) -> None:
        with self._connection() as connection:
            connection.execute(
                "UPDATE deriv_trading_connections SET last_error = ?, status = "
                "CASE WHEN emergency_stop = 1 THEN 'emergency_stopped' ELSE 'error' END, "
                "updated_at = ? WHERE user_id = ?",
                (str(message)[:300], _timestamp(), self.user_id),
            )

    # ── public market data ───────────────────────────────────────────────

    def list_instruments(self, limit: int = 100) -> list[dict[str, Any]]:
        try:
            items = deriv_client.active_symbols()
        except DerivError as error:
            raise _from_deriv_error(error) from error
        return items[: max(1, min(500, int(limit)))]

    def latest_quote(self, symbol: str) -> dict[str, Any]:
        quote = deriv_client.latest_public_tick(symbol)
        if quote["age_seconds"] > MAX_SPOT_AGE_SECONDS:
            raise DerivTradingError(
                "Deriv market data is stale. No order or quote is trusted.",
                state="stale_price",
                status_code=409,
            )
        return quote

    # ── account sync / positions / history ───────────────────────────────

    @staticmethod
    def _normalize_profit_row(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "contract_id": _safe_int(item.get("contract_id")),
            "transaction_id": _safe_int(item.get("transaction_id")),
            "symbol": item.get("underlying_symbol") or item.get("symbol"),
            "contract_type": item.get("contract_type"),
            "buy_price": _safe_float(item.get("buy_price")),
            "sell_price": _safe_float(item.get("sell_price")),
            "profit": _safe_float(item.get("profit")),
            "profit_percentage": _safe_float(item.get("profit_percentage")),
            "status": item.get("status") or ("won" if (_safe_float(item.get("profit")) or 0) > 0 else "lost"),
            "purchase_time": _safe_int(item.get("purchase_time")),
            "sell_time": _safe_int(item.get("sell_time")),
            "shortcode": item.get("shortcode"),
        }

    def sync(self) -> dict[str, Any]:
        row = self._get_connection_row()
        if row is None:
            raise DerivTradingError(
                "Connect a Deriv demo account first.",
                state="not_connected",
                status_code=409,
            )
        with self._open_session(row) as session:
            try:
                balance_resp = session.request({"balance": 1}, allow_reconnect=True)
                portfolio_resp = session.request({"portfolio": 1}, allow_reconnect=True)
                profit_resp = session.request(
                    {"profit_table": 1, "description": 1, "limit": 50, "sort": "DESC"},
                    allow_reconnect=True,
                )
            except DerivTradingError as error:
                self._record_error(error.message)
                self._log_event("sync_error", error.message)
                raise
        balance_data = balance_resp.get("balance") if isinstance(balance_resp, dict) else None
        balance = _safe_float(balance_data.get("balance")) if isinstance(balance_data, dict) else None
        currency = (
            str(balance_data.get("currency") or row.get("currency") or "").strip() or None
            if isinstance(balance_data, dict)
            else row.get("currency")
        )
        contracts = (
            (portfolio_resp.get("portfolio") or {}).get("contracts")
            if isinstance(portfolio_resp, dict) and isinstance(portfolio_resp.get("portfolio"), dict)
            else []
        )
        positions = [item for item in contracts if isinstance(item, dict)] if isinstance(contracts, list) else []
        for position in positions:
            contract_id = _safe_int(position.get("contract_id"))
            if contract_id is None:
                continue
            try:
                with self._open_session(row) as detail_session:
                    detail = detail_session.request(
                        {"proposal_open_contract": 1, "contract_id": contract_id}
                    ).get("proposal_open_contract")
                if isinstance(detail, dict):
                    position.update(
                        {
                            "status": detail.get("status", position.get("status")),
                            "bid_price": detail.get("bid_price"),
                            "profit": detail.get("profit"),
                            "is_valid_to_sell": detail.get("is_valid_to_sell"),
                            "is_valid_to_cancel": detail.get("is_valid_to_cancel"),
                            "limit_order": detail.get("limit_order"),
                        }
                    )
            except DerivTradingError:
                continue
        transactions = (
            (profit_resp.get("profit_table") or {}).get("transactions")
            if isinstance(profit_resp, dict) and isinstance(profit_resp.get("profit_table"), dict)
            else []
        )
        history = [
            self._normalize_profit_row(item) for item in transactions if isinstance(item, dict)
        ] if isinstance(transactions, list) else []
        known_contracts = {_safe_int(item.get("contract_id")) for item in positions}
        known_contracts.discard(None)
        now = _timestamp()
        with self._lock, self._connection() as connection:
            connection.execute(
                "UPDATE deriv_trading_connections SET balance = ?, currency = COALESCE(?, currency), "
                "balance_updated_at = ?, last_sync_at = ?, last_error = NULL, "
                "status = CASE WHEN emergency_stop = 1 THEN 'emergency_stopped' ELSE 'connected' END, "
                "positions_json = ?, last_history_json = ?, updated_at = ? WHERE user_id = ?",
                (
                    balance,
                    currency,
                    now if balance is not None else None,
                    now,
                    json.dumps(positions),
                    json.dumps(history),
                    now,
                    self.user_id,
                ),
            )
            for contract_id in known_contracts:
                connection.execute(
                    "UPDATE deriv_trading_orders SET status = 'open', updated_at = ? "
                    "WHERE user_id = ? AND contract_id = ? AND status = 'pending'",
                    (now, self.user_id, contract_id),
                )
            for item in history:
                contract_id = item.get("contract_id")
                if contract_id is None:
                    continue
                connection.execute(
                    "UPDATE deriv_trading_orders SET status = ?, updated_at = ? "
                    "WHERE user_id = ? AND contract_id = ? AND status IN ('open', 'pending')",
                    (str(item.get("status") or "closed"), now, self.user_id, contract_id),
                )
        return {
            "balance": balance,
            "currency": currency,
            "positions": positions,
            "history": history,
            "synced_at": now,
        }

    def get_positions(self) -> list[dict[str, Any]]:
        return self._positions_snapshot(self._get_connection_row() or {})

    def get_history(self, limit: int = 50) -> dict[str, Any]:
        row = self._get_connection_row() or {}
        return {
            "source": "Deriv DEMO account (broker-confirmed)",
            "transactions": self._history_snapshot(row)[: max(1, min(200, int(limit)))],
            "orders": self.list_orders(limit=limit),
        }

    def list_orders(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT id, connection_id, proposal_id, idempotency_key, contract_id, symbol, "
                "direction, contract_type, stake, stop_loss, take_profit, status, reason, "
                "created_at, updated_at, signal_key FROM deriv_trading_orders "
                "WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (self.user_id, max(1, min(200, int(limit)))),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT event_type, message, created_at FROM deriv_trading_events "
                "WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (self.user_id, max(1, min(200, int(limit)))),
            ).fetchall()
        return [dict(row) for row in rows]

    # ── position management ──────────────────────────────────────────────

    def _find_portfolio_contract(self, session: DerivDemoSession, contract_id: int) -> dict[str, Any]:
        response = session.request({"portfolio": 1}, allow_reconnect=True)
        portfolio = response.get("portfolio") or {}
        contracts = portfolio.get("contracts") if isinstance(portfolio, dict) else []
        for item in contracts if isinstance(contracts, list) else []:
            if isinstance(item, dict) and _safe_int(item.get("contract_id")) == contract_id:
                return item
        raise DerivTradingError(
            "That Deriv demo contract is not open.",
            state="contract_not_found",
            status_code=404,
        )

    def close_contract(self, contract_id: int) -> dict[str, Any]:
        cid = _safe_int(contract_id)
        if cid is None or cid <= 0:
            raise DerivTradingError("Enter a valid contract ID.", state="invalid_contract")
        row = self._get_connection_row()
        if row is None or row["account_type"] != "demo":
            raise DerivTradingError("Connect a Deriv demo account first.", state="not_connected", status_code=409)
        with self._open_session(row) as session:
            item = self._find_portfolio_contract(session, cid)
            action = "sell" if int(item.get("is_valid_to_sell") or 0) == 1 else None
            if action is None and int(item.get("is_valid_to_cancel") or 0) == 1:
                action = "cancel"
            if action is None:
                raise DerivTradingError(
                    "Deriv does not allow closing this contract right now.",
                    state="contract_not_closeable",
                    status_code=409,
                )
            payload = {"sell": cid, "price": 0} if action == "sell" else {"cancel": cid}
            # One attempt only: on transport failure reconcile before any resend.
            try:
                response = session.request(payload)
            except DerivTradingError as error:
                if not _is_ambiguous_error(error):
                    raise
                statement = session.request(
                    {"statement": 1, "action_type": "sell", "description": 1, "limit": 20},
                    allow_reconnect=True,
                )
                transactions = (statement.get("statement") or {}).get("transactions") or []
                for tx in transactions:
                    if isinstance(tx, dict) and _safe_int(tx.get("contract_id")) == cid:
                        self.sync()
                        return {"contract_id": cid, "action": action, "status": "reconciled"}
                raise DerivTradingError(
                    "Deriv close result is uncertain. Use Sync to reconcile before retrying.",
                    state="uncertain_close",
                    status_code=504,
                ) from None
            receipt = response.get(action) or {}
            self.sync()
            self._log_event("position_closed", f"Deriv demo contract {cid} closed via {action}.")
            return {
                "contract_id": cid,
                "action": action,
                "sold_for": _safe_float(receipt.get("sold_for")),
                "balance_after": _safe_float(receipt.get("balance_after")),
                "transaction_id": _safe_int(receipt.get("transaction_id")),
            }

    def update_limit_orders(
        self,
        contract_id: int,
        *,
        stop_loss: Any = None,
        take_profit: Any = None,
    ) -> dict[str, Any]:
        cid = _safe_int(contract_id)
        if cid is None or cid <= 0:
            raise DerivTradingError("Enter a valid contract ID.", state="invalid_contract")
        if stop_loss is None and take_profit is None:
            raise DerivTradingError("Provide a stop loss or take profit amount.", state="invalid_settings")
        limit_order: dict[str, float | None] = {}
        for key, value in (("stop_loss", stop_loss), ("take_profit", take_profit)):
            if value is None:
                continue
            if isinstance(value, str) and value.strip().lower() == "null":
                limit_order[key] = None
                continue
            number = _safe_float(value)
            if number is None or number <= 0 or number > DEMO_MAX_STAKE_USD * 2:
                raise DerivTradingError(
                    f"Limit order amounts must be positive and at most {DEMO_MAX_STAKE_USD * 2:.2f} USD.",
                    state="risk_cap_exceeded",
                )
            limit_order[key] = round(number, 2)
        row = self._get_connection_row()
        if row is None or row["account_type"] != "demo":
            raise DerivTradingError("Connect a Deriv demo account first.", state="not_connected", status_code=409)
        with self._open_session(row) as session:
            item = self._find_portfolio_contract(session, cid)
            if str(item.get("contract_type") or "") not in _LIMIT_ORDER_CONTRACTS:
                raise DerivTradingError(
                    "Deriv stop-loss / take-profit orders are supported only on multiplier and accumulator contracts.",
                    state="limit_order_unsupported",
                    status_code=409,
                )
            response = session.request(
                {"contract_update": 1, "contract_id": cid, "limit_order": limit_order}
            )
        self.sync()
        self._log_event("limit_order_updated", f"Deriv demo contract {cid} limit order updated.")
        return {"contract_id": cid, "limit_order": response.get("contract_update") or limit_order}

    # ── automated cycle ──────────────────────────────────────────────────

    @staticmethod
    def _statement_buy_transactions(response: dict[str, Any]) -> list[dict[str, Any]]:
        statement = response.get("statement") or {}
        transactions = statement.get("transactions") if isinstance(statement, dict) else None
        return [item for item in transactions if isinstance(item, dict)] if isinstance(transactions, list) else []

    @staticmethod
    def _matches_intent(tx: dict[str, Any], symbol: str, stake: float, contract_type: str) -> bool:
        if str(tx.get("action_type") or "buy").lower() != "buy":
            return False
        shortcode = str(tx.get("shortcode") or "")
        if symbol not in shortcode and str(tx.get("underlying_symbol") or "") != symbol:
            return False
        if contract_type not in shortcode and str(tx.get("contract_type") or "") != contract_type:
            return False
        amount = _safe_float(tx.get("amount"))
        if amount is not None and abs(amount - stake) > 0.011:
            return False
        tx_time = _safe_int(tx.get("transaction_time"))
        if tx_time is not None and abs(time.time() - tx_time) > 180:
            return False
        return True

    def _record_order(self, **fields: Any) -> int:
        now = _timestamp()
        with self._connection() as connection:
            cursor = connection.execute(
                "INSERT INTO deriv_trading_orders "
                "(user_id, connection_id, proposal_id, idempotency_key, contract_id, symbol, "
                " direction, contract_type, stake, stop_loss, take_profit, status, reason, "
                " created_at, updated_at, signal_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    self.user_id,
                    fields["connection_id"],
                    fields.get("proposal_id"),
                    fields["idempotency_key"],
                    fields.get("contract_id"),
                    fields.get("symbol"),
                    fields.get("direction"),
                    fields.get("contract_type"),
                    fields.get("stake"),
                    fields.get("stop_loss"),
                    fields.get("take_profit"),
                    fields["status"],
                    fields.get("reason"),
                    now,
                    now,
                    fields.get("signal_key"),
                ),
            )
            return int(cursor.lastrowid)

    def _update_order(self, order_id: int, *, status: str, reason: str | None = None, contract_id: int | None = None) -> None:
        with self._connection() as connection:
            connection.execute(
                "UPDATE deriv_trading_orders SET status = ?, reason = ?, contract_id = COALESCE(?, contract_id), "
                "updated_at = ? WHERE id = ? AND user_id = ?",
                (status, reason, contract_id, _timestamp(), order_id, self.user_id),
            )

    def run_cycle(
        self,
        *,
        rest_fn: Any | None = None,
        ws_factory: Any | None = None,
        candles_fn: Any | None = None,
        public_request_fn: Any | None = None,
    ) -> dict[str, Any]:
        """One guarded signal -> proposal -> demo buy -> reconcile cycle."""
        with self._lock:
            row = self._get_connection_row()
            if row is None or row["account_type"] != "demo":
                return {"status": "not_connected", "placed": False}
            if row["emergency_stop"]:
                return {"status": "emergency_stopped", "placed": False}
            settings = self._settings(row)
            symbol = settings["symbol"]
            timeframe = settings["timeframe"]
            stake = float(settings["stake_usd"])
            if stake > DEMO_MAX_STAKE_USD:
                return {"status": "risk_cap_exceeded", "placed": False}
            direction_signal: dict[str, Any] | None = None
            try:
                with self._open_session(row, rest_fn=rest_fn, ws_factory=ws_factory) as session:
                    # 1. Reconcile account state before considering a new entry.
                    balance_resp = session.request({"balance": 1}, allow_reconnect=True)
                    portfolio_resp = session.request({"portfolio": 1}, allow_reconnect=True)
                    statement_before = session.request(
                        {"statement": 1, "action_type": "buy", "description": 1, "limit": 25},
                        allow_reconnect=True,
                    )
                    balance = _safe_float((balance_resp.get("balance") or {}).get("balance"))
                    if balance is None or balance <= stake:
                        return {"status": "insufficient_balance", "placed": False}
                    open_contracts = (portfolio_resp.get("portfolio") or {}).get("contracts") or []
                    if len(open_contracts) >= int(settings["max_open_positions"]):
                        return {"status": "max_open_positions", "placed": False}
                    buy_txs = self._statement_buy_transactions(statement_before)
                    recorded_contract_ids = {
                        _safe_int(item["contract_id"])
                        for item in self.list_orders(limit=100)
                        if _safe_int(item.get("contract_id")) is not None
                    }
                    unreconciled = [
                        tx
                        for tx in buy_txs
                        if _safe_int(tx.get("contract_id")) not in recorded_contract_ids
                        and self._matches_intent(tx, symbol, stake, "MULTUP")
                    ]
                    if unreconciled:
                        self._log_event(
                            "duplicate_order_blocked",
                            "An unrecorded recent Deriv buy was found in the statement; new entries are paused.",
                        )
                        return {"status": "uncertain_buy_reconciliation", "placed": False}

                    # 2. Fresh candles -> existing rule-based strategy engine.
                    candles_fn = candles_fn or deriv_client.request_candles
                    result = candles_fn(symbol, timeframe, "1mo")
                    frame = result.frame.copy()
                    if len(frame) < 30:
                        return {"status": "insufficient_data", "placed": False}
                    last_epoch = int(frame.index[-1].timestamp())
                    if time.time() - last_epoch > MAX_CANDLE_AGE_SECONDS:
                        self._log_event("stale_data", "Candle data was stale; no demo order was sent.")
                        return {"status": "stale_price", "placed": False}
                    frame["time"] = [int(ts.timestamp()) for ts in frame.index]
                    strategy_settings = mt5_trading.TradingSettings(
                        symbol=symbol,
                        timeframe=timeframe,
                        magic=DERIV_DEMO_MAGIC,
                    )
                    direction_signal = mt5_strategy.generate_signal(
                        frame,
                        symbol=symbol,
                        timeframe=timeframe,
                        mode="demo",
                        settings=strategy_settings,
                    )
                    if direction_signal is None:
                        self._save_signal(row["id"], None)
                        return {"status": "waiting_for_signal", "placed": False}
                    signal_key = str(direction_signal["signal_key"])
                    if not self._reserve_signal(row["id"], direction_signal, symbol, timeframe):
                        return {"status": "duplicate_signal", "placed": False}

                    # 3. Fresh public spot check before requesting a price proposal.
                    public_request = public_request_fn or deriv_client._request
                    tick = deriv_client.latest_public_tick(symbol, request_fn=public_request)
                    if tick["age_seconds"] > MAX_SPOT_AGE_SECONDS:
                        self._log_event("stale_data", "Spot quote was stale; no demo order was sent.")
                        return {"status": "stale_price", "placed": False}

                    contract_type = "MULTUP" if direction_signal["direction"] == "buy" else "MULTDOWN"
                    stop_loss = round(stake * float(settings["stop_loss_ratio"]), 2)
                    take_profit = round(stake * float(settings["take_profit_ratio"]), 2)
                    proposal_payload = {
                        "proposal": 1,
                        "amount": stake,
                        "basis": "stake",
                        "contract_type": contract_type,
                        "currency": row.get("currency") or "USD",
                        "duration": int(settings["duration"]),
                        "duration_unit": settings["duration_unit"],
                        "limit_order": {"stop_loss": stop_loss, "take_profit": take_profit},
                        "multiplier": int(settings["multiplier"]),
                        "underlying_symbol": symbol,
                    }
                    proposal_resp = session.request(proposal_payload, allow_reconnect=True)
                    proposal = proposal_resp.get("proposal") or {}
                    proposal_id = str(proposal.get("id") or "").strip()
                    ask_price = _safe_float(proposal.get("ask_price"))
                    spot_time = _safe_int(proposal.get("spot_time"))
                    if (
                        not proposal_id
                        or ask_price is None
                        or ask_price <= 0
                        or ask_price > stake + 1e-6
                        or spot_time is None
                        or abs(time.time() - spot_time) > MAX_SPOT_AGE_SECONDS
                    ):
                        self._log_event("proposal_rejected", "Deriv proposal price or spot was invalid or stale.")
                        return {"status": "stale_price", "placed": False}

                    # 4. Persist the intent BEFORE sending buy (unique proposal + idempotency key).
                    idempotency_key = uuid.uuid4().hex
                    try:
                        order_id = self._record_order(
                            connection_id=row["id"],
                            proposal_id=proposal_id,
                            idempotency_key=idempotency_key,
                            symbol=symbol,
                            direction=direction_signal["direction"],
                            contract_type=contract_type,
                            stake=stake,
                            stop_loss=stop_loss,
                            take_profit=take_profit,
                            status="pending",
                            signal_key=signal_key,
                        )
                    except Exception as error:  # noqa: BLE001 - unique constraint might be PG or SQLite
                        if _is_unique_violation(error):
                            return {"status": "duplicate_order_blocked", "placed": False}
                        raise

                    sent_at = _utc_now()
                    try:
                        buy_resp = session.request(
                            {
                                "buy": proposal_id,
                                "price": ask_price,
                                "passthrough": {"chattrader_order": idempotency_key},
                            }
                        )
                    except DerivTradingError as error:
                        if not _is_ambiguous_error(error):
                            self._update_order(order_id, status="failed", reason=error.message)
                            self._log_event("order_rejected", f"Deriv demo buy rejected: {error.message}")
                            return {"status": "order_rejected", "placed": False, "error": error.message}
                        # Ambiguous outcome: never blindly resend. Reconcile via statement.
                        try:
                            after = session.request(
                                {"statement": 1, "action_type": "buy", "description": 1, "limit": 25},
                                allow_reconnect=True,
                            )
                            matching = [
                                tx
                                for tx in self._statement_buy_transactions(after)
                                if _safe_int(tx.get("transaction_time") or 0) >= int(sent_at) - 10
                                and self._matches_intent(tx, symbol, stake, contract_type)
                            ]
                            if matching:
                                cid = _safe_int(matching[0].get("contract_id"))
                                self._update_order(order_id, status="open", contract_id=cid, reason="reconciled")
                                self.sync()
                                self._log_event("order_reconciled", f"Deriv demo buy reconciled (contract {cid}).")
                                return {"status": "reconciled", "placed": True, "contract_id": cid}
                        except DerivTradingError:
                            pass
                        self._update_order(order_id, status="failed_uncertain", reason=error.message)
                        self._record_error("Deriv buy outcome is uncertain; reconcile with Sync before retrying.")
                        self._log_event("uncertain_order", "Deriv demo buy outcome uncertain; no automatic resend.")
                        return {"status": "uncertain_order", "placed": False, "error": error.message}

                    buy = buy_resp.get("buy") or {}
                    contract_id = _safe_int(buy.get("contract_id"))
                    if contract_id is None:
                        self._update_order(order_id, status="failed_uncertain", reason="Missing contract ID")
                        return {"status": "uncertain_order", "placed": False}
                    self._update_order(order_id, status="open", contract_id=contract_id)
                    if _safe_float(buy.get("balance_after")) is not None:
                        with self._connection() as connection:
                            connection.execute(
                                "UPDATE deriv_trading_connections SET balance = ?, balance_updated_at = ?, "
                                "last_error = NULL, status = 'connected', updated_at = ? WHERE user_id = ?",
                                (_safe_float(buy.get("balance_after")), _timestamp(), _timestamp(), self.user_id),
                            )
                    self._log_event(
                        "order_placed",
                        f"Deriv DEMO {contract_type} contract {contract_id} on {symbol}, "
                        f"stake {stake:.2f}, SL {stop_loss:.2f}, TP {take_profit:.2f}.",
                    )
                    return {
                        "status": "order_placed",
                        "placed": True,
                        "contract_id": contract_id,
                        "proposal_id": proposal_id,
                        "direction": direction_signal["direction"],
                        "contract_type": contract_type,
                        "stake": stake,
                        "stop_loss": stop_loss,
                        "take_profit": take_profit,
                        "signal": direction_signal,
                    }
            except DerivTradingError as error:
                self._record_error(error.message)
                self._log_event("cycle_error", error.message)
                return {"status": "error", "placed": False, "error": error.message}
            except Exception:  # noqa: BLE001 - never leak raw exceptions to the UI
                self._record_error("Deriv demo cycle failed.")
                self._log_event("cycle_error", "Deriv demo cycle failed.")
                return {"status": "error", "placed": False, "error": "Deriv demo cycle failed."}

    def _reserve_signal(
        self,
        connection_id: int,
        signal: dict[str, Any],
        symbol: str,
        timeframe: str,
    ) -> bool:
        try:
            with self._connection() as connection:
                connection.execute(
                    "INSERT INTO deriv_trading_signals "
                    "(user_id, signal_key, symbol, timeframe, direction, reason, indicators_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        self.user_id,
                        signal["signal_key"],
                        symbol,
                        timeframe,
                        signal["direction"],
                        signal.get("reason"),
                        json.dumps(signal.get("indicators") or {}),
                        _timestamp(),
                    ),
                )
        except sqlite3.IntegrityError:
            return False
        self._save_signal(connection_id, signal)
        return True

    def _save_signal(self, connection_id: int, signal: dict[str, Any] | None) -> None:
        with self._connection() as connection:
            connection.execute(
                "UPDATE deriv_trading_connections SET last_signal_json = ?, updated_at = ? "
                "WHERE user_id = ? AND id = ?",
                (json.dumps(signal) if signal else None, _timestamp(), self.user_id, connection_id),
            )

    def status(self) -> dict[str, Any]:
        row = self._get_connection_row()
        if row is None:
            return {
                "connected": False,
                "connection_state": "disconnected",
                "engine_state": "idle",
                "account_type": None,
                "masked_identifier": None,
                "display_name": None,
                "currency": None,
                "balance": None,
                "balance_updated_at": None,
                "last_sync_at": None,
                "last_error": None,
                "emergency_stop": False,
                "running": False,
                "live_trading_enabled": False,
                "real_account_execution": "disabled",
                "demo_only": True,
                "max_stake_usd": DEMO_MAX_STAKE_USD,
                "settings": dict(DEFAULT_SETTINGS),
                "positions": [],
                "last_signal": None,
                "recent_events": [],
                "orders_count": 0,
            }
        connection = self._public_connection(row)
        emergency = bool(row["emergency_stop"])
        running = bool(row["running"]) and self._thread is not None and self._thread.is_alive()
        if emergency:
            connection_state, engine_state = "emergency_stopped", "emergency_stopped"
        elif row["last_error"] and row["status"] == "error":
            connection_state, engine_state = "error", "paused"
        elif running:
            connection_state, engine_state = "connected", "running"
        else:
            connection_state, engine_state = "connected", "paused"
        return {
            "connected": True,
            "connection_state": connection_state,
            "engine_state": engine_state,
            "account_type": row["account_type"],
            "masked_identifier": row["masked_identifier"],
            "display_name": row["display_name"],
            "currency": row["currency"],
            "auth_method": row["auth_method"],
            "balance": connection["balance"],
            "balance_updated_at": connection["balance_updated_at"],
            "last_verified_at": connection["last_verified_at"],
            "last_sync_at": connection["last_sync_at"],
            "last_error": connection["last_error"],
            "emergency_stop": emergency,
            "running": running,
            "live_trading_enabled": False,
            "real_account_execution": "disabled",
            "demo_only": True,
            "max_stake_usd": DEMO_MAX_STAKE_USD,
            "max_spot_age_seconds": MAX_SPOT_AGE_SECONDS,
            "settings": self._settings(row),
            "positions": self._positions_snapshot(row),
            "last_signal": self._last_signal(row),
            "recent_events": self.list_events(limit=20),
            "orders_count": len(self.list_orders(limit=200)),
        }


_services_lock = threading.RLock()
_services: dict[tuple[object, int], DerivDemoTradingService] = {}
_shutdown_hook_registered = False


def get_deriv_demo_service(user_id: int) -> DerivDemoTradingService:
    """Return the isolated Deriv demo service for one authenticated user."""
    numeric_id = int(user_id)
    if numeric_id <= 0:
        raise ValueError("Deriv demo trading requires an authenticated user.")
    prefix: object = database_key() if using_postgres() else str(resolve_auth_db_path())
    key = (prefix, numeric_id)
    with _services_lock:
        service = _services.get(key)
        if service is None:
            service = DerivDemoTradingService(numeric_id)
            _services[key] = service
        return service


def shutdown_deriv_demo_services() -> None:
    """Stop all background demo engines without resetting any stored data."""
    with _services_lock:
        services = tuple(_services.values())
    for service in services:
        service.shutdown()


def reset_deriv_demo_state() -> None:
    """Test helper: forget cached services (never deletes stored rows)."""
    with _services_lock:
        _services.clear()
    with _pacers_lock:
        _user_pacers.clear()
