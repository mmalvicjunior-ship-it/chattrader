"""Deriv official API client: public read-only market data + REST auth helpers.

Official docs: https://developers.deriv.com/llms.txt
Public endpoint: wss://api.derivws.com/trading/v1/options/ws/public
REST base: https://api.derivws.com

Public candle/tick/instrument calls are unauthenticated and never accept a
token. Authenticated account recognition uses the documented REST
``GET /trading/v1/options/accounts`` and OTP-URL flow (Bearer OAuth2 or PAT
with ``Deriv-App-ID``); no legacy ``authorize`` WebSocket handshake is used.
All network I/O uses the Python standard library so no extra dependency is
required. Trading execution lives in ``app.services.deriv_trading``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import socket
import ssl
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import pandas as pd

DERIV_REST_BASE_URL = "https://api.derivws.com"
DERIV_ACCOUNTS_URL = f"{DERIV_REST_BASE_URL}/trading/v1/options/accounts"
DERIV_PUBLIC_WS_URL = "wss://api.derivws.com/trading/v1/options/ws/public"
DERIV_DEMO_WS_PATH = "/trading/v1/options/ws/demo"
DERIV_REAL_WS_PATH = "/trading/v1/options/ws/real"
PROBE_SYMBOL = "R_50"
PROBE_INTERVAL = "1d"
PROBE_RANGE = "1d"

SUPPORTED_GRANULARITIES = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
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

MAX_CANDLES = 5000
MIN_CANDLE_COUNT = 30
MIN_REQUEST_INTERVAL_SECONDS = 0.4
MAX_FRAME_BYTES = 8 * 1024 * 1024
LIVE_STALE_AFTER_SECONDS = 30
MAX_SEEN_TICKS = 1000
MAX_REQUEST_ATTEMPTS = 2
REQUEST_RETRY_BACKOFF_SECONDS = 0.2
RETRYABLE_REQUEST_ERRORS = frozenset(
    {
        "Provider request timed out.",
        "Provider network error.",
        "Provider connection closed.",
    }
)
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

SUPPORTED_MARKETS = [
    "Synthetic indices",
    "Forex/CFD",
    "Indices",
    "Commodities",
    "Crypto/CFD",
]
SUPPORTED_TIMEFRAMES = list(SUPPORTED_GRANULARITIES)
SUPPORTED_TIMEFRAMES.extend(["1wk", "1mo"])

# Live ticks are meaningful only for provider-issued candle widths. Weekly and
# monthly candles are locally aggregated and must not be updated tick-by-tick.
LIVE_TICK_INTERVALS = tuple(SUPPORTED_GRANULARITIES)

_SYMBOL_PATTERN = re.compile(r"^[A-Za-z0-9_]{2,30}$")


class DerivError(ValueError):
    """A short, non-sensitive public-data failure suitable for the UI."""


@dataclass(frozen=True)
class DerivCandleResult:
    """Normalised candles plus the requested/received counts."""

    frame: pd.DataFrame
    requested_count: int
    received_count: int


@dataclass(frozen=True)
class LiveTick:
    """One validated public tick from the documented ``ticks`` stream."""

    symbol: str
    epoch: int
    quote: float
    bid: float | None
    ask: float | None
    received_at: str


def _timeout() -> float:
    try:
        return max(2.0, float(os.getenv("MARKET_DATA_TIMEOUT_SECONDS", "10")))
    except ValueError:
        return 10.0


def safe_error(error: BaseException) -> str:
    """Return a short public reason without URLs, tokens, or provider details."""
    if isinstance(error, DerivError):
        return str(error)
    if isinstance(error, (socket.timeout, TimeoutError)):
        return "Provider request timed out."
    if isinstance(error, (OSError, ssl.SSLError)):
        return "Provider network error."
    if isinstance(error, (ValueError, json.JSONDecodeError)):
        return "Provider response could not be parsed."
    return "Provider request failed."


def _error_message(payload: dict[str, Any]) -> str:
    error = payload.get("error") or {}
    if not isinstance(error, dict):
        return "Provider rejected the request."
    code = str(error.get("code") or error.get("message") or "").lower()
    if "rate" in code or "limit" in code:
        return "Provider rate limit reached."
    if "token" in code or "unauthorized" in code or "auth" in code:
        return "Provider rejected the credential."
    if "permission" in code or "scope" in code or "forbidden" in code:
        return "Provider credential lacks the required permission."
    if "insufficient" in code or "balance" in code:
        return "Provider account has insufficient balance."
    if "symbol" in code or "contract" in code:
        return "Provider does not recognise that symbol."
    if "validation" in code or "invalid" in code or "input" in code:
        return "Provider rejected the request."
    if "closed" in code or "suspended" in code:
        return "Provider market is currently closed."
    return "Provider rejected the request."


def _rest_json(
    method: str,
    path: str,
    *,
    token: str,
    app_id: str | None = None,
    timeout: float | None = None,
    opener: Any | None = None,
) -> dict[str, Any]:
    """One documented REST request with Bearer auth (and App ID for PATs)."""
    url = path if path.startswith("https://") else f"{DERIV_REST_BASE_URL}{path}"
    if not url.startswith(f"{DERIV_REST_BASE_URL}/"):
        raise DerivError("Provider endpoint is not valid.")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if app_id:
        headers["Deriv-App-ID"] = app_id
    if method == "POST":
        headers["Content-Type"] = "application/json"
    request = Request(url, method=method, headers=headers, data=b"{}" if method == "POST" else None)
    try:
        if opener is not None:
            response = opener(request, timeout=timeout or _timeout())
        else:
            with urlopen(request, timeout=timeout or _timeout()) as opened:
                return _parse_rest_body(opened.read())
        return _parse_rest_body(response.read())
    except HTTPError as error:
        try:
            _parse_rest_body(error.read())
        except DerivError:
            pass
        status = int(getattr(error, "code", 0) or 0)
        if status == 401:
            raise DerivError("Provider rejected the credential.") from None
        if status == 403:
            raise DerivError("Provider credential lacks the required permission.") from None
        if status == 429:
            raise DerivError("Provider rate limit reached.") from None
        raise DerivError("Provider rejected the request.") from None
    except (socket.timeout, TimeoutError) as error:
        raise DerivError("Provider request timed out.") from error
    except (URLError, OSError, ssl.SSLError) as error:
        raise DerivError("Provider network error.") from error


def _parse_rest_body(raw: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        raise DerivError("Provider response could not be parsed.") from error
    if not isinstance(parsed, dict):
        raise DerivError("Provider response could not be parsed.")
    errors = parsed.get("errors")
    if isinstance(errors, list) and errors:
        first = errors[0] if isinstance(errors[0], dict) else {}
        message = str(first.get("code") or first.get("message") or "").lower()
        if "token" in message or "unauthorized" in message:
            raise DerivError("Provider rejected the credential.")
        if "permission" in message or "scope" in message or "forbidden" in message:
            raise DerivError("Provider credential lacks the required permission.")
        if "rate" in message or "limit" in message:
            raise DerivError("Provider rate limit reached.")
        raise DerivError("Provider rejected the request.")
    return parsed


def validate_deriv_token(token: str, *, app_id: str | None = None) -> str:
    """Validate a PAT/OAuth Bearer token without ever echoing it."""
    text = str(token or "").strip()
    if not text or len(text) > 512 or any(ch.isspace() or ord(ch) < 0x20 for ch in text):
        raise DerivError("Enter a valid Deriv API token.")
    if app_id is not None and app_id:
        app = str(app_id).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", app):
            raise DerivError("Enter a valid Deriv App ID.")
    return text


def rest_get_accounts(
    token: str,
    *,
    app_id: str | None = None,
    opener: Any | None = None,
) -> list[dict[str, Any]]:
    """Call GET /trading/v1/options/accounts (trade scope required)."""
    validate_deriv_token(token, app_id=app_id)
    payload = _rest_json("GET", DERIV_ACCOUNTS_URL, token=token, app_id=app_id, opener=opener)
    data = payload.get("data")
    if not isinstance(data, list):
        raise DerivError("Provider response could not be parsed.")
    accounts: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        account_id = str(item.get("account_id") or "").strip()
        account_type = str(item.get("account_type") or "").strip().lower()
        if not account_id or account_type not in {"demo", "real"}:
            continue
        accounts.append(
            {
                "account_id": account_id,
                "account_type": account_type,
                "currency": str(item.get("currency") or "").strip() or None,
                "balance": item.get("balance"),
                "status": str(item.get("status") or "").strip() or None,
                "group": str(item.get("group") or "").strip() or None,
            }
        )
    return accounts


def validate_demo_otp_url(url: str) -> str:
    """Require a genuine authenticated Deriv DEMO OTP WebSocket URL."""
    parsed = urlparse(str(url or ""))
    if parsed.path == DERIV_REAL_WS_PATH or DERIV_REAL_WS_PATH in parsed.path:
        raise DerivError("Real-money trading sessions are disabled.")
    if (
        parsed.scheme != "wss"
        or parsed.hostname != "api.derivws.com"
        or parsed.path != DERIV_DEMO_WS_PATH
        or not parsed.query
        or "otp=" not in parsed.query
    ):
        raise DerivError("Deriv did not issue a demo trading session.")
    return str(url)


def rest_request_otp(
    token: str,
    account_id: str,
    *,
    app_id: str | None = None,
    opener: Any | None = None,
) -> str:
    """Exchange a trade-scoped Bearer token for a one-time demo WS URL."""
    validate_deriv_token(token, app_id=app_id)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(account_id or "")):
        raise DerivError("Provider does not recognise that account.")
    payload = _rest_json(
        "POST",
        f"{DERIV_ACCOUNTS_URL}/{account_id}/otp",
        token=token,
        app_id=app_id,
        opener=opener,
    )
    data = payload.get("data")
    url = str(data.get("url") or "") if isinstance(data, dict) else ""
    return validate_demo_otp_url(url)


class _MiniWebSocket:
    """A minimal RFC 6455 text client for one request/response exchange."""

    def __init__(self, url: str, timeout: float, *, persistent: bool = False) -> None:
        parsed = urlparse(url)
        if parsed.scheme not in {"ws", "wss"} or not parsed.hostname:
            raise DerivError("Provider endpoint is not valid.")
        self.host = parsed.hostname
        self.use_tls = parsed.scheme == "wss"
        self.port = parsed.port or (443 if self.use_tls else 80)
        # Keep the query string: authenticated OTP WebSocket URLs carry the
        # one-time token in ``?otp=...`` and must be sent verbatim on connect.
        self.path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        self.timeout = timeout
        self.persistent = persistent
        # A subscription socket must not expire after the handshake timeout;
        # each individual read still uses ``timeout`` as its idle limit.
        self.deadline = None if persistent else time.monotonic() + timeout
        self.socket: socket.socket | None = None
        self.buffer = bytearray()
        self.fragments: list[bytes] = []

    def __enter__(self) -> "_MiniWebSocket":
        self.connect()
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _remaining(self) -> float:
        if self.deadline is None:
            return max(0.1, self.timeout)
        return max(0.1, self.deadline - time.monotonic())

    def _recv_exact(self, size: int) -> bytes:
        if self.socket is None:
            raise DerivError("Provider connection is not open.")
        while len(self.buffer) < size:
            self.socket.settimeout(self._remaining())
            try:
                chunk = self.socket.recv(65536)
            except socket.timeout as error:
                raise DerivError("Provider request timed out.") from error
            if not chunk:
                raise DerivError("Provider connection closed.")
            self.buffer.extend(chunk)
            if len(self.buffer) > MAX_FRAME_BYTES:
                raise DerivError("Provider response was too large.")
        result = bytes(self.buffer[:size])
        del self.buffer[:size]
        return result

    def connect(self) -> None:
        try:
            raw_socket = socket.create_connection((self.host, self.port), timeout=self.timeout)
            if self.use_tls:
                context = ssl.create_default_context()
                raw_socket = context.wrap_socket(raw_socket, server_hostname=self.host)
            self.socket = raw_socket
        except (socket.timeout, TimeoutError) as error:
            raise DerivError("Provider request timed out.") from error
        except (OSError, ssl.SSLError) as error:
            raise DerivError("Provider network error.") from error

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected = base64.b64encode(
            hashlib.sha1(f"{key}{_WS_GUID}".encode("ascii")).digest()
        ).decode("ascii")
        request = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "User-Agent: educational-chart-analysis/1.0\r\n"
            "\r\n"
        )
        try:
            self.socket.sendall(request.encode("ascii"))
            header = bytearray()
            while b"\r\n\r\n" not in header:
                chunk = self._recv_exact(1)
                header.extend(chunk)
                if len(header) > 16_384:
                    raise DerivError("Provider handshake failed.")
        except DerivError:
            raise
        except (socket.timeout, TimeoutError) as error:
            raise DerivError("Provider request timed out.") from error
        except (OSError, ssl.SSLError) as error:
            raise DerivError("Provider network error.") from error

        head, _, rest = bytes(header).partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1", errors="replace").split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raise DerivError("Provider connection was rejected.")
        if not any(
            line.lower().startswith("sec-websocket-accept:")
            and expected in line.split(":", 1)[1].strip()
            for line in lines[1:]
        ):
            raise DerivError("Provider connection verification failed.")
        self.buffer.extend(rest)

    def _send_frame(self, payload: bytes, opcode: int = 0x1) -> None:
        if self.socket is None:
            raise DerivError("Provider connection is not open.")
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65_536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        try:
            self.socket.sendall(bytes(header) + masked)
        except (socket.timeout, TimeoutError) as error:
            raise DerivError("Provider request timed out.") from error
        except (OSError, ssl.SSLError) as error:
            raise DerivError("Provider network error.") from error

    def send_json(self, payload: dict[str, Any]) -> None:
        text = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send_frame(text)

    def _read_frame(self) -> tuple[bool, int, bytes]:
        first, second = self._recv_exact(2)
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8))[0]
        if length > MAX_FRAME_BYTES:
            raise DerivError("Provider response was too large.")

        mask_bytes = self._recv_exact(4) if second & 0x80 else b""
        data = self._recv_exact(length) if length else b""
        if mask_bytes:
            data = bytes(
                byte ^ mask_bytes[index % 4] for index, byte in enumerate(data)
            )
        return fin, opcode, data

    def receive_text(self) -> str:
        while True:
            fin, opcode, data = self._read_frame()
            if opcode == 0x8:
                raise DerivError("Provider connection closed.")
            if opcode == 0x9:
                self._send_frame(data, opcode=0xA)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x0:
                self.fragments.append(data)
            elif opcode == 0x1:
                self.fragments = [data]
            else:
                continue

            if not fin:
                continue
            text = b"".join(self.fragments).decode("utf-8", errors="replace")
            self.fragments = []
            return text

    def close(self) -> None:
        if self.socket is None:
            return
        try:
            self._send_frame(b"", opcode=0x8)
        except Exception:
            pass
        try:
            self.socket.close()
        except OSError:
            pass
        self.socket = None


_request_lock = threading.Lock()
_last_request_at = 0.0
_next_request_id = 1
_status_lock = threading.Lock()
_status: dict[str, Any] = {
    "last_success_at": None,
    "last_error": None,
    "last_error_at": None,
    "last_symbol": None,
    "last_candle_count": 0,
    "success_count": 0,
}
_live_lock = threading.Lock()
_live_state: dict[str, Any] = {
    "connections": 0,
    "last_tick_epoch": None,
    "last_tick_at": None,
    "last_symbol": None,
    "last_quote": None,
    "last_error": None,
}


def _pace_requests(deadline: float | None = None) -> None:
    global _last_request_at
    with _request_lock:
        wait = MIN_REQUEST_INTERVAL_SECONDS - (time.monotonic() - _last_request_at)
        if deadline is not None and time.monotonic() + max(0.0, wait) >= deadline:
            raise DerivError("Provider request timed out.")
        if wait > 0:
            time.sleep(wait)
        if deadline is not None and time.monotonic() >= deadline:
            raise DerivError("Provider request timed out.")
        _last_request_at = time.monotonic()


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def record_success(symbol: str, candle_count: int) -> None:
    with _status_lock:
        _status["last_success_at"] = _timestamp()
        _status["last_error"] = None
        _status["last_error_at"] = None
        _status["last_symbol"] = symbol
        _status["last_candle_count"] = int(candle_count)
        _status["success_count"] += 1


def record_error(error: BaseException) -> None:
    with _status_lock:
        _status["last_error"] = safe_error(error)
        _status["last_error_at"] = _timestamp()


def record_live_open(symbol: str) -> None:
    """Record one active browser relay without claiming that ticks arrived."""
    with _live_lock:
        _live_state["connections"] += 1
        _live_state["last_symbol"] = symbol


def record_live_tick(tick: LiveTick) -> None:
    """Record a validated tick for honest live-capability reporting."""
    with _live_lock:
        _live_state["last_tick_epoch"] = tick.epoch
        _live_state["last_tick_at"] = tick.received_at
        _live_state["last_symbol"] = tick.symbol
        _live_state["last_quote"] = tick.quote
        _live_state["last_error"] = None


def record_live_error(error: BaseException) -> None:
    with _live_lock:
        _live_state["last_error"] = safe_error(error)


def record_live_close() -> None:
    with _live_lock:
        _live_state["connections"] = max(0, _live_state["connections"] - 1)


def live_stream_status() -> dict[str, Any]:
    """Describe the current live relay without implying a verified connection."""
    with _live_lock:
        state = dict(_live_state)

    last_epoch = state["last_tick_epoch"]
    age = None
    if isinstance(last_epoch, int):
        age = max(0.0, time.time() - last_epoch)
    active = bool(
        state["connections"] > 0
        and age is not None
        and age <= LIVE_STALE_AFTER_SECONDS
    )
    if active:
        status = "live"
    elif state["connections"] > 0 and age is not None:
        status = "stale"
    elif state["connections"] > 0:
        status = "connecting"
    elif state["last_error"]:
        status = "error"
    else:
        status = "inactive"
    return {
        "active": active,
        "status": status,
        "connections": state["connections"],
        "last_tick_at": state["last_tick_at"],
        "last_symbol": state["last_symbol"],
        "last_quote": state["last_quote"],
        "last_error": state["last_error"],
        "stale_after_seconds": LIVE_STALE_AFTER_SECONDS,
    }


def status_snapshot() -> dict[str, Any]:
    """Return live connection metadata for the Connections page."""
    with _status_lock:
        snapshot = dict(_status)
    last_error_at = snapshot.get("last_error_at")
    error_after_success = bool(
        snapshot.get("last_success_at")
        and last_error_at
        and snapshot["last_success_at"] <= last_error_at
    )
    if snapshot["last_error"] and (
        error_after_success
        or (snapshot.get("last_success_at") and not last_error_at)
    ):
        state = "stale"
        detail = (
            f"Last successful update at {snapshot['last_success_at']}; the most "
            f"recent verification failed: {snapshot['last_error']}. "
            "No account or API key is used; this is a public read-only feed."
        )
    elif snapshot["last_error"]:
        state = "unavailable"
        detail = (
            f"Last verification failed: {snapshot['last_error']}. "
            "No account or API key is used; this is a public read-only feed."
        )
    elif snapshot["last_success_at"]:
        state = "connected"
        detail = (
            "Verified against the free public WebSocket market-data endpoint. "
            "No broker account, token, or private credential is used."
        )
    else:
        state = "not_tested"
        detail = (
            "The integration is implemented but has not been verified in this "
            "server process. Use Test connection to make a real read-only request."
        )
    return {
        "provider": "Deriv public market data",
        "status": state,
        "detail": detail,
        "last_success_at": snapshot["last_success_at"],
        "last_error": snapshot["last_error"],
        "last_error_at": snapshot.get("last_error_at"),
        "last_symbol": snapshot["last_symbol"],
        "last_candle_count": snapshot["last_candle_count"],
        "success_count": snapshot["success_count"],
        "authentication_required": False,
        "markets": list(SUPPORTED_MARKETS),
        "timeframes": list(SUPPORTED_TIMEFRAMES),
        "max_candles": MAX_CANDLES,
        "rate_limit_note": (
            "Deriv documents 220 requests per minute for unauthenticated "
            "WebSocket market-data calls. Chattrader caches results for 10 seconds "
            "and paces requests."
        ),
        "live_stream": live_stream_status(),
        "documentation": "https://developers.deriv.com/docs/intro/api-overview/",
    }


def range_candle_count(interval: str, range_: str) -> int:
    """Choose a bounded count for a documented range and candle width."""
    granularity = SUPPORTED_GRANULARITIES[interval]
    seconds = RANGE_SECONDS.get(range_, RANGE_SECONDS["6mo"])
    needed = math.ceil(seconds / granularity) + 10
    return max(MIN_CANDLE_COUNT, min(MAX_CANDLES, needed))


def _request_once(payload: dict[str, Any], deadline: float) -> dict[str, Any]:
    global _next_request_id
    _pace_requests(deadline)
    with _request_lock:
        request_id = _next_request_id
        _next_request_id += 1
    message = dict(payload)
    message["req_id"] = request_id
    limit = deadline - time.monotonic()
    if limit <= 0:
        raise DerivError("Provider request timed out.")

    with _MiniWebSocket(DERIV_PUBLIC_WS_URL, limit) as client:
        client.send_json(message)
        while True:
            try:
                text = client.receive_text()
            except DerivError:
                raise
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as error:
                raise DerivError("Provider response could not be parsed.") from error
            if not isinstance(parsed, dict):
                raise DerivError("Provider response could not be parsed.")
            if parsed.get("error"):
                raise DerivError(_error_message(parsed))
            if parsed.get("msg_type") == "error":
                raise DerivError(_error_message(parsed))
            if parsed.get("req_id") == request_id:
                return parsed


def _request(payload: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
    """Retry one transient public-transport failure inside the original deadline."""
    limit = timeout or _timeout()
    deadline = time.monotonic() + max(0.05, limit)

    for attempt in range(MAX_REQUEST_ATTEMPTS):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DerivError("Provider request timed out.")
        retry_window = min(REQUEST_RETRY_BACKOFF_SECONDS, remaining * 0.05)
        attempt_deadline = deadline
        if attempt == 0 and remaining > 1.0:
            attempt_deadline = time.monotonic() + max(
                0.25, (remaining - retry_window) / 2.0
            )
        try:
            return _request_once(payload, attempt_deadline)
        except DerivError as error:
            can_retry = (
                attempt + 1 < MAX_REQUEST_ATTEMPTS
                and str(error) in RETRYABLE_REQUEST_ERRORS
                and time.monotonic() + retry_window + 0.05 < deadline
            )
            if not can_retry:
                raise
            time.sleep(retry_window)

    raise DerivError("Provider request failed.")


def candles_to_frame(candles: Any, granularity: int) -> pd.DataFrame:
    """Validate Deriv OHLC candles and convert them to Chattrader's frame format."""
    if not isinstance(candles, list) or not candles:
        raise DerivError("Provider returned no candles.")
    if granularity <= 0:
        raise DerivError("Provider does not support that timeframe.")

    rows: list[dict[str, float]] = []
    epochs: list[int] = []
    for item in candles:
        if not isinstance(item, dict):
            raise DerivError("Provider returned invalid candle data.")
        try:
            epoch = int(item["epoch"])
            values = {
                name: float(item[name])
                for name in ("open", "high", "low", "close")
            }
        except (KeyError, TypeError, ValueError) as error:
            raise DerivError("Provider returned invalid candle data.") from error
        if epoch <= 0 or not all(math.isfinite(value) and value > 0 for value in values.values()):
            raise DerivError("Provider returned invalid candle data.")
        if not (
            values["high"] >= max(values["open"], values["close"])
            and values["low"] <= min(values["open"], values["close"])
            and values["high"] >= values["low"]
        ):
            raise DerivError("Provider returned invalid candle data.")
        epochs.append(epoch)
        rows.append(values)

    if len(set(epochs)) != len(epochs):
        raise DerivError("Provider returned duplicate candle timestamps.")

    index = pd.to_datetime(epochs, unit="s", utc=True).tz_convert(None)
    frame = pd.DataFrame(rows, index=index)
    frame.index.name = "time"
    frame["volume"] = 0.0
    return frame.sort_index()


def request_candles(
    symbol: str,
    interval: str,
    range_: str,
    *,
    timeout: float | None = None,
) -> DerivCandleResult:
    """Fetch validated public OHLC candles for a Deriv underlying symbol."""
    if interval not in SUPPORTED_GRANULARITIES:
        raise DerivError("Provider does not support that timeframe.")
    if not _SYMBOL_PATTERN.fullmatch(symbol or ""):
        raise DerivError("Provider does not recognise that symbol.")

    granularity = SUPPORTED_GRANULARITIES[interval]
    count = range_candle_count(interval, range_)
    payload = {
        "ticks_history": symbol,
        "adjust_start_time": 1,
        "count": count,
        "end": "latest",
        "granularity": granularity,
        "style": "candles",
    }
    response = _request(payload, timeout=timeout)
    received = response.get("candles") or []
    frame = candles_to_frame(received, granularity)
    record_success(symbol, len(frame))
    return DerivCandleResult(
        frame=frame,
        requested_count=count,
        received_count=len(frame),
    )


class DerivTickStream:
    """Read-only public tick subscription with validation and safe reconnect.

    This is an opt-in backend primitive. It does not alter the existing candle
    fetch path, does not authenticate, and does not place orders. Consumers are
    responsible for closing the stream; no background connection is opened by
    importing this module.
    """

    def __init__(
        self,
        symbol: str,
        *,
        timeout: float | None = None,
        stale_after: float = LIVE_STALE_AFTER_SECONDS,
        transport_factory: Any | None = None,
    ) -> None:
        if not _SYMBOL_PATTERN.fullmatch(symbol or ""):
            raise DerivError("Provider does not recognise that symbol.")
        self.symbol = symbol
        self.timeout = timeout or _timeout()
        self.stale_after = max(1.0, float(stale_after))
        # A persistent public subscription must not be killed by the short generic
        # request timeout while the instrument is merely quiet. The idle read window
        # for a live subscription is the staleness window, so a healthy-but-quiet Deriv
        # stream is not reported as "Provider request timed out." before staleness.
        self._factory = transport_factory or (
            lambda: _MiniWebSocket(
                DERIV_PUBLIC_WS_URL,
                max(self.timeout, self.stale_after),
                persistent=True,
            )
        )
        self._transport: Any | None = None
        self._seen: deque[tuple[int, float]] = deque(maxlen=MAX_SEEN_TICKS)
        self._seen_set: set[tuple[int, float]] = set()

    def open(self) -> "DerivTickStream":
        self.close()
        _pace_requests()
        transport = self._factory()
        self._transport = transport
        try:
            connect = getattr(transport, "connect", None)
            if callable(connect):
                connect()
            transport.send_json({"ticks": self.symbol, "subscribe": 1})
            return self
        except Exception:
            self.close()
            raise

    def read_tick(self) -> LiveTick:
        if self._transport is None:
            raise DerivError("Live stream is not open.")
        while True:
            text = self._transport.receive_text()
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as error:
                raise DerivError("Provider response could not be parsed.") from error
            if not isinstance(parsed, dict):
                raise DerivError("Provider response could not be parsed.")
            if parsed.get("error") or parsed.get("msg_type") == "error":
                raise DerivError(_error_message(parsed))
            if parsed.get("msg_type") != "tick":
                continue
            tick = parsed.get("tick")
            if not isinstance(tick, dict):
                continue
            try:
                epoch = int(tick["epoch"])
                quote = float(tick["quote"])
            except (KeyError, TypeError, ValueError) as error:
                raise DerivError("Live tick was invalid.") from error
            if epoch <= 0 or not math.isfinite(quote) or quote <= 0:
                raise DerivError("Live tick was invalid.")
            if tick.get("symbol", self.symbol) != self.symbol:
                continue

            key = (epoch, quote)
            if key in self._seen_set:
                continue
            if time.time() - epoch > self.stale_after:
                raise DerivError("Live data is stale.")

            if len(self._seen) == MAX_SEEN_TICKS:
                self._seen_set.discard(self._seen.popleft())
            self._seen.append(key)
            self._seen_set.add(key)

            def optional_price(value: Any) -> float | None:
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    return None
                return number if math.isfinite(number) and number > 0 else None

            return LiveTick(
                symbol=self.symbol,
                epoch=epoch,
                quote=quote,
                bid=optional_price(tick.get("bid")),
                ask=optional_price(tick.get("ask")),
                received_at=_timestamp(),
            )

    def reconnect(self) -> "DerivTickStream":
        """Close and reopen without clearing the de-duplication window."""
        return self.open()

    def close(self) -> None:
        transport, self._transport = self._transport, None
        if transport is not None:
            try:
                transport.close()
            except Exception:  # noqa: BLE001 - closing must never mask a result
                pass


def describe_live_stream() -> dict[str, Any]:
    """Describe the documented live capability without opening a connection."""
    live = live_stream_status()
    return {
        "supported": True,
        "mechanism": "public_websocket",
        "endpoint": DERIV_PUBLIC_WS_URL,
        "message_type": "tick",
        "subscribe_required": True,
        "authentication_required": False,
        "enabled_in_charts": True,
        "intervals": list(LIVE_TICK_INTERVALS),
        "stale_after_seconds": LIVE_STALE_AFTER_SECONDS,
        "active": live["active"],
        "status": live["status"],
        "last_success_at": live["last_tick_at"],
        "last_error": live["last_error"],
        "documentation": "https://developers.deriv.com/docs/data/ticks",
        "note": (
            "Validated public ticks update the current candle on the chart. "
            "Indicators continue to use completed historical candles only."
        ),
    }


def active_symbols(*, request_fn: Any | None = None) -> list[dict[str, Any]]:
    """Discover currently tradable Deriv instruments from the public WS."""
    response = (request_fn or _request)({"active_symbols": "brief"})
    if not isinstance(response, dict):
        raise DerivError("Provider response could not be parsed.")
    if response.get("error") or response.get("msg_type") == "error":
        raise DerivError(_error_message(response))
    symbols = response.get("active_symbols")
    if not isinstance(symbols, list):
        raise DerivError("Provider response could not be parsed.")
    result: list[dict[str, Any]] = []
    for item in symbols:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("underlying_symbol") or "").strip()
        if not _SYMBOL_PATTERN.fullmatch(symbol):
            continue
        if int(item.get("exchange_is_open") or 0) != 1 or int(item.get("is_trading_suspended") or 0) != 0:
            continue
        try:
            pip_size = float(item.get("pip_size") or 0)
        except (TypeError, ValueError):
            pip_size = 0.0
        result.append(
            {
                "symbol": symbol,
                "name": str(item.get("underlying_symbol_name") or symbol),
                "market": str(item.get("market") or ""),
                "submarket": str(item.get("submarket") or ""),
                "subgroup": str(item.get("subgroup") or ""),
                "pip_size": pip_size if math.isfinite(pip_size) and pip_size > 0 else None,
            }
        )
    return sorted(result, key=lambda row: row["symbol"])


def contracts_for(symbol: str, *, request_fn: Any | None = None) -> list[dict[str, Any]]:
    """Return documented available contract parameters for one symbol."""
    if not _SYMBOL_PATTERN.fullmatch(symbol or ""):
        raise DerivError("Provider does not recognise that symbol.")
    response = (request_fn or _request)({"contracts_for": symbol})
    if not isinstance(response, dict):
        raise DerivError("Provider response could not be parsed.")
    if response.get("error") or response.get("msg_type") == "error":
        raise DerivError(_error_message(response))
    section = response.get("contracts_for")
    available = section.get("available") if isinstance(section, dict) else None
    return [item for item in available if isinstance(item, dict)] if isinstance(available, list) else []


def latest_public_tick(symbol: str, *, request_fn: Any | None = None) -> dict[str, Any]:
    """Fetch one public spot tick without subscribing."""
    if not _SYMBOL_PATTERN.fullmatch(symbol or ""):
        raise DerivError("Provider does not recognise that symbol.")
    response = (request_fn or _request)(
        {
            "ticks_history": symbol,
            "count": 1,
            "end": "latest",
            "style": "ticks",
        }
    )
    if not isinstance(response, dict):
        raise DerivError("Provider response could not be parsed.")
    if response.get("error") or response.get("msg_type") == "error":
        raise DerivError(_error_message(response))
    ticks = response.get("history") or {}
    prices = ticks.get("prices") if isinstance(ticks, dict) else None
    times = ticks.get("times") if isinstance(ticks, dict) else None
    if not isinstance(prices, list) or not isinstance(times, list) or not prices or not times:
        raise DerivError("Provider returned no current quote.")
    try:
        epoch = int(times[-1])
        quote = float(prices[-1])
    except (TypeError, ValueError) as error:
        raise DerivError("Provider returned an invalid quote.") from error
    if epoch <= 0 or not math.isfinite(quote) or quote <= 0:
        raise DerivError("Provider returned an invalid quote.")
    return {
        "symbol": symbol,
        "epoch": epoch,
        "quote": quote,
        "age_seconds": max(0.0, time.time() - epoch),
        "received_at": _timestamp(),
    }


def authorize_account(
    api_token: str,
    *,
    request_fn: Any | None = None,
    app_id: str | None = None,
    opener: Any | None = None,
) -> dict[str, Any]:
    """Recognize a Deriv account using the current documented REST API.

    ``GET /trading/v1/options/accounts`` replaces the retired public-WebSocket
    ``authorize`` handshake. The token is used once, in memory only: it is never
    logged, persisted or returned. Only masked-recognition fields (account ID,
    currency, account type) are returned; balances are discarded in-process.
    """
    token = validate_deriv_token(api_token, app_id=app_id)
    if request_fn is not None:
        payload = request_fn(token)
    else:
        payload = {"data": rest_get_accounts(token, app_id=app_id, opener=opener)}
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list) or not data:
        raise DerivError("Provider did not return any recognized accounts.")
    chosen = next((item for item in data if item.get("account_type") == "demo"), data[0])
    loginid = str(chosen.get("account_id") or "").strip()
    if not loginid or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", loginid):
        raise DerivError("Provider rejected the request.")
    account_type = str(chosen.get("account_type") or "").strip().lower()
    return {
        "loginid": loginid,
        "currency": str(chosen.get("currency") or "").strip() or None,
        "company": str(chosen.get("group") or "Deriv"),
        "is_virtual": True if account_type == "demo" else False if account_type == "real" else None,
    }


def probe_connection() -> dict[str, Any]:
    """Make one genuine read-only request for the Connections page test action."""
    try:
        request_candles(PROBE_SYMBOL, PROBE_INTERVAL, PROBE_RANGE, timeout=_timeout())
    except Exception as error:  # noqa: BLE001 - all failures become public status
        record_error(error)
    return status_snapshot()
