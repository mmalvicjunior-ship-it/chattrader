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
import io
import json
import os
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
HTTP_ATTEMPTS = 3
HTTP_RETRY_BACKOFF_SECONDS = 0.75
TRANSIENT_HTTP_STATUSES = {429, 500, 502, 503, 504}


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


def _open_http_request(
    request: urllib.request.Request,
    urlopen: Any,
    timeout: float,
) -> Any:
    """Open one HTTPS request, retrying only transient transport/edge faults.

    Render's edge exposes multiple IPs and Windows DNS/TCP connections can drop
    before an HTTP response is returned. ``urllib.request.urlopen`` makes one
    attempt and raises ``URLError``, ``RemoteDisconnected`` or ``TimeoutError``.
    Authentication rejections (401/403) and ``agent_not_configured`` (503) are
    never retried; they are the caller's signal to stop with a clear error.
    """
    for attempt in range(1, HTTP_ATTEMPTS + 1):
        try:
            return urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            body = error.read()
            if error.code not in TRANSIENT_HTTP_STATUSES or attempt >= HTTP_ATTEMPTS:
                raise _restore_http_error(error, body) from error
            if error.code == 503 and "agent_not_configured" in body.decode("utf-8", "replace"):
                raise _restore_http_error(error, body) from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            if attempt >= HTTP_ATTEMPTS:
                raise
            reason = getattr(error, "reason", None)
            log(
                f"transient transport error ({type(error).__name__}/"
                f"{type(reason).__name__}); retrying {attempt}/{HTTP_ATTEMPTS - 1}"
            )
        time.sleep(HTTP_RETRY_BACKOFF_SECONDS * attempt)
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
    urlopen = opener if opener is not None else urllib.request.urlopen
    poll_request = urllib.request.Request(
        base + "/api/mt5-agent/poll",
        data=b"{}",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            TOKEN_HEADER: token,
        },
    )
    with _open_http_request(poll_request, urlopen, timeout) as response:
        poll_result = json.loads(response.read().decode("utf-8"))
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
            TOKEN_HEADER: token,
            SIGNATURE_HEADER: signature,
        },
    )
    with _open_http_request(result_request, urlopen, timeout) as response:
        json.loads(response.read().decode("utf-8"))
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
    timeout = float(os.getenv("MT5_AGENT_REQUEST_TIMEOUT") or "30")
    interval = max(0.5, float(os.getenv("MT5_AGENT_POLL_INTERVAL") or "2"))
    try:
        import_mt5()
    except MT5TradingError as error:
        log(error.message)
        return 1
    log(f"agent starting against {api_url} (read-only startup; no orders placed)")
    while True:
        try:
            poll_once(api_url=api_url, token=token, timeout=timeout)
            time.sleep(interval)
        except urllib.error.HTTPError as error:
            if error.code in {401, 403}:
                log(f"authentication rejected (HTTP {error.code}); stopping")
                return 1
            if error.code == 503 and "agent_not_configured" in error.read().decode("utf-8", "replace"):
                log("MT5_AGENT_TOKEN is not configured on the backend; stopping")
                return 1
            log(f"temporary HTTP error {error.code}; retrying")
            time.sleep(5.0)
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            reason = getattr(error, "reason", None)
            log(f"network error ({type(error).__name__}/{type(reason).__name__}); retrying")
            time.sleep(5.0)
        except KeyboardInterrupt:
            log("agent stopped by operator")
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
