"""Focused tests for registration, sign-in, sessions, CSRF, and secrets.

These tests opt out of the shared bypass user. Each test gets its own temporary
auth database and per-user data root, so the real local databases are never
read, written, or reset.
"""

from __future__ import annotations

import sqlite3
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.responses import Response

from app.auth import (
    csrf_cookie_name,
    get_current_user,
    reset_auth_state,
    session_cookie_name,
    session_cookie_samesite,
    session_cookie_secure,
    set_session_cookies,
)
from app.main import app
from app.services.auth_storage import (
    DuplicateAccountError,
    get_auth_secret,
    get_auth_store,
    validate_auth_configuration,
)
from app.services.user_services import clear_user_services

pytestmark = pytest.mark.real_auth

STRONG_SECRET = "unit-test-secret-0123456789abcdef0123456789abcdef"


def set_production_configuration(monkeypatch, tmp_path):
    for name in (
        "AUTH_COOKIE_DOMAIN",
        "AUTH_COOKIE_SAMESITE",
        "AUTH_SESSION_COOKIE",
        "AUTH_CSRF_COOKIE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AUTH_SECRET", STRONG_SECRET)
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "true")
    monkeypatch.setenv("CORS_ORIGINS", "https://app.example.com")
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.1")
    monkeypatch.setenv("AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("USER_DATA_ROOT", str(tmp_path / "users"))
    monkeypatch.setenv("PAPER_TRADING_DB_PATH", str(tmp_path / "legacy-paper.sqlite3"))
    monkeypatch.setenv("DEMO_SIMULATION_DB_PATH", str(tmp_path / "legacy-demo.sqlite3"))


@pytest.fixture
def auth_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("USER_DATA_ROOT", str(tmp_path / "users"))
    monkeypatch.setenv("AUTH_SECRET", STRONG_SECRET)
    for name in (
        "APP_ENV",
        "ENVIRONMENT",
        "AUTH_MAX_FAILED_ATTEMPTS",
        "AUTH_IP_MAX_FAILED_ATTEMPTS",
        "AUTH_LOCKOUT_SECONDS",
        "AUTH_FAILURE_WINDOW_SECONDS",
        "AUTH_COOKIE_SECURE",
        "AUTH_COOKIE_SAMESITE",
        "AUTH_SESSION_SECONDS",
        "AUTH_SESSION_DAYS",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_auth_state()
    clear_user_services()
    yield
    reset_auth_state()
    clear_user_services()


@pytest.fixture
def client(auth_env):
    with TestClient(app) as test_client:
        yield test_client


def register(client: TestClient, email: str = "alice@example.com", password: str = "correct-horse"):
    return client.post(
        "/api/auth/register", json={"email": email, "password": password}
    )


def csrf_headers(client: TestClient) -> dict[str, str]:
    token = client.cookies.get(csrf_cookie_name())
    return {"X-CSRF-Token": token} if token else {}


def test_register_signs_in_and_creates_a_private_paper_account(client):
    response = register(client, "Alice@Example.com", "correct-horse")

    assert response.status_code == 201
    body = response.json()
    assert body["user"]["email"] == "alice@example.com"
    assert "token" not in body
    assert "password" not in body
    assert "password_hash" not in str(body)

    set_cookies = response.headers.get_list("set-cookie")
    session_cookie = next(c for c in set_cookies if c.startswith(f"{session_cookie_name()}="))
    csrf_cookie = next(c for c in set_cookies if c.startswith(f"{csrf_cookie_name()}="))
    assert "HttpOnly" in session_cookie
    assert "SameSite=lax" in session_cookie
    assert "Path=/" in session_cookie
    assert "HttpOnly" not in csrf_cookie

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["user"]["email"] == "alice@example.com"

    account = client.get("/api/paper/account")
    assert account.status_code == 200
    snapshot = account.json()
    assert snapshot["cash"] == 10_000.0
    assert snapshot["trades"] == []
    assert snapshot["positions"] == []


def test_duplicate_registration_is_rejected_case_insensitively(client):
    assert register(client, "alice@example.com", "correct-horse").status_code == 201

    duplicate = register(client, "ALICE@example.com", "another-password")
    assert duplicate.status_code == 409
    assert "already exists" in duplicate.json()["detail"].lower()


def test_invalid_registration_input_is_rejected_without_creating_accounts(client):
    assert register(client, "not-an-email", "correct-horse").status_code == 400
    assert register(client, "short@example.com", "short").status_code == 400
    assert register(client, "spaces@example.com", "        ").status_code == 400

    assert get_auth_store().count_users() == 0
    assert client.get("/api/auth/me").status_code == 401


def _session_count() -> int:
    connection = sqlite3.connect(get_auth_store().db_path)
    try:
        return int(connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
    finally:
        connection.close()


def test_failed_registration_leaves_no_partial_records(client):
    store = get_auth_store()

    # Rejected input must not create a user or a session.
    assert register(client, "not-an-email", "correct-horse").status_code == 400
    assert register(client, "weak@example.com", "short").status_code == 400
    assert store.count_users() == 0
    assert _session_count() == 0

    # A valid account is created once, with exactly one session.
    assert register(client, "dup@example.com", "correct-horse").status_code == 201
    assert store.count_users() == 1
    assert _session_count() == 1

    # A duplicate attempt must not add a user or a second session.
    duplicate = register(client, "DUP@example.com", "correct-horse")
    assert duplicate.status_code == 409
    assert store.count_users() == 1
    assert _session_count() == 1
    assert client.get("/api/auth/me").json()["user"]["email"] == "dup@example.com"


def test_concurrent_registrations_create_one_account_per_distinct_email(client):
    store = get_auth_store()

    def attempt(index: int) -> str:
        try:
            store.create_user(f"parallel{index}@example.com", "correct-horse")
            return "created"
        except DuplicateAccountError:
            return "duplicate"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(12)))

    assert results == ["created"] * 12
    assert store.count_users() == 12


def test_concurrent_registrations_for_the_same_email_create_exactly_one_account(client):
    store = get_auth_store()

    def attempt(_index: int) -> str:
        try:
            store.create_user("race@example.com", "correct-horse")
            return "created"
        except DuplicateAccountError:
            return "duplicate"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))

    assert results.count("created") == 1
    assert results.count("duplicate") == 7
    assert store.count_users() == 1


def test_login_and_logout_flow(client):
    assert register(client).status_code == 201

    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/auth/me").status_code == 401

    login = client.post(
        "/api/auth/login",
        json={"email": "ALICE@example.com", "password": "correct-horse"},
    )
    assert login.status_code == 200
    assert login.json()["user"]["email"] == "alice@example.com"
    assert client.get("/api/auth/me").status_code == 200

    # Logout is idempotent and never requires a CSRF header.
    assert client.post("/api/auth/logout").status_code == 200
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/auth/me").status_code == 401


def test_invalid_credentials_use_the_same_generic_message(client):
    assert register(client).status_code == 201
    assert client.post("/api/auth/logout").status_code == 200

    wrong_password = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "wrong-password"},
    )
    unknown_email = client.post(
        "/api/auth/login",
        json={"email": "nobody@example.com", "password": "wrong-password"},
    )

    assert wrong_password.status_code == 401
    assert unknown_email.status_code == 401
    assert wrong_password.json()["detail"] == "Invalid email or password."
    assert unknown_email.json()["detail"] == "Invalid email or password."


def test_repeated_failures_are_rate_limited(client, monkeypatch):
    monkeypatch.setenv("AUTH_MAX_FAILED_ATTEMPTS", "3")
    monkeypatch.setenv("AUTH_LOCKOUT_SECONDS", "60")
    monkeypatch.setenv("AUTH_FAILURE_WINDOW_SECONDS", "300")

    assert register(client).status_code == 201
    assert client.post("/api/auth/logout").status_code == 200

    for _ in range(3):
        failed = client.post(
            "/api/auth/login",
            json={"email": "alice@example.com", "password": "wrong-password"},
        )
        assert failed.status_code == 401

    locked = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "wrong-password"},
    )
    assert locked.status_code == 429
    assert int(locked.headers["Retry-After"]) > 0
    assert "too many" in locked.json()["detail"].lower()

    # Even the correct password stays locked until the window expires.
    still_locked = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "correct-horse"},
    )
    assert still_locked.status_code == 429


def test_account_lockout_does_not_lock_other_accounts_on_the_same_ip(client, monkeypatch):
    monkeypatch.setenv("AUTH_MAX_FAILED_ATTEMPTS", "3")
    monkeypatch.setenv("AUTH_IP_MAX_FAILED_ATTEMPTS", "20")
    monkeypatch.setenv("AUTH_LOCKOUT_SECONDS", "60")
    monkeypatch.setenv("AUTH_FAILURE_WINDOW_SECONDS", "300")

    assert register(client, "alice@example.com", "correct-horse").status_code == 201
    assert register(client, "bob@example.com", "correct-horse").status_code == 201
    assert client.post("/api/auth/logout").status_code == 200

    for _ in range(3):
        assert (
            client.post(
                "/api/auth/login",
                json={"email": "alice@example.com", "password": "wrong-password"},
            ).status_code
            == 401
        )

    locked = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "correct-horse"},
    )
    assert locked.status_code == 429

    # A different account on the same IP is not locked by Alice's failures.
    bob_login = client.post(
        "/api/auth/login",
        json={"email": "bob@example.com", "password": "correct-horse"},
    )
    assert bob_login.status_code == 200
    assert bob_login.json()["user"]["email"] == "bob@example.com"


def test_csrf_is_required_for_cookie_authenticated_writes(client):
    assert register(client).status_code == 201

    assert client.get("/api/paper/account").status_code == 200

    blocked_trade = client.post(
        "/api/paper/trade",
        json={"symbol": "AAPL", "side": "buy", "quantity": 1, "price": 100.0},
    )
    assert blocked_trade.status_code == 403
    assert "csrf" in blocked_trade.json()["detail"].lower()

    blocked_settings = client.post(
        "/api/bot/settings", json={"max_session_loss": 1.25}
    )
    assert blocked_settings.status_code == 403

    allowed_trade = client.post(
        "/api/paper/trade",
        json={"symbol": "AAPL", "side": "buy", "quantity": 1, "price": 100.0},
        headers=csrf_headers(client),
    )
    assert allowed_trade.status_code == 200
    assert allowed_trade.json()["cash"] == 9_900.0


def test_bearer_tokens_work_without_csrf_and_are_not_returned_in_json(client):
    assert register(client).status_code == 201
    assert client.post("/api/auth/logout").status_code == 200

    store = get_auth_store()
    user = store.create_user("api@example.com", "correct-horse")
    session = store.create_session(int(user["id"]))
    bearer = {"Authorization": f"Bearer {session.token}"}

    me = client.get("/api/auth/me", headers=bearer)
    assert me.status_code == 200
    assert me.json()["user"]["email"] == "api@example.com"

    trade = client.post(
        "/api/paper/trade",
        json={"symbol": "MSFT", "side": "buy", "quantity": 2, "price": 50.0},
        headers=bearer,
    )
    assert trade.status_code == 200
    assert trade.json()["cash"] == 9_900.0
    assert "token" not in trade.json()

    assert client.get("/api/auth/me", headers={"Authorization": "Bearer not-a-real-token"}).status_code == 401


def test_expired_session_is_rejected(client):
    store = get_auth_store()
    user = store.create_user("expired@example.com", "correct-horse")
    session = store.create_session(int(user["id"]), ttl_seconds=0)
    client.cookies.set(session_cookie_name(), session.token)

    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/paper/account").status_code == 401


def test_private_endpoints_require_authentication(client):
    for path in ("/api/paper/account", "/api/bot/status", "/api/demo/status"):
        assert client.get(path).status_code == 401
    for path in ("/api/paper/trade", "/api/paper/reset", "/api/bot/start", "/api/bot/stop", "/api/demo/start"):
        assert client.post(path, json={}).status_code == 401

    assert client.get("/api/health").status_code == 200
    assert client.get("/api/providers").status_code == 200


def test_passwords_and_tokens_are_never_stored_in_plaintext(client):
    password = "correct-horse-battery"
    assert register(client, "hash@example.com", password).status_code == 201

    raw_session = client.cookies.get(session_cookie_name())
    raw_csrf = client.cookies.get(csrf_cookie_name())
    assert raw_session and raw_csrf

    connection = sqlite3.connect(get_auth_store().db_path)
    try:
        password_hash = connection.execute(
            "SELECT password_hash FROM users WHERE email = ?", ("hash@example.com",)
        ).fetchone()[0]
        token_hash, csrf_hash = connection.execute(
            "SELECT token_hash, csrf_hash FROM sessions"
        ).fetchone()
        all_text = " ".join(
            str(value)
            for row in connection.execute("SELECT * FROM users")
            for value in row
        ) + " " + " ".join(
            str(value)
            for row in connection.execute("SELECT * FROM sessions")
            for value in row
        )
    finally:
        connection.close()

    assert password_hash.startswith("scrypt$")
    assert password not in password_hash
    assert token_hash != raw_session
    assert csrf_hash != raw_csrf
    assert raw_session not in all_text
    assert raw_csrf not in all_text
    assert password not in all_text


def test_production_requires_a_strong_secret_and_secure_cookies(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("AUTH_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="AUTH_SECRET"):
        validate_auth_configuration()
    with pytest.raises(RuntimeError, match="AUTH_SECRET"):
        get_auth_secret()

    monkeypatch.setenv("AUTH_SECRET", "short")
    with pytest.raises(RuntimeError, match="AUTH_SECRET"):
        validate_auth_configuration()

    monkeypatch.setenv("AUTH_SECRET", "A" * 40)
    with pytest.raises(RuntimeError, match="AUTH_SECRET"):
        validate_auth_configuration()

    monkeypatch.setenv("AUTH_SECRET", STRONG_SECRET)
    set_production_configuration(monkeypatch, tmp_path)
    validate_auth_configuration()
    assert get_auth_secret() == STRONG_SECRET.encode()

    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    with pytest.raises(RuntimeError, match="AUTH_COOKIE_SECURE"):
        validate_auth_configuration()

    monkeypatch.delenv("AUTH_COOKIE_SECURE")
    assert session_cookie_secure() is True
    assert session_cookie_samesite() == "lax"

    response = Response()
    set_session_cookies(response, token="token", csrf_token="csrf", max_age=60)
    cookies = response.headers.getlist("set-cookie")
    assert any("Secure" in cookie and "HttpOnly" in cookie for cookie in cookies)
    assert any("Secure" in cookie and "chattrader_csrf=" in cookie and "HttpOnly" not in cookie for cookie in cookies)


def test_samesite_none_requires_secure_cookies(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AUTH_SECRET", STRONG_SECRET)
    monkeypatch.setenv("AUTH_COOKIE_SAMESITE", "none")
    assert session_cookie_secure() is True
    assert session_cookie_samesite() == "none"

    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    assert session_cookie_samesite() == "lax"


def test_production_cors_excludes_local_development_origins(monkeypatch):
    from app.main import configured_cors_origins

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    with pytest.raises(RuntimeError, match="CORS_ORIGINS"):
        configured_cors_origins()

    monkeypatch.setenv("CORS_ORIGINS", "https://app.example.com")
    assert configured_cors_origins() == ["https://app.example.com"]
    assert "*" not in configured_cors_origins()


def test_production_requires_trusted_proxy_and_separate_persistent_paths(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("APP_ENV", "production")
    set_production_configuration(monkeypatch, tmp_path)
    monkeypatch.delenv("TRUSTED_PROXY_IPS")
    with pytest.raises(RuntimeError, match="TRUSTED_PROXY_IPS"):
        validate_auth_configuration()

    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.1")
    monkeypatch.setenv(
        "PAPER_TRADING_DB_PATH",
        str(Path(__file__).resolve().parents[1] / "data" / "paper_trading.sqlite3"),
    )
    with pytest.raises(RuntimeError, match="outside the application checkout"):
        validate_auth_configuration()

    set_production_configuration(monkeypatch, tmp_path)
    validate_auth_configuration()

    monkeypatch.setenv("CORS_ORIGINS", "https://*.example.com")
    with pytest.raises(RuntimeError, match="Invalid CORS origin"):
        validate_auth_configuration()

    monkeypatch.setenv("CORS_ORIGINS", "https://app.example.com")
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "*")
    with pytest.raises(RuntimeError, match="TRUSTED_PROXY_IPS"):
        validate_auth_configuration()

    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.1")
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "sometimes")
    with pytest.raises(RuntimeError, match="AUTH_COOKIE_SECURE"):
        validate_auth_configuration()

    monkeypatch.setenv("AUTH_COOKIE_SECURE", "true")
    monkeypatch.setenv("DEMO_SIMULATION_DB_PATH", str(tmp_path / "legacy-paper.sqlite3"))
    with pytest.raises(RuntimeError, match="must be separate files"):
        validate_auth_configuration()


def test_production_preflight_runs_before_global_database_services(tmp_path):
    backend_dir = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    for name in tuple(env):
        if name.startswith("AUTH_") or name in {
            "APP_ENV",
            "ENVIRONMENT",
            "CORS_ORIGINS",
            "TRUSTED_PROXY_IPS",
        }:
            env.pop(name, None)
    env.update(
        {
            "APP_ENV": "production",
            "AUTH_SECRET": STRONG_SECRET,
            "AUTH_COOKIE_SECURE": "true",
            "CORS_ORIGINS": "https://app.example.com",
            "TRUSTED_PROXY_IPS": "127.0.0.1",
            "USER_DATA_ROOT": str(tmp_path / "users"),
            "PAPER_TRADING_DB_PATH": str(tmp_path / "paper.sqlite3"),
            "DEMO_SIMULATION_DB_PATH": str(tmp_path / "demo.sqlite3"),
        }
    )
    env.pop("AUTH_DB_PATH", None)
    result = subprocess.run(
        [sys.executable, "-c", "import app.main"],
        cwd=backend_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "AUTH_DB_PATH" in result.stderr
    assert not (tmp_path / "paper.sqlite3").exists()
    assert not (tmp_path / "demo.sqlite3").exists()


def test_production_launcher_forces_one_worker_and_trusted_proxy(
    monkeypatch, tmp_path
):
    import run_production

    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    with pytest.raises(RuntimeError, match="APP_ENV=production"):
        run_production.main()

    monkeypatch.setenv("APP_ENV", "production")
    set_production_configuration(monkeypatch, tmp_path)
    monkeypatch.setenv("BACKEND_HOST", "127.0.0.1")
    monkeypatch.setenv("BACKEND_PORT", "8123")
    monkeypatch.delenv("PORT", raising=False)
    captured = {}
    monkeypatch.setattr(
        run_production.uvicorn,
        "run",
        lambda app, **kwargs: captured.update(app=app, **kwargs),
    )

    run_production.main()

    assert captured["app"] == "app.main:app"
    assert captured["workers"] == 1
    assert captured["reload"] is False
    assert captured["proxy_headers"] is True
    assert captured["forwarded_allow_ips"] == "127.0.0.1"
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8123


def test_production_application_starts_with_isolated_configured_databases(tmp_path):
    backend_dir = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    for name in tuple(env):
        if name.startswith("AUTH_") or name in {
            "APP_ENV",
            "ENVIRONMENT",
            "CORS_ORIGINS",
            "TRUSTED_PROXY_IPS",
            "USER_DATA_ROOT",
            "PAPER_TRADING_DB_PATH",
            "DEMO_SIMULATION_DB_PATH",
        }:
            env.pop(name, None)
    paths = {
        "auth": tmp_path / "auth.sqlite3",
        "users": tmp_path / "users",
        "paper": tmp_path / "legacy-paper.sqlite3",
        "demo": tmp_path / "legacy-demo.sqlite3",
    }
    env.update(
        {
            "APP_ENV": "production",
            "AUTH_SECRET": STRONG_SECRET,
            "AUTH_COOKIE_SECURE": "true",
            "CORS_ORIGINS": "https://app.example.com",
            "TRUSTED_PROXY_IPS": "127.0.0.1",
            "AUTH_DB_PATH": str(paths["auth"]),
            "USER_DATA_ROOT": str(paths["users"]),
            "PAPER_TRADING_DB_PATH": str(paths["paper"]),
            "DEMO_SIMULATION_DB_PATH": str(paths["demo"]),
        }
    )
    code = (
        "from fastapi.testclient import TestClient\n"
        "from app.main import app\n"
        "with TestClient(app) as client:\n"
        "    print('health:', client.get('/api/health').status_code)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=backend_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "health: 200" in result.stdout
    for path in (paths["auth"], paths["paper"], paths["demo"]):
        assert path.exists()
        connection = sqlite3.connect(path)
        try:
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            connection.close()
    assert paths["users"].is_dir()


def test_shared_proxy_mode_validation_and_launcher(monkeypatch, tmp_path):
    import run_production

    monkeypatch.setenv("APP_ENV", "production")
    set_production_configuration(monkeypatch, tmp_path)
    monkeypatch.delenv("TRUSTED_PROXY_IPS")
    monkeypatch.setenv("AUTH_SHARED_PROXY_MODE", "true")
    validate_auth_configuration()

    # Combining both modes is rejected so proxy trust cannot be ambiguous.
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.1")
    with pytest.raises(RuntimeError, match="AUTH_SHARED_PROXY_MODE"):
        validate_auth_configuration()

    # Invalid boolean values fail closed.
    monkeypatch.delenv("TRUSTED_PROXY_IPS")
    monkeypatch.setenv("AUTH_SHARED_PROXY_MODE", "maybe")
    with pytest.raises(RuntimeError, match="AUTH_SHARED_PROXY_MODE"):
        validate_auth_configuration()

    monkeypatch.setenv("AUTH_SHARED_PROXY_MODE", "true")
    monkeypatch.setenv("BACKEND_HOST", "0.0.0.0")
    monkeypatch.setenv("PORT", "10000")
    captured = {}
    monkeypatch.setattr(
        run_production.uvicorn,
        "run",
        lambda app, **kwargs: captured.update(app=app, **kwargs),
    )

    run_production.main()

    assert captured["app"] == "app.main:app"
    assert captured["workers"] == 1
    assert captured["reload"] is False
    assert captured["proxy_headers"] is False
    assert "forwarded_allow_ips" not in captured
    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 10000


def test_spoofed_forwarded_headers_do_not_bypass_ip_throttling(client, monkeypatch):
    monkeypatch.setenv("AUTH_MAX_FAILED_ATTEMPTS", "10")
    monkeypatch.setenv("AUTH_IP_MAX_FAILED_ATTEMPTS", "2")
    monkeypatch.setenv("AUTH_LOCKOUT_SECONDS", "60")
    monkeypatch.setenv("AUTH_FAILURE_WINDOW_SECONDS", "300")
    monkeypatch.delenv("AUTH_SHARED_PROXY_MODE", raising=False)

    assert register(client, "alice@example.com", "correct-horse").status_code == 201
    assert register(client, "bob@example.com", "correct-horse").status_code == 201
    assert client.post("/api/auth/logout").status_code == 200

    for idx, spoofed_ip in enumerate(["1.2.3.4", "5.6.7.8"], start=1):
        resp = client.post(
            "/api/auth/login",
            json={"email": f"user{idx}@example.com", "password": "wrong-password"},
            headers={"X-Forwarded-For": spoofed_ip},
        )
        assert resp.status_code == 401

    # Despite a different spoofed X-Forwarded-For, the peer IP is already locked.
    blocked = client.post(
        "/api/auth/login",
        json={"email": "bob@example.com", "password": "correct-horse"},
        headers={"X-Forwarded-For": "9.10.11.12"},
    )
    assert blocked.status_code == 429


def test_shared_proxy_mode_preserves_per_email_limits_without_locking_other_users(
    client, monkeypatch
):
    monkeypatch.setenv("AUTH_SHARED_PROXY_MODE", "true")
    monkeypatch.setenv("AUTH_MAX_FAILED_ATTEMPTS", "2")
    monkeypatch.setenv("AUTH_IP_MAX_FAILED_ATTEMPTS", "2")
    monkeypatch.setenv("AUTH_LOCKOUT_SECONDS", "60")
    monkeypatch.setenv("AUTH_FAILURE_WINDOW_SECONDS", "300")

    assert register(client, "alice@example.com", "correct-horse").status_code == 201
    assert register(client, "bob@example.com", "correct-horse").status_code == 201
    assert client.post("/api/auth/logout").status_code == 200

    # Exceed AUTH_IP_MAX_FAILED_ATTEMPTS across Alice and unknown accounts on the
    # same shared proxy peer IP.
    for target in (
        "alice@example.com",
        "alice@example.com",
        "spray1@example.com",
        "spray2@example.com",
    ):
        assert (
            client.post(
                "/api/auth/login",
                json={"email": target, "password": "wrong-password"},
            ).status_code
            == 401
        )

    # Alice is locked out by per-email throttling.
    alice_locked = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "correct-horse"},
    )
    assert alice_locked.status_code == 429

    # Bob behind the same shared proxy IP can still sign in cleanly.
    bob_login = client.post(
        "/api/auth/login",
        json={"email": "bob@example.com", "password": "correct-horse"},
    )
    assert bob_login.status_code == 200
    assert bob_login.json()["user"]["email"] == "bob@example.com"


def test_independent_client_ip_throttling_when_proxy_identifies_clients(
    client, monkeypatch
):
    from types import SimpleNamespace
    import app.api.auth as auth_api

    monkeypatch.delenv("AUTH_SHARED_PROXY_MODE", raising=False)
    monkeypatch.setenv("AUTH_MAX_FAILED_ATTEMPTS", "10")
    monkeypatch.setenv("AUTH_IP_MAX_FAILED_ATTEMPTS", "2")
    monkeypatch.setenv("AUTH_LOCKOUT_SECONDS", "60")
    monkeypatch.setenv("AUTH_FAILURE_WINDOW_SECONDS", "300")

    assert register(client, "alice@example.com", "correct-horse").status_code == 201
    assert register(client, "bob@example.com", "correct-horse").status_code == 201
    assert client.post("/api/auth/logout").status_code == 200

    # Simulate two distinct client IPs resolved by a verified proxy.
    current_ip = {"value": "198.51.100.10"}
    monkeypatch.setattr(
        auth_api,
        "_client_ip",
        lambda _request: current_ip["value"],
    )

    for _ in range(2):
        assert (
            client.post(
                "/api/auth/login",
                json={"email": "alice@example.com", "password": "wrong-password"},
            ).status_code
            == 401
        )

    assert (
        client.post(
            "/api/auth/login",
            json={"email": "alice@example.com", "password": "correct-horse"},
        ).status_code
        == 429
    )

    # A different client IP is throttled independently and can sign in.
    current_ip["value"] = "203.0.113.20"
    bob_login = client.post(
        "/api/auth/login",
        json={"email": "bob@example.com", "password": "correct-horse"},
    )
    assert bob_login.status_code == 200
    assert bob_login.json()["user"]["email"] == "bob@example.com"
