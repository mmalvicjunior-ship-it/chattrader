"""Two-user isolation tests for paper trading, bot settings, and demo mode.

Every account is created inside a temporary auth database and temporary
USER_DATA_ROOT. The real local paper-trading database is never touched.
"""

from __future__ import annotations

import contextlib
import time

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import app.services.bot_trading as bot_service
from app.auth import csrf_cookie_name, reset_auth_state
from app.data import MarketData, generate_demo_data
from app.main import app
from app.services.user_services import (
    clear_user_services,
    get_user_services,
    shutdown_user_services,
)

pytestmark = pytest.mark.real_auth

STRONG_SECRET = "isolation-test-secret-0123456789abcdef0123456789abcdef"
PASSWORD = "correct-horse-battery"


@pytest.fixture
def two_users(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("USER_DATA_ROOT", str(tmp_path / "users"))
    monkeypatch.setenv("AUTH_SECRET", STRONG_SECRET)
    for name in (
        "APP_ENV",
        "ENVIRONMENT",
        "AUTH_MAX_FAILED_ATTEMPTS",
        "AUTH_LOCKOUT_SECONDS",
        "AUTH_FAILURE_WINDOW_SECONDS",
        "AUTH_COOKIE_SECURE",
        "AUTH_SESSION_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_auth_state()
    clear_user_services()

    with contextlib.ExitStack() as stack:
        alice = stack.enter_context(TestClient(app))
        bob = stack.enter_context(TestClient(app))

        alice_register = alice.post(
            "/api/auth/register",
            json={"email": "alice@example.com", "password": PASSWORD},
        )
        bob_register = bob.post(
            "/api/auth/register",
            json={"email": "bob@example.com", "password": PASSWORD},
        )
        assert alice_register.status_code == 201
        assert bob_register.status_code == 201

        try:
            yield (
                alice,
                bob,
                int(alice_register.json()["user"]["id"]),
                int(bob_register.json()["user"]["id"]),
            )
        finally:
            for client in (alice, bob):
                try:
                    client.post("/api/demo/reset", headers=_csrf(client))
                except Exception:
                    pass

    reset_auth_state()
    clear_user_services()


def _csrf(client: TestClient) -> dict[str, str]:
    token = client.cookies.get(csrf_cookie_name())
    return {"X-CSRF-Token": token} if token else {}


def _buy(client: TestClient, symbol: str, quantity: float, price: float):
    return client.post(
        "/api/paper/trade",
        json={
            "symbol": symbol,
            "side": "buy",
            "quantity": quantity,
            "price": price,
        },
        headers=_csrf(client),
    )


def test_each_user_starts_with_an_independent_ten_thousand_dollar_account(two_users):
    alice, bob, alice_id, bob_id = two_users

    alice_account = alice.get("/api/paper/account").json()
    bob_account = bob.get("/api/paper/account").json()

    assert alice_account["cash"] == 10_000.0
    assert bob_account["cash"] == 10_000.0
    assert alice_account["trades"] == []
    assert bob_account["trades"] == []
    assert alice_id != bob_id

    alice_services = get_user_services(alice_id)
    bob_services = get_user_services(bob_id)
    assert alice_services is not bob_services
    assert alice_services.paper_account.db_path != bob_services.paper_account.db_path
    assert alice_services.paper_account.db_path.exists()
    assert bob_services.paper_account.db_path.exists()
    assert alice_services.demo_simulation.db_path != alice_services.paper_account.db_path


def test_trades_and_positions_never_cross_accounts(two_users):
    alice, bob, _alice_id, _bob_id = two_users

    alice_trade = _buy(alice, "AAPL", 1, 100.0)
    assert alice_trade.status_code == 200
    assert alice_trade.json()["cash"] == 9_900.0
    assert [position["symbol"] for position in alice_trade.json()["positions"]] == ["AAPL"]

    bob_account = bob.get("/api/paper/account").json()
    assert bob_account["cash"] == 10_000.0
    assert bob_account["trades"] == []
    assert bob_account["positions"] == []

    bob_trade = _buy(bob, "MSFT", 2, 50.0)
    assert bob_trade.status_code == 200
    assert bob_trade.json()["cash"] == 9_900.0
    assert [position["symbol"] for position in bob_trade.json()["positions"]] == ["MSFT"]

    alice_account = alice.get("/api/paper/account").json()
    assert alice_account["cash"] == 9_900.0
    assert [position["symbol"] for position in alice_account["positions"]] == ["AAPL"]
    assert [trade["symbol"] for trade in alice_account["trades"]] == ["AAPL"]


def test_reset_only_affects_the_calling_user(two_users):
    alice, bob, _alice_id, _bob_id = two_users

    assert _buy(alice, "AAPL", 1, 100.0).status_code == 200
    assert _buy(bob, "MSFT", 2, 50.0).status_code == 200

    reset = alice.post("/api/paper/reset", headers=_csrf(alice))
    assert reset.status_code == 200
    assert reset.json()["cash"] == 10_000.0
    assert reset.json()["trades"] == []

    bob_account = bob.get("/api/paper/account").json()
    assert bob_account["cash"] == 9_900.0
    assert [position["symbol"] for position in bob_account["positions"]] == ["MSFT"]


def test_bot_settings_are_isolated(two_users):
    alice, bob, _alice_id, _bob_id = two_users

    alice_settings = alice.post(
        "/api/bot/settings",
        json={"max_session_loss": 1.25, "stop_policy": "keep_positions"},
        headers=_csrf(alice),
    )
    assert alice_settings.status_code == 200
    assert alice_settings.json()["settings"]["max_session_loss"] == 1.25
    assert alice_settings.json()["settings"]["stop_policy"] == "keep_positions"

    bob_status = bob.get("/api/bot/status")
    assert bob_status.status_code == 200
    assert bob_status.json()["settings"]["max_session_loss"] == 1.5
    assert bob_status.json()["settings"]["stop_policy"] == "close_positions"

    bob_settings = bob.post(
        "/api/bot/settings",
        json={"max_session_loss": 1.0},
        headers=_csrf(bob),
    )
    assert bob_settings.status_code == 200
    assert bob_settings.json()["settings"]["max_session_loss"] == 1.0

    alice_again = alice.get("/api/bot/status").json()
    assert alice_again["settings"]["max_session_loss"] == 1.25
    assert alice_again["settings"]["stop_policy"] == "keep_positions"


def test_demo_lifecycle_is_isolated(two_users):
    alice, bob, _alice_id, _bob_id = two_users

    started = alice.post("/api/demo/start", headers=_csrf(alice))
    assert started.status_code == 200
    assert started.json()["status"] == "Running"

    bob_status = bob.get("/api/demo/status")
    assert bob_status.status_code == 200
    assert bob_status.json()["status"] == "Stopped"

    reset = alice.post("/api/demo/reset", headers=_csrf(alice))
    assert reset.status_code == 200
    assert reset.json()["status"] == "Stopped"

    assert bob.get("/api/demo/status").json()["status"] == "Stopped"


def test_worker_shutdown_pauses_demo_and_preserves_paper_account(two_users):
    alice, _bob, alice_id, _bob_id = two_users
    services = get_user_services(alice_id)
    assert alice.post("/api/demo/start", headers=_csrf(alice)).status_code == 200
    paper_before = services.paper_account.snapshot()
    demo_before = services.demo_simulation._account.snapshot()

    shutdown_user_services()

    assert services.demo_simulation.status().status == "Paused"
    paper_after = services.paper_account.snapshot()
    demo_after = services.demo_simulation._account.snapshot()
    assert paper_after["cash"] == paper_before["cash"]
    assert paper_after["account_epoch"] == paper_before["account_epoch"]
    assert paper_after["positions"] == paper_before["positions"]
    assert paper_after["trades"] == paper_before["trades"]
    assert demo_after["cash"] == demo_before["cash"]
    assert demo_after["account_epoch"] == demo_before["account_epoch"]
    assert demo_after["positions"] == demo_before["positions"]
    assert demo_after["trades"] == demo_before["trades"]


def test_bot_runs_only_on_owning_users_paper_account(two_users, monkeypatch):
    alice, bob, _alice_id, _bob_id = two_users
    frame = generate_demo_data("AAPL", "1d", "6mo", count=60)
    frame.index = frame.index - pd.Timedelta(days=2)
    close = float(frame["close"].iloc[-1])

    monkeypatch.setattr(
        bot_service,
        "get_ohlcv",
        lambda symbol, interval, range_, *, allow_demo=True, provider="deriv": MarketData(
            frame=frame.copy(deep=True),
            source="live",
            symbol=symbol,
            provider_symbol=symbol,
            provider_status="ok",
            completeness_known=True,
        ),
    )
    monkeypatch.setattr(
        bot_service,
        "build_analysis",
        lambda _frame, _interval: {
            "trend": {"direction": "uptrend"},
            "moving_averages": {
                "SMA short": [{"value": close * 0.98}],
                "SMA long": [{"value": close * 0.96}],
            },
            "rsi": [{"value": 55.0}],
            "macd": {"macd": [{"value": 1.0}], "signal": [{"value": 0.5}], "histogram": [{"value": 0.5}]},
            "volume": {
                "observation": "above_average",
                "relative_volume": 1.4,
                "price_relation": "Price rose with above-average volume.",
            },
            "volatility": {"classification": "moderate"},
            "patterns": {"patterns": [{"name": "Bullish engulfing", "direction": "bullish"}]},
        },
    )
    monkeypatch.setattr(
        bot_service,
        "build_evidence_items",
        lambda _analysis, _interval: [{"category": "bullish"}, {"category": "bullish"}],
    )

    headers = _csrf(alice)
    payload = {"symbol": "AAPL", "interval": "1d", "range": "6mo", "provider": "yahoo-finance"}
    started = alice.post("/api/bot/start", json=payload, headers=headers)
    assert started.status_code == 200
    session_id = started.json()["session"]["id"]

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if (alice.get("/api/bot/status").json().get("session") or {}).get("entries") == 1:
            break
        time.sleep(0.02)
    else:  # pragma: no cover - diagnostic path
        raise AssertionError("Alice's bot did not record its simulated entry")

    # Duplicate START is idempotent; a conflicting START is rejected.
    duplicate = alice.post("/api/bot/start", json=payload, headers=headers)
    assert duplicate.status_code == 200
    assert duplicate.json()["session"]["id"] == session_id
    conflicting = alice.post(
        "/api/bot/start",
        json={"symbol": "MSFT", "interval": "1d", "range": "6mo", "provider": "yahoo-finance"},
        headers=headers,
    )
    assert conflicting.status_code == 409

    # Bob's account, bot state, and trades are completely untouched.
    bob_bot = bob.get("/api/bot/status").json()
    assert bob_bot["status"] == "Stopped"
    assert bob_bot["session"] is None
    assert bob_bot["account"]["trades"] == []
    assert bob.get("/api/paper/account").json()["trades"] == []
    alice_trades = alice.get("/api/paper/account").json()["trades"]
    assert any(trade["symbol"] == "AAPL" and trade["side"] == "buy" for trade in alice_trades)

    stopped = alice.post("/api/bot/stop", headers=headers)
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "Stopped"
    trades_after_stop = alice.get("/api/paper/account").json()["trades"]
    time.sleep(0.25)
    assert alice.get("/api/paper/account").json()["trades"] == trades_after_stop
    assert bob.get("/api/bot/status").json()["status"] == "Stopped"


def test_identity_parameters_and_headers_cannot_select_another_account(two_users):
    alice, bob, _alice_id, bob_id = two_users

    assert _buy(alice, "AAPL", 1, 100.0).status_code == 200

    # There is no account-id parameter in the API. Attempts to inject one are
    # ignored, and the session identity always wins.
    by_query = alice.get(f"/api/paper/account?user_id={bob_id}").json()
    by_header = alice.get(
        "/api/paper/account", headers={"X-User-Id": str(bob_id)}
    ).json()
    bot_by_query = alice.get(f"/api/bot/status?user_id={bob_id}").json()

    assert by_query["cash"] == 9_900.0
    assert by_header["cash"] == 9_900.0
    assert bot_by_query["account"]["cash"] == 9_900.0

    bob_account = bob.get("/api/paper/account").json()
    assert bob_account["cash"] == 10_000.0
    assert bob_account["trades"] == []


def test_another_users_session_token_is_the_only_way_to_see_that_account(two_users):
    alice, bob, _alice_id, _bob_id = two_users

    assert _buy(alice, "AAPL", 1, 100.0).status_code == 200
    bob_cookie = bob.cookies.get("chattrader_session")
    assert bob_cookie

    # A random or malformed token cannot borrow either account.
    forged = TestClient(app)
    forged.cookies.set("chattrader_session", "forged-session-token")
    assert forged.get("/api/paper/account").status_code == 401

    # The real Bob cookie resolves to Bob's untouched account.
    real_bob = TestClient(app)
    real_bob.cookies.set("chattrader_session", bob_cookie)
    assert real_bob.get("/api/paper/account").json()["cash"] == 10_000.0
