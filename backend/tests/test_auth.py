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
from datetime import datetime, timedelta, timezone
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
    resolve_render_client_ip,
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
        "VERCEL",
        "VERCEL_ENV",
        "DATABASE_URL",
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
        "VERCEL",
        "VERCEL_ENV",
        "DATABASE_URL",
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
    assert body["csrf_token"] == client.cookies.get(csrf_cookie_name())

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
    assert me.json()["csrf_token"] == client.cookies.get(csrf_cookie_name())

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
    assert login.json()["csrf_token"] == client.cookies.get(csrf_cookie_name())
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
    assert me.json()["csrf_token"] == ""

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


def test_auth_responses_are_not_cacheable_and_cookies_carry_expires(client):
    # Regression: authenticated responses must never be stored by a shared
    # cache (a cached 401 or another user's payload would look exactly like
    # a session expiring at random), and the cookies must carry both
    # Max-Age and a matching Expires for clients that honour only one.
    response = register(client, "cache@example.com", "correct-horse")
    assert response.status_code == 201
    assert response.headers.get("cache-control") == "private, no-store"

    set_cookies = response.headers.get_list("set-cookie")
    session_cookie = next(c for c in set_cookies if c.startswith(f"{session_cookie_name()}="))
    csrf_cookie = next(c for c in set_cookies if c.startswith(f"{csrf_cookie_name()}="))
    for cookie in (session_cookie, csrf_cookie):
        assert "Max-Age=2592000" in cookie
        assert "expires=" in cookie.lower()

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.headers.get("cache-control") == "private, no-store"

    # A rejected session cookie is actively cleared on the 401 response so
    # the browser stops resending a dead cookie on every request.
    client.cookies.set(session_cookie_name(), "forged-token")
    rejected = client.get("/api/auth/me")
    assert rejected.status_code == 401
    assert rejected.headers.get("cache-control") == "private, no-store"
    clearing = [
        cookie
        for cookie in rejected.headers.get_list("set-cookie")
        if cookie.startswith(f"{session_cookie_name()}=")
    ]
    assert clearing and "Max-Age=0" in clearing[0]


def test_session_renews_after_half_its_lifetime(client):
    # Sliding renewal: once less than half of the original lifetime remains,
    # the next authenticated use extends the server-side expiry by the full
    # original lifetime. Idle sessions still expire absolutely.
    store = get_auth_store()
    user = store.create_user("renew@example.com", "correct-horse")
    session = store.create_session(int(user["id"]), ttl_seconds=120)

    now = datetime.now(timezone.utc)
    connection = sqlite3.connect(store.db_path)
    try:
        connection.execute(
            "UPDATE sessions SET created_at = ?, expires_at = ?",
            (
                (now - timedelta(seconds=90)).isoformat(),
                (now + timedelta(seconds=30)).isoformat(),
            ),
        )
        connection.commit()
    finally:
        connection.close()

    renewed = store.get_session(session.token)
    assert renewed is not None
    assert renewed["renewed"] is True
    assert renewed["max_age"] == 120
    new_expiry = datetime.fromisoformat(str(renewed["expires_at"]))
    assert new_expiry > now + timedelta(seconds=100)

    # The extension happens once; the refreshed session is not renewed again.
    again = store.get_session(session.token)
    assert again is not None
    assert again["renewed"] is False


def test_renewed_session_reissues_browser_cookies(client):
    assert register(client, "renew-cookie@example.com", "correct-horse").status_code == 201

    store = get_auth_store()
    now = datetime.now(timezone.utc)
    connection = sqlite3.connect(store.db_path)
    try:
        connection.execute(
            "UPDATE sessions SET created_at = ?, expires_at = ?",
            (
                (now - timedelta(days=29)).isoformat(),
                (now + timedelta(days=1)).isoformat(),
            ),
        )
        connection.commit()
    finally:
        connection.close()

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    session_cookies = [
        cookie
        for cookie in me.headers.get_list("set-cookie")
        if cookie.startswith(f"{session_cookie_name()}=")
    ]
    assert session_cookies, "renewal must re-issue the session cookie"
    assert "Max-Age=2592000" in session_cookies[0]
    assert "expires=" in session_cookies[0].lower()


def test_vercel_deployment_requires_shared_database(monkeypatch):
    # Serverless instances do not share a local SQLite file: without a
    # shared DATABASE_URL a session created after registration vanishes on
    # the next instance. The configuration must fail fast instead.
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        validate_auth_configuration()

    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://user:password@db.example.com:5432/app?sslmode=require",
    )
    validate_auth_configuration()


def test_private_endpoints_require_authentication(client):
    for path in ("/api/paper/account", "/api/bot/status", "/api/demo/status"):
        assert client.get(path).status_code == 401
    for path in ("/api/paper/trade", "/api/paper/reset", "/api/bot/start", "/api/bot/pause", "/api/bot/resume", "/api/bot/stop", "/api/demo/start"):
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


# ---------------------------------------------------------------------------
# Render proxy mode: no fixed proxy IPs exist on Render, so the application
# (not Uvicorn) resolves the ingress-appended rightmost X-Forwarded-For entry
# and cross-checks the single-value edge headers.
# ---------------------------------------------------------------------------
def test_render_client_ip_resolution_unit():
    peer = "10.0.0.9"
    assert resolve_render_client_ip(peer, ["203.0.113.7"]) == "203.0.113.7"
    # Caller-supplied left entries are ignored; the rightmost entry is the
    # address Render appended for the client connecting to it.
    assert (
        resolve_render_client_ip(peer, ["1.2.3.4, 5.6.7.8, 198.51.100.10"])
        == "198.51.100.10"
    )
    # Edge single-value headers that agree are accepted.
    assert (
        resolve_render_client_ip(
            peer,
            ["1.2.3.4, 198.51.100.10"],
            ["198.51.100.10"],
            ["198.51.100.10"],
        )
        == "198.51.100.10"
    )
    # Any disagreement is ambiguous and falls back to the shared peer bucket.
    assert resolve_render_client_ip(peer, ["198.51.100.10"], ["9.9.9.9"]) == peer
    assert resolve_render_client_ip(peer, ["198.51.100.10"], None, ["9.9.9.9"]) == peer
    assert resolve_render_client_ip(peer, ["198.51.100.10"], ["junk"]) == peer
    # Missing or duplicate header lines are ambiguous.
    assert resolve_render_client_ip(peer, []) == peer
    assert resolve_render_client_ip(peer, None) == peer
    assert resolve_render_client_ip(peer, ["203.0.113.7", "198.51.100.10"]) == peer
    assert (
        resolve_render_client_ip(peer, ["198.51.100.10"], ["198.51.100.10", "198.51.100.10"])
        == peer
    )
    # Malformed entries anywhere in the chain reject the whole header.
    for bad in (
        "not-an-ip",
        "203.0.113.7:8443",
        "[2001:db8::1]",
        "2001:db8::1%25eth0",
        "203.0.113.7,,198.51.100.10",
        "999.1.1.1",
        "203.0.113.7, bogus-entry",
    ):
        assert resolve_render_client_ip(peer, [bad]) == peer, bad
    # Over-long chains are ambiguous.
    overlong = ", ".join(["198.51.100.10"] * 17)
    assert resolve_render_client_ip(peer, [overlong]) == peer
    # IPv6 literals and IPv4-mapped equivalence.
    assert resolve_render_client_ip(peer, ["2001:db8::99"]) == "2001:db8::99"
    assert (
        resolve_render_client_ip(peer, ["::ffff:198.51.100.10"], ["198.51.100.10"])
        == "198.51.100.10"
    )
    # No usable peer either.
    assert resolve_render_client_ip(None, ["junk"]) == "unknown"


def test_client_ip_ignores_forwarding_headers_outside_render_mode(monkeypatch):
    from types import SimpleNamespace

    import app.api.auth as auth_api

    request = SimpleNamespace(
        client=SimpleNamespace(host="192.0.2.5"),
        headers={"x-forwarded-for": "203.0.113.7"},
        scope={},
    )
    monkeypatch.delenv("AUTH_RENDER_PROXY_MODE", raising=False)
    monkeypatch.delenv("AUTH_SHARED_PROXY_MODE", raising=False)
    # Direct/untrusted mode: forwarding headers never select the client IP.
    assert auth_api._client_ip(request) == "192.0.2.5"

    monkeypatch.setenv("AUTH_RENDER_PROXY_MODE", "true")
    assert auth_api._client_ip(request) == "203.0.113.7"


def test_render_mode_rightmost_ip_throttles_despite_spoofed_left_entries(
    client, monkeypatch
):
    monkeypatch.setenv("AUTH_RENDER_PROXY_MODE", "true")
    monkeypatch.delenv("AUTH_SHARED_PROXY_MODE", raising=False)
    monkeypatch.setenv("AUTH_MAX_FAILED_ATTEMPTS", "10")
    monkeypatch.setenv("AUTH_IP_MAX_FAILED_ATTEMPTS", "2")
    monkeypatch.setenv("AUTH_LOCKOUT_SECONDS", "60")
    monkeypatch.setenv("AUTH_FAILURE_WINDOW_SECONDS", "300")

    assert register(client, "alice@example.com", "correct-horse").status_code == 201
    assert register(client, "bob@example.com", "correct-horse").status_code == 201
    assert client.post("/api/auth/logout").status_code == 200

    # Vary the caller-controlled left entries; Render appends the same real
    # rightmost address, so both failures land in one IP bucket.
    for spoofed_left in ("1.2.3.4", "9.9.9.9"):
        resp = client.post(
            "/api/auth/login",
            json={"email": "alice@example.com", "password": "wrong-password"},
            headers={
                "X-Forwarded-For": f"{spoofed_left}, 198.51.100.10",
                "CF-Connecting-IP": "198.51.100.10",
            },
        )
        assert resp.status_code == 401

    blocked = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "correct-horse"},
        headers={
            "X-Forwarded-For": "5.5.5.5, 198.51.100.10",
            "CF-Connecting-IP": "198.51.100.10",
        },
    )
    assert blocked.status_code == 429

    # A different ingress-observed client is throttled independently.
    bob_login = client.post(
        "/api/auth/login",
        json={"email": "bob@example.com", "password": "correct-horse"},
        headers={
            "X-Forwarded-For": "203.0.113.20",
            "CF-Connecting-IP": "203.0.113.20",
        },
    )
    assert bob_login.status_code == 200
    assert bob_login.json()["user"]["email"] == "bob@example.com"


def test_render_mode_malformed_and_missing_headers_share_peer_bucket(
    client, monkeypatch
):
    monkeypatch.setenv("AUTH_RENDER_PROXY_MODE", "true")
    monkeypatch.delenv("AUTH_SHARED_PROXY_MODE", raising=False)
    monkeypatch.setenv("AUTH_MAX_FAILED_ATTEMPTS", "10")
    monkeypatch.setenv("AUTH_IP_MAX_FAILED_ATTEMPTS", "2")
    monkeypatch.setenv("AUTH_LOCKOUT_SECONDS", "60")
    monkeypatch.setenv("AUTH_FAILURE_WINDOW_SECONDS", "300")

    assert register(client, "alice@example.com", "correct-horse").status_code == 201
    assert client.post("/api/auth/logout").status_code == 200

    malformed = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "wrong-password"},
        headers={"X-Forwarded-For": "not-an-ip"},
    )
    assert malformed.status_code == 401

    missing = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "wrong-password"},
    )
    assert missing.status_code == 401

    # Both failures fell back to the shared peer bucket; rotating malformed
    # header values cannot mint a fresh identity to escape the lockout.
    blocked = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "correct-horse"},
        headers={"X-Forwarded-For": "999.999.1.1"},
    )
    assert blocked.status_code == 429


def test_render_proxy_mode_validation_and_launcher(monkeypatch, tmp_path):
    import run_production

    monkeypatch.setenv("APP_ENV", "production")
    set_production_configuration(monkeypatch, tmp_path)
    monkeypatch.delenv("AUTH_RENDER_PROXY_MODE", raising=False)
    monkeypatch.delenv("AUTH_SHARED_PROXY_MODE", raising=False)

    # On Render (RENDER=true) with no proxy mode configured, startup fails
    # closed but now names the supported Render mode instead of demanding a
    # proxy IP list that does not exist.
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.delenv("TRUSTED_PROXY_IPS")
    with pytest.raises(RuntimeError, match="AUTH_RENDER_PROXY_MODE=true"):
        validate_auth_configuration()

    # Explicit Render mode needs no invented proxy IPs and validates cleanly.
    monkeypatch.setenv("AUTH_RENDER_PROXY_MODE", "true")
    validate_auth_configuration()

    # Combining proxy modes is ambiguous and rejected.
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.1")
    with pytest.raises(RuntimeError, match="AUTH_RENDER_PROXY_MODE"):
        validate_auth_configuration()

    monkeypatch.delenv("TRUSTED_PROXY_IPS")
    monkeypatch.setenv("AUTH_SHARED_PROXY_MODE", "true")
    with pytest.raises(RuntimeError, match="AUTH_RENDER_PROXY_MODE"):
        validate_auth_configuration()

    # Invalid boolean values fail closed.
    monkeypatch.delenv("AUTH_SHARED_PROXY_MODE")
    monkeypatch.setenv("AUTH_RENDER_PROXY_MODE", "maybe")
    with pytest.raises(RuntimeError, match="AUTH_RENDER_PROXY_MODE"):
        validate_auth_configuration()

    # The launcher keeps Uvicorn proxy trust OFF in Render mode (the app
    # resolves the client IP itself) and passes no forwarded allowlist.
    monkeypatch.setenv("AUTH_RENDER_PROXY_MODE", "true")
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


# ---------------------------------------------------------------------------
# Temporary staging-only client-IP audit: gated strictly by
# STAGING_CLIENT_IP_AUDIT=1 plus a staging secret; login path only; logs
# booleans/counts/enums and truncated HMACs, never raw addresses or secrets.
# ---------------------------------------------------------------------------
_AUDIT_SECRET = "staging-audit-secret-0123456789abcdef"
_AUDIT_LOGGER = "chattrader.staging_client_ip_audit"


def _audit_records(caplog):
    import json

    records = []
    for record in caplog.records:
        if record.name != _AUDIT_LOGGER:
            continue
        message = record.getMessage()
        assert message.startswith("staging_client_ip_audit ")
        records.append(json.loads(message.split(" ", 1)[1]))
    return records


def _enable_audit(monkeypatch):
    monkeypatch.setenv("AUTH_RENDER_PROXY_MODE", "true")
    monkeypatch.delenv("AUTH_SHARED_PROXY_MODE", raising=False)
    monkeypatch.setenv("STAGING_CLIENT_IP_AUDIT", "1")
    monkeypatch.setenv("STAGING_CLIENT_IP_AUDIT_SECRET", _AUDIT_SECRET)


def test_render_resolver_rejects_blank_plus_real_duplicate_xff_lines():
    from app.services.auth_storage import diagnose_render_client_ip

    peer = "10.0.0.9"
    for values in (
        ["", "203.0.113.7"],
        ["203.0.113.7", ""],
        ["", ""],
    ):
        assert resolve_render_client_ip(peer, values) == peer
        assert (
            diagnose_render_client_ip(values)["fallback_reason"] == "duplicate_xff"
        )
    # A single blank line is empty, not a usable identity.
    assert resolve_render_client_ip(peer, [""]) == peer
    assert diagnose_render_client_ip([""])["fallback_reason"] == "empty_entry"
    # Blank-plus-real duplicates are also rejected for edge headers.
    assert (
        resolve_render_client_ip(peer, ["198.51.100.10"], ["", "198.51.100.10"])
        == peer
    )
    assert (
        diagnose_render_client_ip(["198.51.100.10"], ["", "198.51.100.10"])[
            "fallback_reason"
        ]
        == "cf_duplicate"
    )


def test_staging_audit_inactive_unless_strictly_enabled(client, monkeypatch, caplog):
    import logging

    monkeypatch.setenv("AUTH_RENDER_PROXY_MODE", "true")
    monkeypatch.delenv("AUTH_SHARED_PROXY_MODE", raising=False)
    monkeypatch.setenv("STAGING_CLIENT_IP_AUDIT_SECRET", _AUDIT_SECRET)
    assert register(client, "alice@example.com", "correct-horse").status_code == 201
    assert client.post("/api/auth/logout").status_code == 200

    # Unset, "0", "false", and even "true" are inactive: only literal "1"
    # enables the audit, and RENDER=true alone never activates it.
    for value in (None, "0", "false", "true"):
        if value is None:
            monkeypatch.delenv("STAGING_CLIENT_IP_AUDIT", raising=False)
        else:
            monkeypatch.setenv("STAGING_CLIENT_IP_AUDIT", value)
        monkeypatch.setenv("RENDER", "true")
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=_AUDIT_LOGGER):
            resp = client.post(
                "/api/auth/login",
                json={"email": "alice@example.com", "password": "wrong-password"},
                headers={"X-Forwarded-For": "198.51.100.10"},
            )
        assert resp.status_code == 401
        assert _audit_records(caplog) == []

    # Enabled flag without a usable staging secret also emits nothing.
    monkeypatch.setenv("STAGING_CLIENT_IP_AUDIT", "1")
    monkeypatch.setenv("STAGING_CLIENT_IP_AUDIT_SECRET", "short")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=_AUDIT_LOGGER):
        resp = client.post(
            "/api/auth/login",
            json={"email": "alice@example.com", "password": "wrong-password"},
            headers={"X-Forwarded-For": "198.51.100.10"},
        )
    assert resp.status_code == 401
    assert _audit_records(caplog) == []


def test_staging_audit_logs_only_hashed_diagnostics_on_login(
    client, monkeypatch, caplog
):
    import logging

    _enable_audit(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=_AUDIT_LOGGER):
        # Registration is not the login path and must not emit audit records.
        assert register(client, "alice@example.com", "correct-horse").status_code == 201
        assert _audit_records(caplog) == []
        assert client.post("/api/auth/logout").status_code == 200

        resp = client.post(
            "/api/auth/login",
            json={"email": "alice@example.com", "password": "wrong-password"},
            headers={
                "X-Forwarded-For": "1.2.3.4, 198.51.100.10",
                "CF-Connecting-IP": "198.51.100.10",
            },
        )
    assert resp.status_code == 401

    records = _audit_records(caplog)
    assert len(records) == 1
    fields = records[0]
    assert fields["xff_present"] is True
    assert fields["xff_entries"] == 2
    assert fields["cf_present"] is True
    assert fields["true_present"] is False
    assert fields["rightmost_eq_cf"] is True
    assert fields["second_rightmost_eq_cf"] is False
    assert fields["resolved_source"] == "rightmost"
    assert fields["fallback_reason"] == "none"
    # Cross-request comparison uses truncated HMACs only.
    assert fields["hash_rightmost"] == fields["hash_cf"]
    assert fields["hash_rightmost"] != fields["hash_peer"]
    for key in ("hash_rightmost", "hash_cf", "hash_peer"):
        assert len(fields[key]) == 12
        assert all(c in "0123456789abcdef" for c in fields[key])
    # Privacy: no raw addresses, secret, or credentials anywhere in the logs.
    captured = caplog.text
    assert "198.51.100.10" not in captured
    assert "1.2.3.4" not in captured
    assert _AUDIT_SECRET not in captured
    assert "correct-horse" not in captured
    assert "wrong-password" not in captured


def test_staging_audit_reports_fallback_reasons_without_raw_values(
    client, monkeypatch, caplog
):
    import logging

    _enable_audit(monkeypatch)
    assert register(client, "alice@example.com", "correct-horse").status_code == 201
    assert client.post("/api/auth/logout").status_code == 200

    with caplog.at_level(logging.WARNING, logger=_AUDIT_LOGGER):
        malformed = client.post(
            "/api/auth/login",
            json={"email": "alice@example.com", "password": "wrong-password"},
            headers={
                "X-Forwarded-For": "bogus-entry, 198.51.100.10",
                "CF-Connecting-IP": "198.51.100.10",
            },
        )
        mismatch = client.post(
            "/api/auth/login",
            json={"email": "alice@example.com", "password": "wrong-password"},
            headers={
                "X-Forwarded-For": "198.51.100.10",
                "CF-Connecting-IP": "203.0.113.99",
            },
        )
    assert malformed.status_code == 401
    assert mismatch.status_code == 401

    records = _audit_records(caplog)
    assert [r["fallback_reason"] for r in records] == [
        "malformed_xff",
        "cf_mismatch",
    ]
    assert [r["resolved_source"] for r in records] == ["peer", "peer"]
    assert records[0]["rightmost_eq_cf"] is True
    assert records[1]["rightmost_eq_cf"] is False
    captured = caplog.text
    assert "bogus-entry" not in captured
    assert "198.51.100.10" not in captured
    assert "203.0.113.99" not in captured
    assert _AUDIT_SECRET not in captured
