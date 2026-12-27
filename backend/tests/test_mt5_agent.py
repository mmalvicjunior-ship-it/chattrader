"""Local Windows MT5 execution agent tests (fake bridge, no real broker).

Covers fail-closed authentication, signed job dispatch/result validation,
automation delegation through the agent, broker-identity checks and complete
separation from paper-trading cash. No terminal, order, payment or network
endpoint is contacted.
"""

from __future__ import annotations

import io
import json
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest
from fastapi.testclient import TestClient

from app.auth import csrf_cookie_name, reset_auth_state
from app.main import app
from app.services import mt5_agent, mt5_trading as trading
from app.services.paper_storage import connect
from app.services.paper_trading import PaperTradingAccount
from app.services.user_services import clear_user_services
from test_mt5_trading import FakeMT5, MAGIC, PASSWORD, SYMBOL

pytestmark = pytest.mark.real_auth

AGENT_TOKEN = "local-agent-test-secret-abcdefgh123456"
LOCAL_ORIGIN = "http://localhost:5173"


@pytest.fixture
def agent_client(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("USER_DATA_ROOT", str(tmp_path / "users"))
    monkeypatch.setenv("AUTH_SECRET", "mt5-agent-test-secret-0123456789abcd")
    monkeypatch.setenv("PAPER_TRADING_DB_PATH", str(tmp_path / "paper.sqlite3"))
    monkeypatch.setenv("MT5_AGENT_TOKEN", AGENT_TOKEN)
    for name in ("APP_ENV", "ENVIRONMENT", "DATABASE_URL", "MT5_EXPECTED_LOGIN", "MT5_EXPECTED_SERVER"):
        monkeypatch.delenv(name, raising=False)
    reset_auth_state()
    clear_user_services()
    PaperTradingAccount().snapshot()
    with TestClient(app) as client:
        yield client
    reset_auth_state()
    clear_user_services()


def _register(client: TestClient) -> None:
    response = client.post(
        "/api/auth/register", json={"email": "agenttrader@example.com", "password": PASSWORD}
    )
    assert response.status_code == 201, response.text


def _csrf(client: TestClient) -> dict[str, str]:
    token = client.cookies.get(csrf_cookie_name())
    return {"X-CSRF-Token": token} if token else {}


class _FakeResponse:
    """Minimal urlopen-compatible response for in-process agent tests."""

    def __init__(self, content: bytes) -> None:
        self._content = content

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def read(self) -> bytes:
        return self._content


def _signed(payload: dict) -> dict:
    return {**payload, "signature": mt5_agent.signature_for(payload)}


def _paper_cash() -> float:
    with connect(None, postgres=False) as connection:
        row = connection.execute("SELECT cash FROM account_state WHERE id = 1").fetchone()
    return float(row["cash"]) if row else 0.0


def test_agent_fail_closed_without_token(agent_client, monkeypatch):
    monkeypatch.delenv("MT5_AGENT_TOKEN")
    headers = {"X-MT5-Agent-Token": AGENT_TOKEN}
    assert agent_client.post("/api/mt5-agent/poll", headers=headers).status_code == 503
    assert agent_client.post("/api/mt5-agent/result", json={}, headers=headers).status_code == 503
    _register(agent_client)
    status = agent_client.get("/api/mt5-agent/status")
    assert status.status_code == 200
    assert status.json()["agent"]["configured"] is False
    assert status.json()["agent"]["connected"] is False
    mt5_status = agent_client.get("/api/mt5-trading/status")
    assert mt5_status.status_code == 200
    assert mt5_status.json()["connection"] == "unavailable"


def test_agent_poll_result_and_signature(agent_client):
    payload = {"settings": trading.TradingSettings().to_dict(), "runtime": {}}
    job_id = mt5_agent.create_job(1, "inspect", payload)
    good_headers = {"X-MT5-Agent-Token": AGENT_TOKEN}
    bad_headers = {"X-MT5-Agent-Token": "wrong-token-that-is-long-enough-123456"}

    assert agent_client.post("/api/mt5-agent/poll", headers=bad_headers).status_code == 401
    poll = agent_client.post("/api/mt5-agent/poll", headers=good_headers)
    assert poll.status_code == 200
    assert poll.json()["job"]["job_id"] == job_id
    assert poll.json()["job"]["kind"] == "inspect"
    assert AGENT_TOKEN not in poll.text

    signed = {
        "job_id": job_id,
        "status": "ok",
        "result": {"connection": "connected", "account": {"login": 123456}},
        "error_code": "",
        "error_message": "",
    }
    assert agent_client.post(
        "/api/mt5-agent/result", json={**signed, "signature": "0" * 64}, headers=good_headers
    ).status_code == 401
    accepted = agent_client.post(
        "/api/mt5-agent/result", json=_signed(signed), headers=good_headers
    )
    assert accepted.status_code == 200
    assert agent_client.post(
        "/api/mt5-agent/result", json=_signed(signed), headers=good_headers
    ).status_code == 409

    with connect(None, postgres=False) as connection:
        row = connection.execute(
            "SELECT status, result FROM mt5_agent_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
    assert row["status"] == "completed"
    assert json.loads(row["result"])["account"]["login"] == 123456
    assert mt5_agent.agent_status(1)["jobs_completed"] >= 1


def test_cors_preflight_allows_put(agent_client):
    response = agent_client.options(
        "/api/mt5-trading/settings",
        headers={
            "Origin": LOCAL_ORIGIN,
            "Access-Control-Request-Method": "PUT",
            "Access-Control-Request-Headers": "content-type,x-csrf-token",
        },
    )
    assert response.status_code == 200
    assert "PUT" in response.headers["access-control-allow-methods"]
    assert response.headers["access-control-allow-credentials"] == "true"


def test_agent_cycle_status_settings_and_paper_separation(agent_client, monkeypatch):
    import agent.mt5_local_agent as local_agent

    _register(agent_client)
    fake = FakeMT5()
    settings, runtime = trading._load_state(1, postgres=False)
    trading.save_state(
        1,
        trading.TradingSettings(
            **{
                **settings.to_dict(),
                "symbol": SYMBOL,
                "timeframe": "15m",
                "magic": MAGIC,
                "expected_login": fake.login,
                "expected_server": fake.server,
            }
        ),
        runtime,
        postgres=False,
    )

    def _local_worker(user_id, kind, payload, *, timeout_seconds=45.0, **kwargs):
        assert timeout_seconds > 0
        mt5_agent.create_job(user_id, kind, payload)
        job = mt5_agent.claim_next_job()
        assert job is not None and job["kind"] == kind
        assert job["user_id"] == user_id
        answer = local_agent.execute_job(job, mt5=fake)
        assert answer["status"] == "ok", answer
        assert mt5_agent.complete_job(
            job["job_id"],
            status=answer["status"],
            result=answer.get("result"),
            error_code=answer.get("error_code", ""),
            error_message=answer.get("error_message", ""),
        )
        return answer["result"]

    monkeypatch.setattr(mt5_agent, "wait_for_job", _local_worker)
    csrf = _csrf(agent_client)

    status = agent_client.get("/api/mt5-trading/status")
    assert status.status_code == 200
    body = status.json()
    assert body["connection"] == "connected"
    assert body["bridge"].startswith("Local Windows MT5 execution agent")
    assert body["account"]["login"] == fake.login
    assert body["risk_gates"]["mode_verified"] is True
    assert body["agent"]["configured"] is True

    settings_response = agent_client.put(
        "/api/mt5-trading/settings", json={"risk_percent": 1.2}, headers=csrf
    )
    assert settings_response.status_code == 200, settings_response.text
    assert settings_response.json()["settings"]["risk_percent"] == 1.2

    cycle = agent_client.post("/api/mt5-trading/cycle", headers=csrf)
    assert cycle.status_code == 200, cycle.text
    assert cycle.json()["status"] == "executed"
    assert cycle.json()["broker_confirmed"] is True
    assert cycle.json()["order_ticket"] > 0
    history = agent_client.get("/api/mt5-trading/history").json()
    assert len(history["executions"]) == 1
    assert len(history["signals"]) == 1
    assert _paper_cash() == 10000.0

    # Emergency stop blocks any further cycle without touching verified results.
    assert agent_client.post("/api/mt5-trading/emergency-stop", headers=csrf).status_code == 200
    stopped = agent_client.post("/api/mt5-trading/cycle", headers=csrf)
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "blocked"
    assert stopped.json()["reason"] == "emergency_stop"


def test_agent_main_retries_transient_503_and_stops_on_auth_or_config(monkeypatch):
    import agent.mt5_local_agent as local_agent

    monkeypatch.setattr(local_agent, "load_env_file", lambda: None)
    monkeypatch.setattr(local_agent, "import_mt5", lambda: object())
    monkeypatch.setenv("MT5_AGENT_TOKEN", AGENT_TOKEN)
    monkeypatch.setattr(local_agent.time, "sleep", lambda _seconds: None)
    messages = []
    monkeypatch.setattr(local_agent, "log", messages.append)

    def http_error(code, body=b"{}"):
        return urllib.error.HTTPError(
            "https://example.invalid/api/mt5-agent/poll",
            code,
            "error",
            {},
            io.BytesIO(body),
        )

    sequence = iter([
        http_error(503, b'{"detail":"temporary deploy"}'),
        http_error(502),
        None,  # successful poll, then the test raises StopIteration to exit loop
    ])

    def poll_once(**kwargs):
        result = next(sequence)
        if result is not None:
            raise result
        raise KeyboardInterrupt

    monkeypatch.setattr(local_agent, "poll_once", poll_once)
    assert local_agent.main([]) == 0
    assert any("temporary HTTP error 503" in m for m in messages)
    assert any("temporary HTTP error 502" in m for m in messages)

    for code, body, expected in [
        (401, b"{}", "authentication rejected"),
        (403, b"{}", "authentication rejected"),
        (503, b'{"detail":{"code":"agent_not_configured"}}', "not configured"),
    ]:
        monkeypatch.setattr(
            local_agent, "poll_once",
            lambda *a, code=code, body=body, **kw: (_ for _ in ()).throw(http_error(code, body)),
        )
        assert local_agent.main([]) == 1
        assert any(expected in m for m in messages)


def test_poll_once_recovers_from_transient_transport_errors(agent_client, monkeypatch):
    import http.client
    import agent.mt5_local_agent as local_agent

    _register(agent_client)
    job_id = mt5_agent.create_job(1, "inspect", {"settings": trading.TradingSettings().to_dict()})
    api_url = "https://chattrader-backend-staging-nyim.onrender.com"
    monkeypatch.setattr(local_agent.time, "sleep", lambda _seconds: None)
    messages = []
    monkeypatch.setattr(local_agent, "log", messages.append)

    failures = iter([
        urllib.error.URLError(socket.gaierror(-3, "Temporary name server failure")),
        http.client.RemoteDisconnected("Remote end closed connection without response"),
    ])
    attempts = []

    def _opener(request, timeout=30):
        attempts.append((request.full_url, request.get_header("X-mt5-agent-token"), timeout))
        failure = next(failures, None)
        if failure is not None:
            raise failure
        headers = {key: value for key, value in request.headers.items() if key.lower() != "host"}
        response = agent_client.request(
            request.get_method(),
            request.full_url.replace(api_url, "", 1),
            content=request.data,
            headers=headers,
        )
        return _FakeResponse(response.content)

    outcome = local_agent.poll_once(
        api_url=api_url, token=AGENT_TOKEN, mt5=FakeMT5(), opener=_opener
    )
    assert outcome == {"job_id": job_id, "kind": "inspect", "status": "ok"}
    assert len(attempts) == 4  # 3 poll attempts + 1 signed result submission
    assert all(token == AGENT_TOKEN for _url, token, _timeout in attempts)
    assert all(timeout == 30 for _url, _token, timeout in attempts)
    assert any("transient transport error" in m and AGENT_TOKEN not in m for m in messages)
    assert _paper_cash() == 10000.0


def test_open_http_request_retries_transient_502_and_timeout(monkeypatch):
    import agent.mt5_local_agent as local_agent

    monkeypatch.setattr(local_agent.time, "sleep", lambda _seconds: None)
    calls = []

    def _opener(_request, timeout=30):
        calls.append(timeout)
        if len(calls) == 1:
            raise urllib.error.HTTPError(
                "https://example.invalid/api/mt5-agent/poll", 502, "Bad Gateway", {}, io.BytesIO(b"")
            )
        if len(calls) == 2:
            raise TimeoutError("timed out")
        return _FakeResponse(b'{"job":null}')

    request = urllib.request.Request(
        "https://example.invalid/api/mt5-agent/poll", data=b"{}", method="POST"
    )
    with local_agent._open_http_request(request, _opener, 30.0) as response:
        assert json.loads(response.read().decode("utf-8")) == {"job": None}
    assert calls == [30.0, 30.0, 30.0]


def test_open_http_request_never_retries_auth_or_config_errors(monkeypatch):
    import agent.mt5_local_agent as local_agent

    monkeypatch.setattr(local_agent.time, "sleep", lambda _seconds: None)
    calls = []

    def _opener_factory(code, body):
        def _opener(_request, timeout=30):
            calls.append(code)
            raise urllib.error.HTTPError(
                "https://example.invalid/api/mt5-agent/poll",
                code, "error", {}, io.BytesIO(body),
            )
        return _opener

    for code, body in [
        (401, b"{}"),
        (403, b"{}"),
        (503, b'{"detail":{"code":"agent_not_configured"}}'),
    ]:
        calls.clear()
        request = urllib.request.Request(
            "https://example.invalid/api/mt5-agent/poll", data=b"{}", method="POST"
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            local_agent._open_http_request(request, _opener_factory(code, body), 30)
        assert exc.value.code == code
        if code == 503:
            assert "agent_not_configured" in exc.value.read().decode()
        assert calls == [code]


def test_agent_poll_once_signed_roundtrip(agent_client):
    import agent.mt5_local_agent as local_agent

    job_id = mt5_agent.create_job(1, "inspect", {"settings": trading.TradingSettings().to_dict()})
    api_url = "https://chattrader-backend-staging-nyim.onrender.com"

    def _opener(request, timeout=30):
        headers = {key: value for key, value in request.headers.items() if key.lower() != "host"}
        response = agent_client.request(
            request.get_method(),
            request.full_url.replace(api_url, "", 1),
            content=request.data,
            headers=headers,
        )
        return _FakeResponse(response.content)

    outcome = local_agent.poll_once(
        api_url=api_url, token=AGENT_TOKEN, mt5=FakeMT5(), opener=_opener
    )
    assert outcome == {"job_id": job_id, "kind": "inspect", "status": "ok"}
    with connect(None, postgres=False) as connection:
        row = connection.execute(
            "SELECT status, result, error_code FROM mt5_agent_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
    # Broker-observed data only; no fabricated account or balance.
    assert row["status"] == "completed", row
    assert json.loads(row["result"])["account"]["login"] == 123456


def test_stale_jobs_expire_and_cannot_be_completed(agent_client):
    from datetime import datetime, timedelta, timezone

    old = (datetime.now(timezone.utc) - timedelta(seconds=150)).isoformat()
    fresh = datetime.now(timezone.utc).isoformat()
    payload = json.dumps({"settings": trading.TradingSettings().to_dict()})
    with connect(None, postgres=False) as connection:
        with connection:
            connection.executemany(
                "INSERT INTO mt5_agent_jobs "
                "(job_id, user_id, kind, payload, status, created_at, claimed_at) "
                "VALUES (?, 1, 'inspect', ?, ?, ?, ?)",
                [
                    ("stale-pending", payload, "pending", old, None),
                    ("stale-claimed", payload, "claimed", old, old),
                    ("fresh-pending", payload, "pending", fresh, None),
                ],
            )
    headers = {"X-MT5-Agent-Token": AGENT_TOKEN}
    poll = agent_client.post("/api/mt5-agent/poll", headers=headers)
    assert poll.status_code == 200
    assert poll.json()["job"]["job_id"] == "fresh-pending"

    with connect(None, postgres=False) as connection:
        rows = {
            row["job_id"]: row
            for row in connection.execute(
                "SELECT job_id, status, error_code FROM mt5_agent_jobs"
            ).fetchall()
        }
    assert rows["stale-pending"]["status"] == "expired"
    assert rows["stale-claimed"]["status"] == "expired"
    assert rows["stale-pending"]["error_code"] == "agent_timeout"

    completed_before = mt5_agent.agent_status(1)["jobs_completed"]
    stale_result = {
        "job_id": "stale-claimed",
        "status": "ok",
        "result": {"connection": "connected", "account": {"login": 123456}},
        "error_code": "",
        "error_message": "",
    }
    assert agent_client.post(
        "/api/mt5-agent/result", json=_signed(stale_result), headers=headers
    ).status_code == 409
    assert mt5_agent.agent_status(1)["jobs_completed"] == completed_before
    assert mt5_agent.complete_job("fresh-pending", status="ok", result={"connection": "connected"})


def test_local_agent_cycle_blocks_duplicate_signal(agent_client):
    import agent.mt5_local_agent as local_agent

    fake = FakeMT5()
    settings = trading.TradingSettings(
        **{
            **trading.TradingSettings().to_dict(),
            "symbol": SYMBOL,
            "timeframe": "15m",
            "magic": MAGIC,
            "expected_login": fake.login,
            "expected_server": fake.server,
        }
    )
    payload = {"settings": settings.to_dict(), "runtime": {}, "last_candle_key": ""}
    first = local_agent.run_cycle(payload, mt5=fake)
    assert first["status"] == "executed", first
    second = local_agent.run_cycle(
        {**payload, "last_candle_key": first["signal"]["signal_key"]}, mt5=FakeMT5()
    )
    assert second["status"] == "duplicate_signal"
    assert second["signal_key"] == first["signal"]["signal_key"]


def test_reconnect_delegates_to_local_agent(agent_client, monkeypatch):
    import agent.mt5_local_agent as local_agent
    from app.services import mt5_automation

    _register(agent_client)
    fake = FakeMT5()
    settings, runtime = trading._load_state(1, postgres=False)
    trading.save_state(
        1,
        trading.TradingSettings(
            **{
                **settings.to_dict(),
                "symbol": SYMBOL,
                "magic": MAGIC,
                "expected_login": fake.login,
                "expected_server": fake.server,
            }
        ),
        runtime,
        postgres=False,
    )

    def _local_worker(user_id, kind, payload, *, timeout_seconds=45.0, **kwargs):
        kinds.append(kind)
        mt5_agent.create_job(user_id, kind, payload)
        job = mt5_agent.claim_next_job()
        assert job is not None
        answer = local_agent.execute_job(job, mt5=fake)
        assert answer["status"] == "ok", answer
        assert mt5_agent.complete_job(
            job["job_id"], status=answer["status"], result=answer.get("result"),
            error_code=answer.get("error_code", ""), error_message=answer.get("error_message", ""),
        )
        return answer["result"]

    kinds = []
    monkeypatch.setattr(mt5_agent, "wait_for_job", _local_worker)
    response = agent_client.post("/api/mt5-trading/reconnect", headers=_csrf(agent_client))
    assert response.status_code == 200, response.text
    assert kinds == ["reconnect"]
    body = response.json()
    assert body["connection"] == "connected"
    assert body["bridge"].startswith("Local Windows MT5 execution agent")
    assert body["account"]["login"] == fake.login
    assert body["agent"]["configured"] is True
    assert _paper_cash() == 10000.0


def test_live_safeguards_and_agent_execution_validation(agent_client, monkeypatch):
    import agent.mt5_local_agent as local_agent
    from app.services import mt5_automation

    _register(agent_client)
    csrf = _csrf(agent_client)
    fake = FakeMT5()

    # Mode cannot switch to LIVE without explicit authorization.
    blocked = agent_client.put(
        "/api/mt5-trading/settings", json={"mode": "live"}, headers=csrf
    )
    assert blocked.status_code == 400
    assert blocked.json()["detail"]["code"] == "live_authorization_required"

    # Simulate an observed real LIVE terminal (test-only synthetic observation)
    # to verify confirmation and exact login/server matching are enforced.
    observed = {
        "login": fake.login,
        "server": fake.server,
        "trade_mode": "live",
        "is_demo": False,
    }
    monkeypatch.setattr(mt5_automation, "_agent_job", lambda *a, **kw: dict(observed))
    for payload, expected in [
        ({"login": fake.login, "server": fake.server, "confirmation_text": "no"}, "confirmation_required"),
        ({"login": fake.login + 1, "server": fake.server, "confirmation_text": "ENABLE LIVE TRADING"}, "account_mismatch"),
        ({"login": fake.login, "server": "Wrong-Server", "confirmation_text": "ENABLE LIVE TRADING"}, "account_mismatch"),
    ]:
        denied = agent_client.post("/api/mt5-trading/authorize-live", json=payload, headers=csrf)
        assert denied.status_code == 400
        assert denied.json()["detail"]["code"] == expected
    observed["trade_mode"] = "demo"
    observed["is_demo"] = True
    demo_denied = agent_client.post(
        "/api/mt5-trading/authorize-live",
        json={"login": fake.login, "server": fake.server, "confirmation_text": "ENABLE LIVE TRADING"},
        headers=csrf,
    )
    assert demo_denied.status_code == 400
    assert demo_denied.json()["detail"]["code"] == "live_requires_real_account"
    assert agent_client.get("/api/mt5-trading/status").json()["settings"]["live_authorized"] is False

    # Even if settings claim LIVE authorization, a DEMO terminal cannot produce a LIVE fill.
    settings, runtime = trading._load_state(1, postgres=False)
    live_settings = trading.TradingSettings(
        **{
            **settings.to_dict(),
            "mode": "live",
            "live_authorized": True,
            "symbol": SYMBOL,
            "magic": MAGIC,
            "expected_login": fake.login,
            "expected_server": fake.server,
        }
    )
    trading.save_state(1, live_settings, runtime, postgres=False)
    with pytest.raises(trading.MT5TradingError) as demo_exc:
        trading.verify_mode(trading.read_account(fake), live_settings)
    assert demo_exc.value.code == "live_mode_requires_real_account"

    # Obtain a genuine DEMO broker-confirmed result, then verify the server-side
    # validator refuses relabelling it as LIVE or dropping broker confirmation.
    demo_settings = trading.TradingSettings(
        **{**live_settings.to_dict(), "mode": "demo", "live_authorized": False}
    )
    payload = {"settings": demo_settings.to_dict(), "runtime": {}, "last_candle_key": ""}
    first = local_agent.run_cycle(payload, mt5=fake)
    assert first["status"] == "executed", first
    forged_live = {**first, "mode": "live"}
    with pytest.raises(trading.MT5TradingError) as exc:
        mt5_automation._validate_agent_execution(forged_live, live_settings)
    assert exc.value.code == "live_authorization_required"
    forged_real = {
        **first,
        "account": {**first["account"], "trade_mode": "live"},
    }
    with pytest.raises(trading.MT5TradingError) as exc_real:
        mt5_automation._validate_agent_execution(forged_real, demo_settings)
    assert exc_real.value.code == "demo_mode_requires_demo_account"
    tampered = {
        **first,
        "confirmation": {**first["confirmation"], "confirmed": False},
    }
    with pytest.raises(trading.MT5TradingError) as exc2:
        mt5_automation._validate_agent_execution(tampered, demo_settings)
    assert exc2.value.code == "unconfirmed_order"
    assert agent_client.post("/api/mt5-trading/emergency-stop", headers=csrf).status_code == 200
    assert agent_client.post("/api/mt5-trading/cycle", headers=csrf).json()["reason"] == "emergency_stop"


def test_explicit_terminal_path_configuration(tmp_path, monkeypatch):
    terminal_exe = tmp_path / "terminal64.exe"
    terminal_exe.write_bytes(b"")

    seen_paths: list[str | None] = []

    class PathAwareFakeMT5(FakeMT5):
        def initialize(self, path: str | None = None) -> bool:
            seen_paths.append(path)
            return super().initialize()

    fake = PathAwareFakeMT5()
    monkeypatch.setenv("MT5_TERMINAL_PATH", str(terminal_exe))
    trading.ensure_connected(fake)
    assert seen_paths == [str(terminal_exe)]

    missing_exe = tmp_path / "missing_terminal64.exe"
    monkeypatch.setenv("MT5_TERMINAL_PATH", str(missing_exe))
    with pytest.raises(trading.MT5TradingError) as exc:
        trading.ensure_connected(fake)
    assert exc.value.code == "terminal_unavailable"
    assert "does not exist" in exc.value.message
