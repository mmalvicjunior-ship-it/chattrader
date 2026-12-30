"""Local Windows MT5 execution agent tests (fake bridge, no real broker).

Covers fail-closed authentication, signed job dispatch/result validation,
automation delegation through the agent, broker-identity checks and complete
separation from paper-trading cash. No terminal, order, payment or network
endpoint is contacted.
"""

from __future__ import annotations

import http.client
import io
import json
import socket
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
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

    # Automated cycles never place orders.
    cycle = agent_client.post("/api/mt5-trading/cycle", headers=csrf)
    assert cycle.status_code == 400
    assert cycle.json()["detail"]["code"] == "confirmation_required"
    assert len(fake.deals) == 0

    preview = agent_client.post(
        "/api/mt5-trading/preview", json={"symbol": SYMBOL, "timeframe": "15m"}, headers=csrf
    )
    assert preview.status_code == 200, preview.text
    preview_data = preview.json()
    assert preview_data["status"] == "previewed"
    assert len(fake.deals) == 0
    confirmed = agent_client.post(
        "/api/mt5-trading/confirm",
        json={"intent_id": preview_data["intent_id"],
              "confirmation_token": preview_data["confirmation_token"],
              "confirmation_phrase": "CONFIRM DEMO ORDER"},
        headers=csrf,
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "executed"
    assert confirmed.json()["broker_confirmed"] is True
    assert confirmed.json()["order_ticket"] > 0
    history = agent_client.get("/api/mt5-trading/history").json()
    assert len(history["executions"]) == 1
    assert len(history["signals"]) == 1
    assert _paper_cash() == 10000.0

    # Emergency stop blocks any further preview without touching verified results.
    assert agent_client.post("/api/mt5-trading/emergency-stop", headers=csrf).status_code == 200
    stopped = agent_client.post(
        "/api/mt5-trading/preview", json={"symbol": SYMBOL}, headers=csrf
    )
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
    monkeypatch.setattr(local_agent.random, "uniform", lambda low, high: (low + high) / 2)
    messages = []
    monkeypatch.setattr(local_agent, "log", messages.append)

    # DNS failure, TCP reset, unexpected disconnect, then a timeout on the
    # signed result submission. Each category must be logged distinctly.
    poll_failures = iter([
        urllib.error.URLError(socket.gaierror(-3, "Temporary name server failure")),
        urllib.error.URLError(ConnectionResetError(10054, "Connection reset by peer")),
        http.client.RemoteDisconnected("Remote end closed connection without response"),
    ])
    result_failures = iter([TimeoutError("timed out")])
    attempts = []
    executed = []
    real_execute_job = local_agent.execute_job

    def _spy_execute_job(job, mt5=None):
        executed.append(job["job_id"])
        return real_execute_job(job, mt5=mt5)

    monkeypatch.setattr(local_agent, "execute_job", _spy_execute_job)

    def _opener(request, timeout=30):
        attempts.append((
            request.full_url,
            request.get_header("X-mt5-agent-token"),
            request.get_header("Connection"),
            timeout,
        ))
        failures = result_failures if "/result" in request.full_url else poll_failures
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
    assert len(attempts) == 6  # 4 poll attempts + 2 signed result attempts
    assert executed == [job_id]
    assert all(token == AGENT_TOKEN and conn == "close" for _url, token, conn, _t in attempts)
    assert all(timeout == 30 for _url, _token, _conn, timeout in attempts)
    assert any(m.startswith("dns failure (URLError/gaierror)") for m in messages)
    assert any(m.startswith("connection failure (URLError/ConnectionResetError)") for m in messages)
    assert any(m.startswith("connection failure (RemoteDisconnected)") for m in messages)
    assert any(m.startswith("timeout failure (TimeoutError)") for m in messages)
    assert all(AGENT_TOKEN not in m for m in messages)
    assert _paper_cash() == 10000.0


def test_open_http_request_backoff_is_exponential_jittered_and_bounded(monkeypatch):
    import agent.mt5_local_agent as local_agent

    sleeps = []
    ceilings = []
    monkeypatch.setattr(local_agent.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        local_agent.random, "uniform",
        lambda low, high: (ceilings.append(high) or (low + high) / 2),
    )
    calls = []

    def _opener(_request, timeout=30):
        calls.append(timeout)
        raise urllib.error.URLError(socket.gaierror(-3, "Temporary name server failure"))

    request = urllib.request.Request(
        "https://example.invalid/api/mt5-agent/poll", data=b"{}", method="POST"
    )
    with pytest.raises(urllib.error.URLError):
        local_agent._open_http_request(request, _opener, 30.0)
    assert len(calls) == local_agent.HTTP_MAX_ATTEMPTS == 4
    assert ceilings == [0.5, 1.0, 2.0]
    assert all(0.5 * cap <= delay <= cap for cap, delay in zip(ceilings, sleeps))
    assert sleeps[0] < sleeps[1] < sleeps[2]
    assert all(delay <= local_agent.HTTP_BACKOFF_CAP_SECONDS for delay in sleeps)


def test_error_category_and_type_hide_sensitive_reason_text():
    import http.client
    import agent.mt5_local_agent as local_agent

    cases = [
        (urllib.error.URLError(socket.gaierror(-3, "Temporary name server failure")), "dns"),
        (urllib.error.URLError("getaddrinfo failed for host"), "dns"),
        (urllib.error.URLError(ConnectionResetError(10054, "reset")), "connection"),
        (http.client.RemoteDisconnected("Remote end closed connection"), "connection"),
        (TimeoutError("timed out"), "timeout"),
        (urllib.error.URLError(socket.timeout("The read operation timed out")), "timeout"),
        (
            urllib.error.HTTPError(
                "https://example.invalid/api/mt5-agent/poll", 401, "Unauthorized", {}, None
            ),
            "authentication",
        ),
        (
            urllib.error.HTTPError(
                "https://example.invalid/api/mt5-agent/poll", 503, "Unavailable", {}, None
            ),
            "http",
        ),
    ]
    for error, expected in cases:
        assert local_agent._error_category(error) == expected
    sensitive = urllib.error.URLError(socket.gaierror(-3, "MT5_AGENT_TOKEN=should-never-log"))
    assert local_agent._error_type(sensitive) == "URLError/gaierror"
    assert "should-never-log" not in local_agent._error_type(sensitive)


def test_poll_once_treats_lost_result_response_as_already_recorded(agent_client, monkeypatch):
    import agent.mt5_local_agent as local_agent

    _register(agent_client)
    job_id = mt5_agent.create_job(1, "inspect", {"settings": trading.TradingSettings().to_dict()})
    api_url = "https://chattrader-backend-staging-nyim.onrender.com"
    messages = []
    monkeypatch.setattr(local_agent, "log", messages.append)
    executed = []
    real_execute_job = local_agent.execute_job

    def _commit_then_lose_response(job, mt5=None):
        answer = real_execute_job(job, mt5=mt5)
        executed.append(job["job_id"])
        # Simulate the backend committing the result but the HTTPS reply dropping.
        assert mt5_agent.complete_job(
            job["job_id"], status=answer["status"], result=answer.get("result")
        )
        return answer

    monkeypatch.setattr(local_agent, "execute_job", _commit_then_lose_response)

    def _opener(request, timeout=30):
        headers = {key: value for key, value in request.headers.items() if key.lower() != "host"}
        response = agent_client.request(
            request.get_method(),
            request.full_url.replace(api_url, "", 1),
            content=request.data,
            headers=headers,
        )
        if response.status_code >= 400:
            raise urllib.error.HTTPError(
                request.full_url, response.status_code, "Conflict", {}, io.BytesIO(response.content)
            )
        return _FakeResponse(response.content)

    outcome = local_agent.poll_once(
        api_url=api_url, token=AGENT_TOKEN, mt5=FakeMT5(), opener=_opener
    )
    assert outcome == {"job_id": job_id, "kind": "inspect", "status": "ok"}
    assert executed == [job_id]
    assert any("already recorded (HTTP 409); no duplicate action" in m for m in messages)
    with connect(None, postgres=False) as connection:
        rows = connection.execute(
            "SELECT status FROM mt5_agent_jobs WHERE job_id = ?", (job_id,)
        ).fetchall()
    assert [row["status"] for row in rows] == ["completed"]


def test_agent_main_loop_backs_off_on_network_failure_and_resumes(monkeypatch):
    import agent.mt5_local_agent as local_agent

    monkeypatch.setattr(local_agent, "load_env_file", lambda: None)
    monkeypatch.setattr(local_agent, "import_mt5", lambda: object())
    monkeypatch.setenv("MT5_AGENT_TOKEN", AGENT_TOKEN)
    monkeypatch.setenv("MT5_AGENT_POLL_INTERVAL", "2")
    sleeps = []
    ceilings = []
    monkeypatch.setattr(local_agent.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        local_agent.random, "uniform",
        lambda low, high: (ceilings.append(high) or (low + high) / 2),
    )
    messages = []
    monkeypatch.setattr(local_agent, "log", messages.append)

    failures = iter([
        urllib.error.URLError(socket.gaierror(-3, "Temporary name server failure")),
        urllib.error.URLError(ConnectionResetError(10054, "Connection reset by peer")),
        TimeoutError("timed out"),
        None,  # connectivity returns; next poll raises KeyboardInterrupt to exit
    ])
    polls = []

    def _poll_once(**kwargs):
        polls.append(kwargs["timeout"])
        failure = next(failures, None)
        if failure is not None:
            raise failure
        if len(polls) == 4:
            return None
        raise KeyboardInterrupt

    monkeypatch.setattr(local_agent, "poll_once", _poll_once)
    assert local_agent.main([]) == 0
    assert polls == [30.0] * 5  # 3 failed cycles, 1 recovered cycle, 1 interrupted cycle
    assert ceilings == [2.0, 4.0, 8.0]
    assert sleeps == [1.5, 3.0, 6.0, 2.0]  # exponential recovery, then normal cadence
    assert any(m.startswith("dns failure (URLError/gaierror); reconnecting") for m in messages)
    assert any(m.startswith("connection failure (URLError/ConnectionResetError); reconnecting") for m in messages)
    assert any(m.startswith("timeout failure (TimeoutError); reconnecting") for m in messages)
    assert "connectivity restored; heartbeat and polling resumed" in messages
    assert all(AGENT_TOKEN not in m for m in messages)


def test_agent_main_loop_recovery_backoff_stays_bounded(monkeypatch):
    import agent.mt5_local_agent as local_agent

    monkeypatch.setattr(local_agent, "load_env_file", lambda: None)
    monkeypatch.setattr(local_agent, "import_mt5", lambda: object())
    monkeypatch.setenv("MT5_AGENT_TOKEN", AGENT_TOKEN)
    sleeps = []
    ceilings = []
    monkeypatch.setattr(local_agent.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        local_agent.random, "uniform",
        lambda low, high: (ceilings.append(high) or (low + high) / 2),
    )
    messages = []
    monkeypatch.setattr(local_agent, "log", messages.append)
    def _raise_next(**_kwargs):
        outcome = next(sequence)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    sequence = iter([TimeoutError("timed out")] * 9 + [KeyboardInterrupt()])
    monkeypatch.setattr(local_agent, "poll_once", _raise_next)

    assert local_agent.main([]) == 0
    assert ceilings == [2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0, 30.0, 30.0]
    assert len(sleeps) == 9
    assert all(delay <= local_agent.LOOP_BACKOFF_CAP_SECONDS for delay in sleeps)
    assert all(AGENT_TOKEN not in m for m in messages)


def test_build_opener_uses_bounded_https_handler_without_global_side_effects(monkeypatch):
    import agent.mt5_local_agent as local_agent

    before = getattr(urllib.request, "_opener", None)
    opener = local_agent._build_opener(30.0)
    assert getattr(urllib.request, "_opener", None) is before
    assert any(
        handler.__class__.__name__ == "_BoundedHTTPSHandler"
        for handler in opener.handlers
    )
    assert local_agent.HTTP_CONNECT_TIMEOUT_SECONDS <= 30.0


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
    messages = []
    monkeypatch.setattr(local_agent, "log", messages.append)

    def _opener_factory(code, body):
        def _opener(_request, timeout=30):
            calls.append(code)
            raise urllib.error.HTTPError(
                "https://example.invalid/api/mt5-agent/poll",
                code, "error", {}, io.BytesIO(body),
            )
        return _opener

    for code, body, category in [
        (401, b"{}", "authentication failure"),
        (403, b"{}", "authentication failure"),
        (503, b'{"detail":{"code":"agent_not_configured"}}', "http failure"),
        (400, b"{}", "http failure"),
    ]:
        calls.clear()
        messages.clear()
        request = urllib.request.Request(
            "https://example.invalid/api/mt5-agent/poll", data=b"{}", method="POST"
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            local_agent._open_http_request(request, _opener_factory(code, body), 30)
        assert exc.value.code == code
        if code == 503:
            assert "agent_not_configured" in exc.value.read().decode()
        assert calls == [code]
        assert any(m.startswith(category) for m in messages)
        assert all(AGENT_TOKEN not in m for m in messages)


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


def test_local_agent_cycle_requires_explicit_confirmation(agent_client, tmp_path, monkeypatch):
    import agent.mt5_local_agent as local_agent

    monkeypatch.setenv("MT5_AGENT_LEDGER_PATH", str(tmp_path / "ledger.json"))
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
    assert first["status"] == "blocked"
    assert first["reason"] == "confirmation_required"
    assert len(fake.deals) == 0

    preview = local_agent.run_preview(
        {**payload, "client_order_id": "CT-agent-preview", "symbol": SYMBOL, "timeframe": "15m"},
        mt5=fake,
    )
    assert preview["status"] == "previewed", preview
    assert len(fake.deals) == 0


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


def test_live_safeguards_and_agent_execution_validation(agent_client, monkeypatch, tmp_path):
    import agent.mt5_local_agent as local_agent
    from app.services import mt5_automation

    monkeypatch.setenv("MT5_AGENT_LEDGER_PATH", str(tmp_path / "ledger.json"))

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
    cid = "CT-live-safeguards"
    preview = local_agent.run_preview(
        {**payload, "client_order_id": cid, "symbol": SYMBOL, "timeframe": "15m"}, mt5=fake
    )
    assert preview["status"] == "previewed", preview
    first = local_agent.run_execute_order(
        {
            **payload,
            "mode": "demo",
            "confirmed": True,
            "confirmation_phrase_verified": True,
            "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=600)).isoformat(),
            "client_order_id": cid,
            "signal": preview["signal"],
            "plan": {
                **preview,
                "price": preview["entry_price"],
                "sl": preview["stop_loss"],
                "tp": preview["take_profit"],
                "client_order_id": cid,
            },
        },
        mt5=fake,
    )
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
    monkeypatch.setattr(
        mt5_automation, "_agent_job",
        lambda user_id, kind, settings, runtime, **kw: local_agent.execute_job(
            {"kind": kind, "payload": {
                "settings": settings.to_dict(), "runtime": runtime.__dict__,
                **(kw.get("extra_payload") or {}),
            }}, mt5=fake
        )["result"],
    )
    blocked_preview = agent_client.post(
        "/api/mt5-trading/preview", json={"symbol": SYMBOL}, headers=csrf
    )
    assert blocked_preview.status_code == 200, blocked_preview.text
    assert blocked_preview.json()["reason"] == "emergency_stop"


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


class _FailingReadResponse:
    """Simulates ``HTTPResponse.read()`` accumulating chunks until EOF or error."""

    def __init__(self, chunks: list[bytes | BaseException]) -> None:
        self._chunks = list(chunks)
        self.closed = False
        self.bytes_delivered = 0

    def read(self) -> bytes:
        buffer = bytearray()
        while self._chunks:
            item = self._chunks.pop(0)
            if isinstance(item, BaseException):
                raise item
            buffer.extend(item)
        self.bytes_delivered = len(buffer)
        return bytes(buffer)

    def close(self) -> None:
        self.closed = True


class _FailingReadHTTPErrorStream(io.BytesIO):
    def read(self, *args, **kwargs):
        raise http.client.IncompleteRead(b"", 100)


def _backend_opener(agent_client, api_url: str):
    def _opener(request, timeout=30):
        headers = {key: value for key, value in request.headers.items() if key.lower() != "host"}
        response = agent_client.request(
            request.get_method(),
            request.full_url.replace(api_url, "", 1),
            content=request.data,
            headers=headers,
        )
        if response.status_code >= 400:
            raise urllib.error.HTTPError(
                request.full_url, response.status_code, "error", {}, io.BytesIO(response.content)
            )
        return _FailingReadResponse([response.content])

    return _opener


def test_incomplete_read_on_poll_and_result_recovers_without_duplicate_actions(agent_client, monkeypatch):
    import agent.mt5_local_agent as local_agent

    _register(agent_client)
    job_id = mt5_agent.create_job(1, "inspect", {"settings": trading.TradingSettings().to_dict()})
    api_url = "https://chattrader-backend-staging-nyim.onrender.com"
    sleeps = []
    monkeypatch.setattr(local_agent.time, "sleep", sleeps.append)
    monkeypatch.setattr(local_agent.random, "uniform", lambda low, high: (low + high) / 2)
    messages = []
    monkeypatch.setattr(local_agent, "log", messages.append)

    partial_poll = b'{"job":{"job_id":"MT5J-FORGED-PARTIAL"'
    incomplete_poll_response = _FailingReadResponse([
        http.client.IncompleteRead(partial_poll, 400)
    ])
    incomplete_result_response = _FailingReadResponse([
        b'{"accepted":',
        http.client.IncompleteRead(b'{"accepted":', 20),
    ])
    real_opener = _backend_opener(agent_client, api_url)
    poll_calls = []
    result_calls = []
    executed = []
    real_execute_job = local_agent.execute_job

    def _spy_execute_job(job, mt5=None):
        executed.append(job["job_id"])
        return real_execute_job(job, mt5=mt5)

    monkeypatch.setattr(local_agent, "execute_job", _spy_execute_job)

    def _opener(request, timeout=30):
        if "/result" in request.full_url:
            result_calls.append(request)
            if len(result_calls) == 1:
                return incomplete_result_response
        else:
            poll_calls.append(request)
            if len(poll_calls) == 1:
                return incomplete_poll_response
        return real_opener(request, timeout=timeout)

    outcome = local_agent.poll_once(
        api_url=api_url, token=AGENT_TOKEN, mt5=FakeMT5(), opener=_opener
    )
    assert outcome == {"job_id": job_id, "kind": "inspect", "status": "ok"}
    assert len(poll_calls) == 2 and len(result_calls) == 2
    assert executed == [job_id]
    assert incomplete_poll_response.closed is True
    assert incomplete_result_response.closed is True
    assert incomplete_poll_response.bytes_delivered == 0
    assert incomplete_result_response.bytes_delivered == 0
    assert sleeps == [0.375, 0.375]
    assert any(m.startswith("incomplete response failure (IncompleteRead)") for m in messages)
    assert all(AGENT_TOKEN not in m and "FORGED" not in m for m in messages)

    with connect(None, postgres=False) as connection:
        row = connection.execute(
            "SELECT status, result FROM mt5_agent_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
    assert row["status"] == "completed"
    assert json.loads(row["result"])["account"]["login"] == 123456
    status = mt5_agent.agent_status(1)
    assert status["jobs_completed"] >= 1
    assert status["connected"] is True
    assert _paper_cash() == 10000.0


def test_truncated_json_without_length_is_discarded_and_never_parsed(monkeypatch):
    import agent.mt5_local_agent as local_agent

    monkeypatch.setattr(local_agent.time, "sleep", lambda _s: None)
    messages = []
    monkeypatch.setattr(local_agent, "log", messages.append)
    partial_response = _FailingReadResponse([b'{"job": {"job_id": "partial'])  # clean EOF mid-JSON
    good_response = _FailingReadResponse([b'{"job": null}'])
    calls = []

    def _opener(_request, timeout=30):
        calls.append(timeout)
        return partial_response if len(calls) == 1 else good_response

    request = urllib.request.Request(
        "https://example.invalid/api/mt5-agent/poll",
        data=b"{}", method="POST",
        headers={"X-MT5-Agent-Token": AGENT_TOKEN},
    )
    result = local_agent._request_json(request, _opener, 30.0)
    assert result == {"job": None}
    assert calls == [30.0, 30.0]
    assert partial_response.closed is True
    assert any(m.startswith("incomplete response failure (HTTPException)") for m in messages)
    assert all("partial" not in m and AGENT_TOKEN not in m for m in messages)


def test_main_loop_survives_repeated_incomplete_reads_and_resumes(monkeypatch):
    import agent.mt5_local_agent as local_agent

    monkeypatch.setattr(local_agent, "load_env_file", lambda: None)
    monkeypatch.setattr(local_agent, "import_mt5", lambda: object())
    monkeypatch.delenv("MT5_TERMINAL_PATH", raising=False)
    monkeypatch.setenv("MT5_AGENT_TOKEN", AGENT_TOKEN)
    sleeps = []
    monkeypatch.setattr(local_agent.time, "sleep", sleeps.append)
    messages = []
    monkeypatch.setattr(local_agent, "log", messages.append)
    state = {"degraded": True, "polls": 0}

    class _FakeOpener:
        def open(self, _request, timeout=30):
            state["polls"] += 1
            if state["polls"] >= 6:
                raise KeyboardInterrupt
            if state["degraded"]:
                return _FailingReadResponse([http.client.IncompleteRead(b'{"job":', 120)])
            return _FailingReadResponse([b'{"job":null}'])

    monkeypatch.setattr(local_agent, "_build_opener", lambda timeout: _FakeOpener())

    def _sleep_then_flip(seconds):
        sleeps.append(seconds)
        # After the 4th failed attempt, network recovers.
        if state["polls"] >= local_agent.HTTP_MAX_ATTEMPTS:
            state["degraded"] = False

    monkeypatch.setattr(local_agent.time, "sleep", _sleep_then_flip)
    assert local_agent.main([]) == 0
    assert state["polls"] == 6  # 4 failed attempts + recovered poll + interrupted next poll
    assert len(sleeps) == 5  # 3 backoff sleeps + 1 outer reconnect sleep + 1 normal interval sleep
    assert any("incomplete response failure (IncompleteRead); giving up" in m for m in messages)
    assert "connectivity restored; heartbeat and polling resumed" in messages
    assert all(AGENT_TOKEN not in m for m in messages)


def test_incomplete_auth_and_config_error_bodies_never_retry(monkeypatch):
    import agent.mt5_local_agent as local_agent

    monkeypatch.setattr(local_agent.time, "sleep", lambda _s: None)
    monkeypatch.setattr(local_agent, "log", lambda _m: None)
    for code, body, expected_calls in [
        (401, b"{}", 1),
        (403, b"{}", 1),
        (503, b'{"detail":{"code":"agent_not_configured"}}', 1),
    ]:
        calls = []

        def _auth_error(request, timeout=30, code=code, body=body):
            calls.append(1)
            stream = _FailingReadHTTPErrorStream() if code == 401 else io.BytesIO(body)
            raise urllib.error.HTTPError(
                request.full_url, code, "error", {}, stream
            )

        req = urllib.request.Request(
            "https://example.invalid/api/mt5-agent/poll", data=b"{}", method="POST"
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            local_agent._request_json(req, _auth_error, 30.0)
        assert exc.value.code == code
        assert len(calls) == expected_calls


def test_incomplete_read_after_committed_result_never_duplicates_execution(agent_client, monkeypatch):
    import agent.mt5_local_agent as local_agent

    _register(agent_client)
    job_id = mt5_agent.create_job(1, "inspect", {"settings": trading.TradingSettings().to_dict()})
    api_url = "https://chattrader-backend-staging-nyim.onrender.com"
    monkeypatch.setattr(local_agent.time, "sleep", lambda _s: None)
    messages = []
    monkeypatch.setattr(local_agent, "log", messages.append)
    real_execute_job = local_agent.execute_job
    executed = []
    result_posts = []

    def _spy_execute_job(job, mt5=None):
        executed.append(job["job_id"])
        return real_execute_job(job, mt5=mt5)

    monkeypatch.setattr(local_agent, "execute_job", _spy_execute_job)
    inner = _backend_opener(agent_client, api_url)

    def _opener(request, timeout=30):
        if "/result" in request.full_url:
            result_posts.append(request)
            # Forward the POST so the backend commits it, then simulate the
            # response stream dropping before the body arrives.
            if len(result_posts) == 1:
                try:
                    inner(request, timeout=timeout)
                except urllib.error.HTTPError:
                    raise
                raise http.client.IncompleteRead(b'{"accepted"', 50)
        return inner(request, timeout=timeout)

    outcome = local_agent.poll_once(
        api_url=api_url, token=AGENT_TOKEN, mt5=FakeMT5(), opener=_opener
    )
    assert outcome == {"job_id": job_id, "kind": "inspect", "status": "ok"}
    assert len(result_posts) == 2  # committed post + one fresh retry that received 409
    assert executed == [job_id]
    assert any("already recorded (HTTP 409); no duplicate action" in m for m in messages)
    with connect(None, postgres=False) as connection:
        row = connection.execute(
            "SELECT status FROM mt5_agent_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
    assert row["status"] == "completed"
    assert mt5_agent.agent_status(1)["jobs_completed"] == 1
    assert _paper_cash() == 10000.0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch launcher tests")
def test_launcher_selects_real_python_312_without_touching_terminal(tmp_path):
    import os
    import shutil
    import subprocess

    py312 = Path(os.path.expandvars(r"%LOCALAPPDATA%\Python\pythoncore-3.12-64\python.exe"))
    if not py312.is_file():
        pytest.skip("Python 3.12 pythoncore install not present")
    launcher = tmp_path / "start_agent.bat"
    shutil.copyfile(Path(__file__).resolve().parents[2] / "agent" / "start_agent.bat", launcher)
    (tmp_path / ".env").write_text("MT5_AGENT_TOKEN=dummy-not-used-by-select\n", encoding="ascii")
    result = subprocess.run(
        ["cmd", "/c", str(launcher), "--select-python"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Selected Python interpreter:" in result.stdout
    assert str(py312) in result.stdout
    assert "Python version: 3.12." in result.stdout
    assert "py -3.13\n" not in result.stdout.replace("\r\n", "\n")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch launcher tests")
def test_launcher_rejects_unavailable_and_mismatched_python_versions(tmp_path):
    import os
    import shutil
    import subprocess

    py312 = Path(os.path.expandvars(r"%LOCALAPPDATA%\Python\pythoncore-3.12-64\python.exe"))
    if not py312.is_file():
        pytest.skip("Python 3.12 pythoncore install not present")
    launcher = tmp_path / "start_agent.bat"
    shutil.copyfile(Path(__file__).resolve().parents[2] / "agent" / "start_agent.bat", launcher)
    (tmp_path / ".env").write_text("MT5_AGENT_TOKEN=dummy-not-used-by-select\n", encoding="ascii")

    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    # Simulate: 3.13 shim returns negative 0xA0000006 exit code; 3.13 fallback claims
    # exit code 0 while actually launching Python 3.12; 3.12 is real Python 3.12.
    shim_code = (
        "@echo off\r\n"
        f'if "%~1"=="-3.12" (\r\n  "{py312}" %2 %3\r\n  exit /b %errorlevel%\r\n)\r\n'
        f'if "%~1"=="-3.13" (\r\n  "{py312}" %2 %3\r\n  exit /b %errorlevel%\r\n)\r\n'
        "exit /b -1610612730\r\n"
    )
    (shim_dir / "py.cmd").write_text(shim_code, encoding="ascii")
    env = dict(os.environ)
    env["PATH"] = f"{shim_dir};{env.get('PATH', '')}"
    # Hide hardcoded Program Files / LOCALAPPDATA candidates from selection by pointing
    # LOCALAPPDATA at an empty directory (Program Files Python312 does not exist here).
    empty_local = tmp_path / "empty_localappdata"
    empty_local.mkdir()
    env["LOCALAPPDATA"] = str(empty_local)
    result = subprocess.run(
        ["cmd", "/c", str(launcher), "--select-python"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Selected Python interpreter: py -3.12" in result.stdout
    assert "Python version: 3.12." in result.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch launcher tests")
def test_launcher_falls_back_to_direct_python312_path_when_py_missing(tmp_path):
    import os
    import shutil
    import subprocess

    py312 = Path(os.path.expandvars(r"%LOCALAPPDATA%\Python\pythoncore-3.12-64\python.exe"))
    if not py312.is_file():
        pytest.skip("Python 3.12 pythoncore install not present")
    if Path(r"C:\Program Files\Python312\python.exe").is_file():
        pytest.skip("Other Python312 under Program Files present")

    launcher = tmp_path / "start_agent.bat"
    shutil.copyfile(Path(__file__).resolve().parents[2] / "agent" / "start_agent.bat", launcher)
    (tmp_path / ".env").write_text("MT5_AGENT_TOKEN=dummy-not-used-by-select\n", encoding="ascii")
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    (shim_dir / "py.cmd").write_text("@echo off\r\nexit /b -1610612730\r\n", encoding="ascii")

    env = dict(os.environ)
    # Only the failing py.cmd and Windows System32 on PATH: no py.exe, no python on PATH.
    env["PATH"] = f"{shim_dir};{os.path.join(os.environ['SystemRoot'], 'System32')}"
    result = subprocess.run(
        ["cmd", "/c", str(launcher), "--select-python"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert str(py312) in result.stdout
    assert "Python version: 3.12." in result.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch launcher tests")
def test_launcher_never_auto_installs_when_no_interpreter_found(tmp_path):
    import os
    import shutil
    import subprocess

    if Path(r"C:\Program Files\Python312\python.exe").is_file() or Path(
        r"C:\Program Files\Python311\python.exe"
    ).is_file() or Path(r"C:\Program Files\Python313\python.exe").is_file():
        pytest.skip("System-wide Python candidate present")

    launcher = tmp_path / "start_agent.bat"
    shutil.copyfile(Path(__file__).resolve().parents[2] / "agent" / "start_agent.bat", launcher)
    (tmp_path / ".env").write_text("MT5_AGENT_TOKEN=dummy-not-used-by-select\n", encoding="ascii")
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    marker = tmp_path / "install_attempted.txt"
    (shim_dir / "py.cmd").write_text("@echo off\r\nexit /b -1610612730\r\n", encoding="ascii")
    (shim_dir / "pip.cmd").write_text(
        f'@echo off\r\necho called > "{marker}"\r\n', encoding="ascii"
    )
    (shim_dir / "python.cmd").write_text("@echo off\r\nexit /b 1\r\n", encoding="ascii")

    env = dict(os.environ)
    env["LOCALAPPDATA"] = str(tmp_path / "empty_localappdata")
    env["PATH"] = f"{shim_dir};{os.path.join(os.environ['SystemRoot'], 'System32')}"
    result = subprocess.run(
        ["cmd", "/c", str(launcher), "--select-python"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "never installs Python or packages automatically" in result.stdout
    assert not marker.exists()
