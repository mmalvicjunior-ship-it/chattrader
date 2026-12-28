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
        "account": account.public(),
        "symbol": spec.public() if spec else None,
        "open_positions": broker_positions(module, magic=settings.magic),
        "performance": performance_stats(module, magic=settings.magic, account=account),
    }


def run_account(payload: dict[str, Any], mt5: Any = None) -> dict[str, Any]:
    agent_settings_from_payload(payload)
    module = mt5 if mt5 is not None else import_mt5()
    return read_account(module).public()


def run_cycle(payload: dict[str, Any], mt5: Any = None) -> dict[str, Any]:
    settings, runtime = agent_settings_from_payload(payload)
    if settings.emergency_stop:
        return {"status": "blocked", "reason": "emergency_stop", "detail": "Emergency stop is active."}
    if not settings.symbol:
        return {
            "status": "blocked",
            "reason": "symbol_not_configured",
            "detail": "Configure an exact broker symbol before running automated trading.",
        }
    module = mt5 if mt5 is not None else import_mt5()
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
    signal_key = str(signal["signal_key"])
    if signal_key == str(payload.get("last_candle_key") or "") or signal_key == runtime.last_candle_key:
        return {"status": "duplicate_signal", "signal_key": signal_key}
    positions = broker_positions(module, magic=settings.magic)
    realized = daily_realized_pnl(module, magic=settings.magic, account=account)
    plan = trading.build_order_plan(
        direction=signal["direction"], spec=spec, account=account, settings=settings,
        reason=signal["reason"], signal_key=signal_key,
        atr=float(signal["indicators"]["atr"]), positions=positions, runtime=runtime,
    )
    confirmation = send_broker_order(module, plan=plan, account=account, settings=settings)
    return {
        "status": "executed",
        "mode": settings.mode,
        "signal": signal,
        "plan": {
            "symbol": plan.symbol,
            "side": plan.side,
            "volume": plan.volume,
            "price": plan.entry_price,
            "sl": plan.stop_loss,
            "tp": plan.take_profit,
            "risk_amount": plan.risk_amount,
            "client_order_id": plan.client_order_id,
        },
        "account": account.public(),
        "confirmation": confirmation,
        "realized": realized,
        "broker_confirmed": True,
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
