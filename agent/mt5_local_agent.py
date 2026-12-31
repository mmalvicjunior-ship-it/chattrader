"""Local Windows execution agent for Chattrader's MetaTrader 5 integration.

Run this file on the same Windows PC as your logged-in MetaTrader 5 terminal.
It initiates outbound HTTPS requests to the hosted Chattrader backend, claims
authenticated jobs, executes them with MetaQuotes' official ``MetaTrader5``
Python package, and returns broker-observed results (never simulated fills).

Safety rules enforced here:
* No MT5 password, PIN or OTP is ever requested, logged or sent to the backend.
* ``MT5_EXPECTED_LOGIN`` / ``MT5_EXPECTED_SERVER`` bind execution to one broker
  account; ``verify_mode`` refuses DEMO orders on a real account and live orders
  without explicit server-side authorization.
* Emergency stop, risk gates, symbol validation and broker deal confirmation
  are applied by the shared ``app.services.mt5_trading`` code before any
  execution is reported as confirmed.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import io
import json
import os
import random
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

AGENT_DIR = Path(__file__).resolve().parent
BACKEND_DIR = AGENT_DIR.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services import mt5_strategy  # noqa: E402
from app.services import mt5_trading as trading  # noqa: E402
from app.services.mt5_trading import (  # noqa: E402
    MT5TradingError,
    TradingRuntime,
    TradingSettings,
    broker_positions,
    completed_candles,
    daily_realized_pnl,
    performance_stats,
    read_account,
    read_symbol,
    send_broker_order,
    verify_mode,
)

DEFAULT_API_URL = "https://chattrader-backend-staging-nyim.onrender.com"
TOKEN_HEADER = "X-MT5-Agent-Token"
SIGNATURE_HEADER = "X-MT5-Agent-Signature"
MIN_TOKEN_LENGTH = 24
HTTP_MAX_ATTEMPTS = 4
HTTP_BACKOFF_BASE_SECONDS = 0.5
HTTP_BACKOFF_CAP_SECONDS = 6.0
HTTP_CONNECT_TIMEOUT_SECONDS = 10.0
LOOP_BACKOFF_BASE_SECONDS = 2.0
LOOP_BACKOFF_CAP_SECONDS = 30.0
TRANSIENT_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
AUTH_HTTP_STATUSES = frozenset({401, 403})
_DNS_MARKERS = (
    "getaddrinfo",
    "name or service not known",
    "temporary failure in name resolution",
    "nodename nor servname",
    "failed to resolve",
)
_TIMEOUT_MARKERS = ("timed out", "timeout")
_INCOMPLETE_MARKERS = ("incomplete", "truncated")


def load_env_file(path: Path = AGENT_DIR / ".env") -> None:
    """Load KEY=VALUE pairs without overriding real environment variables."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    try:
        with (AGENT_DIR / "agent.log").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def agent_settings_from_payload(payload: dict[str, Any]) -> tuple[TradingSettings, TradingRuntime]:
    settings_payload = dict(payload.get("settings") or {})
    expected_login = int(os.getenv("MT5_EXPECTED_LOGIN") or 0) or None
    expected_server = (os.getenv("MT5_EXPECTED_SERVER") or "").strip()
    magic = int(os.getenv("MT5_MAGIC") or trading.DEFAULT_MAGIC)
    if expected_login:
        settings_payload["expected_login"] = expected_login
    if expected_server:
        settings_payload["expected_server"] = expected_server
    if int(settings_payload.get("magic") or 0) != magic and not payload.get("settings", {}).get("magic"):
        settings_payload["magic"] = magic
    defaults = TradingSettings().to_dict()
    defaults.update(settings_payload)
    runtime_payload = dict(payload.get("runtime") or {})
    runtime = TradingRuntime(
        peak_equity=trading._safe_float(runtime_payload.get("peak_equity")),
        day_key=str(runtime_payload.get("day_key") or ""),
        day_start_equity=trading._safe_float(runtime_payload.get("day_start_equity")),
        day_realized_loss=float(runtime_payload.get("day_realized_loss") or 0.0),
        last_candle_key=str(runtime_payload.get("last_candle_key") or ""),
        last_cycle_at=str(runtime_payload.get("last_cycle_at") or ""),
    )
    return TradingSettings(**defaults), runtime


def sign_result(payload: dict[str, Any], token: str) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hmac.new(token.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def import_mt5() -> Any:
    try:
        import MetaTrader5 as mt5  # type: ignore[import-not-found]
    except Exception as error:  # noqa: BLE001
        raise MT5TradingError(
            "package_missing",
            "Install MetaQuotes' official MetaTrader5 package in a 64-bit Python "
            "3.11-3.13 environment (Python 3.15 has no official wheel): "
            "'python -m pip install -r requirements.txt' in the agent folder, "
            "using the same Python that starts this agent.",
        ) from error
    return mt5


def run_inspect(payload: dict[str, Any], mt5: Any = None) -> dict[str, Any]:
    settings, _runtime = agent_settings_from_payload(payload)
    module = mt5 if mt5 is not None else import_mt5()
    account = read_account(module)
    verify_mode(account, settings)
    spec = read_symbol(module, settings.symbol) if settings.symbol else None
    return {
        "connection": "connected",
        "detail": "Verified through the local Windows MT5 execution agent and the logged-in terminal.",
        "algo_trading_enabled": trading.terminal_algo_trading_allowed(module),
        "account": account.public(),
        "symbol": spec.public() if spec else None,
        "open_positions": broker_positions(module, magic=settings.magic),
        "performance": performance_stats(module, magic=settings.magic, account=account),
    }


def run_account(payload: dict[str, Any], mt5: Any = None) -> dict[str, Any]:
    agent_settings_from_payload(payload)
    module = mt5 if mt5 is not None else import_mt5()
    return read_account(module).public()


PRE_SEND_ERROR_CODES = frozenset({
    "account_mismatch", "demo_mode_requires_demo_account", "live_authorization_required",
    "live_mode_requires_real_account", "trading_disabled", "emergency_stop",
    "algo_trading_disabled", "account_unverified", "not_logged_in",
    "terminal_unavailable", "package_missing", "invalid_symbol",
    "symbol_unavailable", "symbol_unverified", "symbol_close_only",
    "symbol_long_only", "symbol_short_only", "stale_price", "invalid_price",
    "preview_expired", "confirmation_required", "ledger_unavailable",
    "position_too_small", "risk_invalid", "min_volume_exceeds_risk_cap",
    "risk_cap_exceeded", "unsupported_risk_currency", "insufficient_margin",
    "invalid_stop_loss", "invalid_take_profit", "invalid_timeframe",
    "invalid_signal", "invalid_data", "insufficient_data", "stale_data",
    "agent_invalid_result", "order_check_failed",
})


def _ledger_path() -> Path:
    override = str(os.environ.get("MT5_AGENT_LEDGER_PATH") or "").strip()
    return Path(override) if override else AGENT_DIR / "order_ledger.json"


def _load_ledger() -> dict[str, Any]:
    path = _ledger_path()
    if not path.is_file():
        return {"orders": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise MT5TradingError(
            "ledger_unavailable",
            "The local order ledger is unreadable; refusing to execute to avoid duplicate orders.",
        ) from error
    if not isinstance(data, dict) or not isinstance(data.get("orders"), dict):
        raise MT5TradingError(
            "ledger_unavailable",
            "The local order ledger is invalid; refusing to execute to avoid duplicate orders.",
        )
    return data


def _save_ledger(ledger: dict[str, Any]) -> None:
    path = _ledger_path()
    tmp = path.with_name(path.name + ".tmp")
    payload = json.dumps(trading._json_safe(ledger), sort_keys=True, separators=(",", ":"))
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _ledger_entry(payload: dict[str, Any], cid: str, *, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    settings, _runtime = agent_settings_from_payload(payload)
    base = dict(previous or {})
    base.update({
        "client_order_id": cid,
        "intent_id": str(payload.get("intent_id") or base.get("intent_id") or ""),
        "mode": "demo",
        "symbol": str((payload.get("plan") or {}).get("symbol") or ""),
        "side": str((payload.get("plan") or {}).get("side") or ""),
        "magic": int(settings.magic),
        "broker_login": int(settings.expected_login or 0),
        "broker_server": str(settings.expected_server or ""),
        "plan": trading._json_safe(payload.get("plan") or {}),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })
    if not previous:
        base["started_at"] = base["updated_at"]
    return base


def run_preview(payload: dict[str, Any], mt5: Any = None) -> dict[str, Any]:
    """Read-only strategy/risk/order_check preview; never sends an order."""
    settings, runtime = agent_settings_from_payload(payload)
    settings = TradingSettings(**{
        **settings.to_dict(), "mode": "demo",
        "live_authorized": False, "auto_enabled": False,
    })
    module = mt5 if mt5 is not None else import_mt5()
    try:
        return trading.evaluate_order_preview(
            module, settings=settings, runtime=runtime,
            existing_signal_keys=payload.get("existing_signal_keys") or [],
            client_order_id=payload.get("client_order_id"),
            symbol=payload.get("symbol"),
            timeframe=payload.get("timeframe"),
        )
    except MT5TradingError as error:
        if error.code in {"account_mismatch", "demo_mode_requires_demo_account",
                          "terminal_unavailable", "package_missing", "not_logged_in",
                          "account_unverified", "trading_disabled", "emergency_stop"}:
            raise
        if error.code in PRE_SEND_ERROR_CODES:
            return {
                "status": "blocked", "reason": error.code, "code": error.code,
                "detail": error.message,
            }
        raise


def run_reconcile(payload: dict[str, Any], mt5: Any = None) -> dict[str, Any]:
    """Read-only broker reconciliation; never sends, modifies or closes orders."""
    settings, runtime = agent_settings_from_payload(payload)
    module = mt5 if mt5 is not None else import_mt5()
    result = trading.reconcile_confirmed_order(
        module, payload={**payload, "settings": settings.to_dict(), "runtime": runtime.__dict__}
    )
    cid = str((payload.get("plan") or {}).get("client_order_id") or payload.get("client_order_id") or "")
    if cid:
        ledger = _load_ledger()
        entry = dict(ledger["orders"].get(cid) or {})
        entry["last_reconcile"] = {
            "status": result.get("status"),
            "filled_volume": result.get("filled_volume"),
            "confirmed": bool(result.get("broker_confirmed")),
            "at": datetime.now(timezone.utc).isoformat(),
        }
        if result.get("status") in {"executed", "partial"} and result.get("broker_confirmed"):
            entry["state"] = "completed"
        elif entry.get("state") != "completed":
            entry["state"] = "uncertain"
        ledger["orders"][cid] = entry
        _save_ledger(ledger)
    return result


def run_execute_order(payload: dict[str, Any], mt5: Any = None) -> dict[str, Any]:
    """Send one explicitly confirmed DEMO order with persistent duplicate protection."""
    if payload.get("confirmed") is not True or payload.get("confirmation_phrase_verified") is not True:
        raise MT5TradingError(
            "confirmation_required",
            "Orders require explicit dashboard confirmation of a prepared DEMO preview.",
        )
    if str(payload.get("mode") or "") != "demo":
        raise MT5TradingError("confirmation_required", "Only a confirmed DEMO preview may be executed.")
    expires = trading._parse_iso_epoch(payload.get("expires_at"))
    if expires is None or expires <= time.time():
        raise MT5TradingError("preview_expired", "The confirmed preview has expired. Prepare a new preview.")
    cid = str((payload.get("plan") or {}).get("client_order_id") or payload.get("client_order_id") or "").strip()
    if not cid:
        raise MT5TradingError("confirmation_required", "A persistent client order ID is required.")
    settings, runtime = agent_settings_from_payload(payload)
    settings = TradingSettings(**{
        **settings.to_dict(), "mode": "demo",
        "live_authorized": False, "auto_enabled": False,
    })
    payload = {**payload, "settings": settings.to_dict(), "runtime": runtime.__dict__}
    ledger = _load_ledger()
    existing = ledger["orders"].get(cid)
    if isinstance(existing, dict):
        state = str(existing.get("state") or "")
        if state in {"completed", "terminal"} and existing.get("result") is not None:
            return {**dict(existing["result"]), "ledger_replay": True}
        if state in {"attempting", "uncertain"}:
            rec = run_reconcile(payload, mt5=mt5)
            return {**rec, "recovered_from_ledger": True}
    module = mt5 if mt5 is not None else import_mt5()
    ledger = _load_ledger()
    ledger["orders"][cid] = _ledger_entry(payload, cid, previous=existing)
    ledger["orders"][cid]["state"] = "attempting"
    _save_ledger(ledger)
    try:
        result = trading.execute_confirmed_order(module, payload=payload)
    except MT5TradingError as error:
        ledger = _load_ledger()
        entry = _ledger_entry(payload, cid, previous=ledger["orders"].get(cid))
        entry["state"] = "terminal" if error.code in PRE_SEND_ERROR_CODES else "uncertain"
        entry["error_code"] = error.code
        entry["error_message"] = error.message[:400]
        ledger["orders"][cid] = entry
        _save_ledger(ledger)
        if error.code in PRE_SEND_ERROR_CODES:
            raise
        rec = run_reconcile(payload, mt5=module)
        return {**rec, "recovered_from_ledger": True}
    except Exception:
        ledger = _load_ledger()
        entry = _ledger_entry(payload, cid, previous=ledger["orders"].get(cid))
        entry["state"] = "uncertain"
        entry["error_code"] = "terminal_unavailable"
        ledger["orders"][cid] = entry
        _save_ledger(ledger)
        rec = run_reconcile(payload, mt5=module)
        return {**rec, "recovered_from_ledger": True}
    ledger = _load_ledger()
    entry = _ledger_entry(payload, cid, previous=ledger["orders"].get(cid))
    entry["state"] = (
        "completed"
        if result.get("status") in {"executed", "partial", "rejected", "aborted_price_moved"}
        else "uncertain"
    )
    entry["result"] = trading._json_safe(result)
    ledger["orders"][cid] = entry
    _save_ledger(ledger)
    return result


def run_cycle(payload: dict[str, Any], mt5: Any = None) -> dict[str, Any]:
    """Automated cycles never place orders without explicit dashboard confirmation."""
    return {
        "status": "blocked",
        "reason": "confirmation_required",
        "detail": "Orders require a prepared DEMO preview and explicit dashboard confirmation.",
    }


def execute_job(job: dict[str, Any], mt5: Any = None) -> dict[str, Any]:
    """Execute one claimed job; errors are honest, never reported as success."""
    job_id = str(job.get("job_id") or "")
    kind = str(job.get("kind") or "")
    payload = dict(job.get("payload") or {})
    try:
        if kind == "inspect":
            result = run_inspect(payload, mt5=mt5)
        elif kind == "account":
            result = run_account(payload, mt5=mt5)
        elif kind == "cycle":
            result = run_cycle(payload, mt5=mt5)
        elif kind == "preview":
            result = run_preview(payload, mt5=mt5)
        elif kind == "execute_order":
            result = run_execute_order(payload, mt5=mt5)
        elif kind == "reconcile":
            result = run_reconcile(payload, mt5=mt5)
        elif kind == "reconnect":
            module = mt5 if mt5 is not None else import_mt5()
            trading.reset_connection(module)
            result = run_inspect(payload, mt5=module)
        else:
            raise MT5TradingError("invalid_job", f"Unsupported job kind: {kind}")
        log(f"job={job_id} kind={kind} status=ok")
        return {"status": "ok", "result": result}
    except MT5TradingError as error:
        log(f"job={job_id} kind={kind} status=error code={error.code}")
        return {
            "status": "error",
            "error_code": error.code,
            "error_message": error.message[:400],
        }
    except Exception as error:  # noqa: BLE001 - never leak terminal internals
        log(f"job={job_id} kind={kind} status=error code=terminal_unavailable")
        return {
            "status": "error",
            "error_code": "terminal_unavailable",
            "error_message": "The local MetaTrader 5 terminal could not complete the request.",
        }


def _restore_http_error(error: urllib.error.HTTPError, body: bytes) -> urllib.error.HTTPError:
    """Preserve the response body so callers can still inspect the error detail."""
    return urllib.error.HTTPError(
        error.url, error.code, error.msg, error.headers, io.BytesIO(body)
    )


def _build_opener(request_timeout: float) -> Any:
    """Create a fresh HTTPS opener with separate connect/read timeouts.

    Each poll opens a brand-new TLS connection with ``Connection: close`` so a
    reset or half-closed socket is never reused. A short connect timeout fails
    fast on dropped TCP/TLS handshakes, while the read timeout bounds a stalled
    response from Render's multi-IP edge.
    """
    connect_timeout = max(1.0, min(HTTP_CONNECT_TIMEOUT_SECONDS, request_timeout))
    read_timeout = max(1.0, request_timeout)

    def _connection(host: str, port: int | None = None, **kwargs: Any) -> http.client.HTTPSConnection:
        kwargs.pop("timeout", None)
        conn = http.client.HTTPSConnection(host, port=port, timeout=connect_timeout, **kwargs)
        original_connect = conn.connect

        def _connect() -> None:
            original_connect()
            if conn.sock is not None:
                conn.sock.settimeout(read_timeout)

        conn.connect = _connect  # type: ignore[method-assign]
        return conn

    class _BoundedHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request) -> Any:
            kwargs: dict[str, Any] = {"context": self._context}
            check_hostname = getattr(self, "_check_hostname", None)
            if check_hostname is not None:
                kwargs["check_hostname"] = check_hostname
            return self.do_open(_connection, req, **kwargs)

    return urllib.request.build_opener(_BoundedHTTPSHandler())


def _error_category(error: BaseException) -> str:
    """Classify a transport failure for operator logs without exposing secrets."""
    if isinstance(error, urllib.error.HTTPError):
        return "authentication" if error.code in AUTH_HTTP_STATUSES else "http"
    reason = getattr(error, "reason", None)
    if isinstance(reason, socket.gaierror):
        return "dns"
    if isinstance(error, (TimeoutError, socket.timeout)) or isinstance(
        reason, (TimeoutError, socket.timeout)
    ):
        return "timeout"
    if isinstance(error, http.client.IncompleteRead) or isinstance(
        reason, http.client.IncompleteRead
    ):
        return "incomplete response"
    text = str(reason if reason is not None else error).lower()
    if any(marker in text for marker in _DNS_MARKERS):
        return "dns"
    if any(marker in text for marker in _TIMEOUT_MARKERS):
        return "timeout"
    if any(marker in text for marker in _INCOMPLETE_MARKERS):
        return "incomplete response"
    return "connection"


def _error_type(error: BaseException) -> str:
    """Return exception/reason class names only (never reason text or headers)."""
    reason = getattr(error, "reason", None)
    name = type(error).__name__
    if reason is not None and not isinstance(reason, str):
        return f"{name}/{type(reason).__name__}"
    return name


def _backoff_seconds(attempt: int, base: float, cap: float) -> float:
    """Jittered exponential backoff: bounded ceiling with 50-100% jitter."""
    ceiling = min(cap, base * (2 ** max(0, attempt - 1)))
    return random.uniform(ceiling * 0.5, ceiling)


def _retryable_http_error(error: urllib.error.HTTPError, body: bytes) -> bool:
    if error.code in AUTH_HTTP_STATUSES:
        return False
    if error.code == 503 and "agent_not_configured" in body.decode("utf-8", "replace"):
        return False
    return error.code in TRANSIENT_HTTP_STATUSES


def _open_http_request(
    request: urllib.request.Request,
    urlopen: Any,
    timeout: float,
    *,
    max_attempts: int = HTTP_MAX_ATTEMPTS,
    sleep: Any = None,
) -> Any:
    """Open one HTTPS request with bounded, jittered exponential backoff.

    Windows DNS lookups, TCP resets, TLS drops and Render edge timeouts are
    transient and must never crash the polling loop. Authentication rejections
    (401/403), ``503 agent_not_configured`` and other non-transient HTTP errors
    are never retried.
    """
    sleeper = sleep if sleep is not None else time.sleep
    for attempt in range(1, max_attempts + 1):
        try:
            return urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            body = b""
            try:
                body = error.read()
            except Exception:  # noqa: BLE001 - keep status code authoritative
                pass
            finally:
                _close_quietly(error)
            category = _error_category(error)
            if not _retryable_http_error(error, body) or attempt >= max_attempts:
                log(
                    f"{category} failure (HTTP {error.code}); giving up after {attempt} attempt(s)"
                )
                raise _restore_http_error(error, body) from error
            delay = _backoff_seconds(attempt, HTTP_BACKOFF_BASE_SECONDS, HTTP_BACKOFF_CAP_SECONDS)
            log(
                f"temporary HTTP error {error.code}; retry {attempt}/{max_attempts - 1} "
                f"in {delay:.1f}s"
            )
            sleeper(delay)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as error:
            category = _error_category(error)
            detail = _error_type(error)
            if attempt >= max_attempts:
                log(f"{category} failure ({detail}); giving up after {attempt} attempt(s)")
                raise
            delay = _backoff_seconds(attempt, HTTP_BACKOFF_BASE_SECONDS, HTTP_BACKOFF_CAP_SECONDS)
            log(
                f"{category} failure ({detail}); retry {attempt}/{max_attempts - 1} "
                f"in {delay:.1f}s"
            )
            sleeper(delay)
    raise RuntimeError("unreachable")


def _close_quietly(resource: Any) -> None:
    closer = getattr(resource, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:  # noqa: BLE001 - closing must never mask an error
            pass


def _clone_request(request: urllib.request.Request) -> urllib.request.Request:
    """Build a pristine Request per attempt so connection state is never reused."""
    return urllib.request.Request(
        request.full_url,
        data=request.data,
        headers=dict(request.header_items()),
        method=request.get_method(),
    )


def _request_json(
    request: urllib.request.Request,
    urlopen: Any,
    timeout: float,
    *,
    max_attempts: int = HTTP_MAX_ATTEMPTS,
    sleep: Any = None,
) -> dict[str, Any]:
    """Open a fresh connection, read the full JSON body and parse it atomically.

    The response body is read inside the retry loop, so ``IncompleteRead`` or a
    truncated/corrupt JSON body discards those bytes and retries from scratch on
    a brand-new connection. Partial JSON is never parsed or returned. Each
    attempt closes its response object. Authentication failures (401/403),
    ``503 agent_not_configured`` and non-transient HTTP errors are never retried.
    """
    sleeper = sleep if sleep is not None else time.sleep
    for attempt in range(1, max_attempts + 1):
        response = None
        try:
            response = urlopen(_clone_request(request), timeout=timeout)
            try:
                raw = response.read()
            finally:
                _close_quietly(response)
            try:
                decoded = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as decode_error:
                raise http.client.HTTPException("invalid or truncated JSON body") from decode_error
            if not isinstance(decoded, dict):
                raise http.client.HTTPException("unexpected non-object JSON response")
            return decoded
        except urllib.error.HTTPError as error:
            body = b""
            try:
                body = error.read()
            except Exception:  # noqa: BLE001 - keep status code authoritative
                pass
            finally:
                _close_quietly(error)
            category = _error_category(error)
            if not _retryable_http_error(error, body) or attempt >= max_attempts:
                log(
                    f"{category} failure (HTTP {error.code}); giving up after {attempt} attempt(s)"
                )
                raise _restore_http_error(error, body) from error
            delay = _backoff_seconds(attempt, HTTP_BACKOFF_BASE_SECONDS, HTTP_BACKOFF_CAP_SECONDS)
            log(
                f"temporary HTTP error {error.code}; retry {attempt}/{max_attempts - 1} "
                f"in {delay:.1f}s"
            )
            sleeper(delay)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as error:
            if response is not None:
                _close_quietly(response)
            category = _error_category(error)
            detail = _error_type(error)
            if attempt >= max_attempts:
                log(f"{category} failure ({detail}); giving up after {attempt} attempt(s)")
                raise
            delay = _backoff_seconds(attempt, HTTP_BACKOFF_BASE_SECONDS, HTTP_BACKOFF_CAP_SECONDS)
            log(
                f"{category} failure ({detail}); retry {attempt}/{max_attempts - 1} "
                f"in {delay:.1f}s"
            )
            sleeper(delay)
    raise RuntimeError("unreachable")


def poll_once(
    *,
    api_url: str,
    token: str,
    timeout: float = 30.0,
    mt5: Any = None,
    opener: Any = None,
) -> dict[str, Any] | None:
    """Claim at most one job, execute it locally and submit the signed answer."""
    base = api_url.rstrip("/")
    urlopen = opener if opener is not None else _build_opener(timeout).open
    poll_request = urllib.request.Request(
        base + "/api/mt5-agent/poll",
        data=b"{}",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Connection": "close",
            TOKEN_HEADER: token,
        },
    )
    poll_result = _request_json(poll_request, urlopen, timeout)
    job = poll_result.get("job")
    if not job:
        return None
    answer = execute_job(job, mt5=mt5)
    signed = {
        "job_id": str(job.get("job_id") or ""),
        "status": answer["status"],
        "result": answer.get("result"),
        "error_code": str(answer.get("error_code") or ""),
        "error_message": str(answer.get("error_message") or ""),
    }
    signature = sign_result(signed, token)
    signed["signature"] = signature
    result_request = urllib.request.Request(
        base + "/api/mt5-agent/result",
        data=json.dumps(signed, separators=(",", ":")).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Connection": "close",
            TOKEN_HEADER: token,
            SIGNATURE_HEADER: signature,
        },
    )
    try:
        _request_json(result_request, urlopen, timeout)
    except urllib.error.HTTPError as error:
        # The backend accepts a result once (WHERE status='claimed'). A 409 means
        # a previous submission succeeded but its response was lost, so never
        # re-execute the job or treat it as a failure.
        if error.code == 409:
            log(f"result for job={signed['job_id']} already recorded (HTTP 409); no duplicate action")
        else:
            raise
    return {"job_id": signed["job_id"], "kind": job.get("kind"), "status": signed["status"]}


def _configured_terminal_path() -> str:
    return str(os.getenv("MT5_TERMINAL_PATH") or "").strip()


def _check_local_terminal() -> int:
    module = import_mt5()
    terminal_path = _configured_terminal_path()
    if terminal_path:
        print(f"MT5 terminal path: {terminal_path}")
    account = read_account(module)
    print("MetaTrader5 package: installed")
    print(f"Broker login: {account.login}")
    print(f"Broker server: {account.server}")
    print(f"Account type: {'DEMO' if account.is_demo else 'LIVE'}")
    print(f"Balance: {account.balance:.2f} {account.currency}")
    print(f"Equity: {account.equity:.2f} {account.currency}")
    log("local terminal check succeeded (read-only, no orders sent)")
    return 0


def _apply_terminal_path_arg(arguments: list[str]) -> None:
    for index, arg in enumerate(arguments):
        if arg == "--terminal-path" and index + 1 < len(arguments):
            os.environ["MT5_TERMINAL_PATH"] = arguments[index + 1].strip()
            return
        if arg.startswith("--terminal-path="):
            os.environ["MT5_TERMINAL_PATH"] = arg.split("=", 1)[1].strip()
            return


def main(argv: list[str] | None = None) -> int:
    load_env_file()
    arguments = list(sys.argv[1:] if argv is None else argv)
    _apply_terminal_path_arg(arguments)
    terminal_path = _configured_terminal_path()
    if terminal_path and not Path(terminal_path).is_file():
        print(f"Configured MT5_TERMINAL_PATH does not exist: {terminal_path}")
        return 1
    if "--check" in arguments:
        try:
            return _check_local_terminal()
        except MT5TradingError as error:
            print(f"Local terminal check failed: {error.message}")
            return 1

    token = str(os.getenv("MT5_AGENT_TOKEN") or "").strip()
    if len(token) < MIN_TOKEN_LENGTH:
        print(
            "Missing MT5_AGENT_TOKEN. Copy .env.example to .env and set the same "
            "MT5_AGENT_TOKEN configured on the staging hosting environment."
        )
        return 1
    api_url = str(os.getenv("CHATTRADER_API_URL") or DEFAULT_API_URL).rstrip("/")
    timeout = max(1.0, float(os.getenv("MT5_AGENT_REQUEST_TIMEOUT") or "30"))
    interval = max(0.5, float(os.getenv("MT5_AGENT_POLL_INTERVAL") or "2"))
    try:
        import_mt5()
    except MT5TradingError as error:
        log(error.message)
        return 1
    log(f"agent starting against {api_url} (read-only startup; no orders placed)")
    failures = 0
    while True:
        try:
            poll_once(api_url=api_url, token=token, timeout=timeout)
            if failures:
                log("connectivity restored; heartbeat and polling resumed")
                failures = 0
            time.sleep(interval)
        except urllib.error.HTTPError as error:
            if error.code in AUTH_HTTP_STATUSES:
                log(f"authentication rejected (HTTP {error.code}); stopping")
                return 1
            if error.code == 503 and "agent_not_configured" in error.read().decode("utf-8", "replace"):
                log("MT5_AGENT_TOKEN is not configured on the backend; stopping")
                return 1
            failures += 1
            delay = _backoff_seconds(failures, LOOP_BACKOFF_BASE_SECONDS, LOOP_BACKOFF_CAP_SECONDS)
            log(f"temporary HTTP error {error.code}; reconnecting in {delay:.1f}s")
            time.sleep(delay)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as error:
            failures += 1
            category = _error_category(error)
            delay = _backoff_seconds(failures, LOOP_BACKOFF_BASE_SECONDS, LOOP_BACKOFF_CAP_SECONDS)
            log(
                f"{category} failure ({_error_type(error)}); "
                f"reconnecting in {delay:.1f}s"
            )
            time.sleep(delay)
        except KeyboardInterrupt:
            log("agent stopped by operator")
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
