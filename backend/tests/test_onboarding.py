"""Connect Your Market Platform onboarding tests (backend).

Covers new-registration defaults, persistence across sign-out/sign-in,
skipping, platform selection, successful and failed verification,
reconnecting, per-user isolation, CSRF/authentication, and the honest
state mapping (connected / not connected / requires configuration /
not supported yet; market data available / unavailable). Provider probes
are monkeypatched fakes: no network, terminal or bridge is contacted, and
every account lives in a temporary auth database. Production/local data
is never touched.
"""

from __future__ import annotations

import contextlib
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.auth import csrf_cookie_name, reset_auth_state
from app.integrations.provider_registry import PROVIDERS
from app.main import app
from app.services.provider_connections import reset_provider_connection_state
from app.services.user_onboarding import reset_user_onboarding_state
from app.services.user_services import clear_user_services

pytestmark = pytest.mark.real_auth

STRONG_SECRET = "onboarding-test-secret-0123456789abcdef"
PASSWORD = "correct-horse-battery"

ONBOARDING_IDS = ["deriv", "kraken", "metatrader-4", "metatrader-5", "yahoo-finance"]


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
        "DATABASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_auth_state()
    reset_provider_connection_state()
    reset_user_onboarding_state()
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

        yield (
            alice,
            bob,
            int(alice_register.json()["user"]["id"]),
            int(bob_register.json()["user"]["id"]),
            tmp_path,
        )

    reset_auth_state()
    reset_provider_connection_state()
    reset_user_onboarding_state()
    clear_user_services()


@pytest.fixture
def fake_providers(monkeypatch):
    """Estado-free fake probes: status_snapshot/test_connection per provider."""
    control = {
        provider_id: {
            "status": "not_tested",
            "detail": f"Fake: {provider_id} has not been verified in this process.",
            "last_success_at": None,
            "last_error": None,
        }
        for provider_id in ONBOARDING_IDS
    }
    # MetaTrader providers report "unavailable" (no terminal/bridge) by default.
    for provider_id in ("metatrader-4", "metatrader-5"):
        control[provider_id].update(
            {
                "status": "unavailable",
                "detail": f"Fake: no local terminal answers for {provider_id}.",
                "last_error": "local terminal unavailable",
            }
        )
    calls: list[str] = []

    def snapshot(provider_id: str) -> dict:
        provider = PROVIDERS[provider_id]
        base = dict(control[provider_id])
        base.update(
            {
                "provider_id": provider_id,
                "provider": provider.descriptor.name,
                "capabilities": dict(provider.descriptor.capabilities),
                "connection_type": provider.descriptor.connection_type,
            }
        )
        return base

    def make_test(provider_id: str):
        def fake_test_connection() -> dict:
            calls.append(provider_id)
            return snapshot(provider_id)

        return fake_test_connection

    for provider_id in ONBOARDING_IDS:
        provider = PROVIDERS[provider_id]
        monkeypatch.setattr(
            provider,
            "status_snapshot",
            lambda pid=provider_id: snapshot(pid),
        )
        monkeypatch.setattr(provider, "test_connection", make_test(provider_id))
    return {"control": control, "calls": calls, "snapshot": snapshot}


def _connected(control: dict, provider_id: str) -> None:
    control[provider_id].update(
        {
            "status": "connected",
            "detail": "Fake: verified with a real read-only request.",
            "last_success_at": "2026-12-12T12:00:00+00:00",
            "last_error": None,
        }
    )


def _csrf(client: TestClient) -> dict[str, str]:
    token = client.cookies.get(csrf_cookie_name())
    return {"X-CSRF-Token": token} if token else {}


def _get(client: TestClient) -> dict:
    response = client.get("/api/onboarding")
    assert response.status_code == 200
    return response.json()


def _platform(payload: dict, provider_id: str) -> dict:
    by_id = {item["provider_id"]: item for item in payload["platforms"]}
    assert provider_id in by_id
    return by_id[provider_id]


def _select(client: TestClient, provider_id: str):
    return client.post(
        "/api/onboarding/select",
        json={"provider_id": provider_id},
        headers=_csrf(client),
    )


def _connect(client: TestClient, provider_id: str):
    return client.post(
        "/api/onboarding/connect",
        json={"provider_id": provider_id},
        headers=_csrf(client),
    )


def _skip(client: TestClient):
    return client.post("/api/onboarding/skip", headers=_csrf(client))


def _disconnect(client: TestClient):
    return client.post("/api/onboarding/disconnect", headers=_csrf(client))


def _sign_out_and_back_in(tmp_path, email: str) -> dict:
    """Fresh client, sign in again — proves the choice survives sign-out."""
    client = TestClient(app)
    login = client.post(
        "/api/auth/login", json={"email": email, "password": PASSWORD}
    )
    assert login.status_code == 200
    return _get(client)


def _db_rows(tmp_path, table: str) -> list[dict]:
    connection = sqlite3.connect(tmp_path / "auth.sqlite3")
    connection.row_factory = sqlite3.Row
    try:
        return [
            dict(row)
            for row in connection.execute(f"SELECT * FROM {table} ORDER BY 1")
        ]
    finally:
        connection.close()


# ──────────────────────────────────────────────
# Authentication / CSRF / new-registration defaults
# ──────────────────────────────────────────────


def test_onboarding_requires_authentication(two_users, fake_providers):
    anon = TestClient(app)
    assert anon.get("/api/onboarding").status_code == 401
    assert (
        anon.post("/api/onboarding/skip").status_code == 401
    )


def test_onboarding_posts_require_csrf(two_users, fake_providers):
    alice, *_ = two_users
    assert alice.post("/api/onboarding/skip").status_code == 403
    assert fake_providers["calls"] == []
    assert _get(alice)["status"] == "pending"


def test_new_registration_starts_pending_with_honest_states(two_users, fake_providers):
    alice, bob, *_ = two_users

    payload = _get(alice)
    assert payload["status"] == "pending"
    assert payload["selected_provider_id"] is None
    assert payload["connected_provider_id"] is None
    assert [item["provider_id"] for item in payload["platforms"]] == ONBOARDING_IDS

    deriv = _platform(payload, "deriv")
    assert deriv["name"].startswith("Deriv")
    assert deriv["onboarding_state"] == "not_connected"
    assert deriv["market_data_state"] == "unavailable"
    assert deriv["provider_status"] == "not_tested"
    assert deriv["account_connection_supported"] is True
    assert deriv["capabilities"]["order_placement"] is False

    kraken = _platform(payload, "kraken")
    assert kraken["onboarding_state"] == "not_connected"
    assert kraken["market_data_state"] == "unavailable"

    for provider_id in ("metatrader-4", "metatrader-5"):
        local = _platform(payload, provider_id)
        # No local terminal/bridge answers, so nothing may claim connected.
        assert local["onboarding_state"] == "requires_configuration"
        assert local["market_data_state"] == "unavailable"

    yahoo = _platform(payload, "yahoo-finance")
    assert yahoo["historical_only"] is True
    assert yahoo["account_connection_supported"] is False
    assert "Historical market data only" in yahoo["detail"]

    # Bob is a different user with his own pending state.
    assert _get(bob)["status"] == "pending"
    assert _get(bob)["connected_provider_id"] is None


# ──────────────────────────────────────────────
# Selection and skipping (persisted across sign-out/sign-in)
# ──────────────────────────────────────────────


def test_platform_selection_persists_across_sign_out(two_users, fake_providers):
    alice, _bob, _alice_id, _bob_id, tmp_path = two_users

    selected = _select(alice, "kraken")
    assert selected.status_code == 200
    body = selected.json()
    assert body["selected_provider_id"] == "kraken"
    assert body["status"] == "pending"  # selection alone never completes
    assert body["connected_provider_id"] is None
    # Selecting must not run any provider probe.
    assert fake_providers["calls"] == []

    again = _sign_out_and_back_in(tmp_path, "alice@example.com")
    assert again["selected_provider_id"] == "kraken"
    assert again["status"] == "pending"


def test_unknown_and_planned_providers_cannot_be_selected(two_users, fake_providers):
    alice, *_ = two_users

    unknown = _select(alice, "not-a-provider")
    assert unknown.status_code == 404
    assert unknown.json()["detail"]["state"] == "unknown_provider"

    for planned in ("oanda", "ctrader", "interactive-brokers", "tradingview"):
        response = _select(alice, planned)
        assert response.status_code == 400
        assert response.json()["detail"]["state"] == "not_supported_yet"

    assert _get(alice)["selected_provider_id"] is None


def test_skip_persists_and_never_downgrades_completion(two_users, fake_providers):
    alice, _bob, _alice_id, _bob_id, tmp_path = two_users

    skipped = _skip(alice)
    assert skipped.status_code == 200
    assert skipped.json()["status"] == "skipped"
    assert skipped.json()["skipped_at"]

    # Skipping again is harmless and keeps the original choice.
    assert _skip(alice).json()["status"] == "skipped"

    again = _sign_out_and_back_in(tmp_path, "alice@example.com")
    assert again["status"] == "skipped"

    # A later successful connection completes onboarding...
    _connected(fake_providers["control"], "deriv")
    assert _connect(alice, "deriv").json()["connected"] is True
    # ...and a subsequent skip must not downgrade a completed setup.
    assert _skip(alice).json()["status"] == "completed"
    assert _get(alice)["skipped_at"] is None


# ──────────────────────────────────────────────
# Successful connection / failed connection / reconnecting
# ──────────────────────────────────────────────


def test_successful_connection_completes_and_persists(two_users, fake_providers):
    alice, bob, alice_id, _bob_id, tmp_path = two_users
    _connected(fake_providers["control"], "deriv")

    response = _connect(alice, "deriv")
    assert response.status_code == 200
    body = response.json()
    assert body["connected"] is True
    assert "Deriv" in body["detail"]

    platform = body["platform"]
    assert platform["onboarding_state"] == "connected"
    assert platform["market_data_state"] == "available"
    assert platform["provider_status"] == "connected"
    assert platform["capabilities"]["historical_candles"] is True
    assert platform["capabilities"]["live_ticks"] is True
    assert platform["capabilities"]["order_placement"] is False

    onboarding = body["onboarding"]
    assert onboarding["status"] == "completed"
    assert onboarding["selected_provider_id"] == "deriv"
    assert onboarding["connected_provider_id"] == "deriv"
    assert onboarding["connected_at"]

    # The verified probe really ran exactly once against the fake.
    assert fake_providers["calls"] == ["deriv"]

    # Persisted for Alice only, and kept across a fresh sign-in.
    assert _get(bob)["connected_provider_id"] is None
    assert _platform(_get(bob), "deriv")["onboarding_state"] == "not_connected"
    again = _sign_out_and_back_in(tmp_path, "alice@example.com")
    assert again["status"] == "completed"
    assert again["connected_provider_id"] == "deriv"
    assert _platform(again, "deriv")["onboarding_state"] == "connected"

    rows = _db_rows(tmp_path, "user_onboarding")
    alice_rows = [row for row in rows if row["user_id"] == alice_id]
    assert len(alice_rows) == 1
    assert alice_rows[0]["status"] == "completed"
    assert alice_rows[0]["connected_provider_id"] == "deriv"


def test_failed_connection_keeps_selection_without_claiming_connected(
    two_users, fake_providers
):
    alice, *_ = two_users
    # Deriv probe still reports not_tested: no real request has succeeded.
    response = _connect(alice, "deriv")
    assert response.status_code == 200
    body = response.json()
    assert body["connected"] is False
    assert "not connected yet" in body["detail"]

    platform = body["platform"]
    assert platform["onboarding_state"] == "not_connected"
    assert platform["market_data_state"] == "unavailable"

    onboarding = body["onboarding"]
    assert onboarding["status"] == "pending"
    assert onboarding["selected_provider_id"] == "deriv"  # choice preserved
    assert onboarding["connected_provider_id"] is None
    assert fake_providers["calls"] == ["deriv"]


def test_failed_metatrader_attempt_requires_configuration(two_users, fake_providers):
    alice, *_ = two_users

    for provider_id in ("metatrader-4", "metatrader-5"):
        body = _connect(alice, provider_id).json()
        assert body["connected"] is False
        assert body["platform"]["onboarding_state"] == "requires_configuration"
        assert body["platform"]["market_data_state"] == "unavailable"
    assert _get(alice)["connected_provider_id"] is None


def test_failed_reverification_keeps_prior_completed_connection(two_users, fake_providers):
    alice, *_ = two_users
    _connected(fake_providers["control"], "deriv")
    assert _connect(alice, "deriv").json()["connected"] is True

    # Re-verifying a different platform fails (no local MT5 terminal), but
    # the earlier verified Deriv connection and completion stay intact, and
    # the failure detail says so instead of implying setup was lost.
    body = _connect(alice, "metatrader-5").json()
    assert body["connected"] is False
    assert body["platform"]["onboarding_state"] == "requires_configuration"
    assert "still active" in body["detail"]
    assert "setup remains complete" in body["detail"]
    assert body["onboarding"]["status"] == "completed"
    assert body["onboarding"]["connected_provider_id"] == "deriv"
    assert body["onboarding"]["selected_provider_id"] == "metatrader-5"
    assert _platform(body["onboarding"], "deriv")["onboarding_state"] == "connected"
    assert _get(alice)["status"] == "completed"
    assert _get(alice)["connected_provider_id"] == "deriv"


def test_reconnecting_after_failure_succeeds(two_users, fake_providers):
    alice, *_ = two_users

    first = _connect(alice, "kraken").json()
    assert first["connected"] is False
    assert _get(alice)["status"] == "pending"

    _connected(fake_providers["control"], "kraken")
    second = _connect(alice, "kraken").json()
    assert second["connected"] is True
    assert second["onboarding"]["status"] == "completed"
    assert second["onboarding"]["connected_provider_id"] == "kraken"
    assert fake_providers["calls"] == ["kraken", "kraken"]

    # Re-verifying an already-connected platform also succeeds and refreshes.
    third = _connect(alice, "kraken").json()
    assert third["connected"] is True
    assert third["platform"]["onboarding_state"] == "connected"
    assert third["onboarding"]["connected_at"] >= second["onboarding"]["connected_at"]


def test_probe_exception_is_reported_as_not_connected(two_users, fake_providers, monkeypatch):
    alice, *_ = two_users

    def exploding_test_connection():
        raise RuntimeError("fake transport exploded with secret-token-shape")

    monkeypatch.setattr(PROVIDERS["deriv"], "test_connection", exploding_test_connection)
    body = _connect(alice, "deriv").json()
    assert body["connected"] is False
    assert body["onboarding"]["status"] == "pending"
    assert body["onboarding"]["connected_provider_id"] is None
    # The raised message is surfaced only as a safe failure detail; no
    # onboarding completion is ever recorded from an exception.
    assert "not connected yet" in body["detail"]


def test_yahoo_connects_as_historical_only(two_users, fake_providers):
    alice, *_ = two_users
    _connected(fake_providers["control"], "yahoo-finance")

    body = _connect(alice, "yahoo-finance").json()
    assert body["connected"] is True
    assert "historical data only" in body["detail"].lower()
    platform = body["platform"]
    assert platform["historical_only"] is True
    assert platform["account_connection_supported"] is False
    assert platform["capabilities"]["historical_candles"] is True
    assert platform["capabilities"]["live_ticks"] is False
    assert platform["capabilities"]["account_info"] is False
    assert platform["capabilities"]["order_placement"] is False


def test_metatrader5_verified_terminal_connects_market_data(two_users, fake_providers):
    alice, *_ = two_users
    _connected(fake_providers["control"], "metatrader-5")

    body = _connect(alice, "metatrader-5").json()
    assert body["connected"] is True
    assert body["platform"]["onboarding_state"] == "connected"
    assert body["platform"]["market_data_state"] == "available"
    # Account recognition is a separate Connections-page flow; onboarding
    # never claims it from a market-data probe.
    assert "no MT5 password is ever requested" in body["platform"]["detail"]


def test_connect_rejects_unknown_and_planned_providers(two_users, fake_providers):
    alice, *_ = two_users

    unknown = _connect(alice, "not-a-provider")
    assert unknown.status_code == 404
    assert unknown.json()["detail"]["state"] == "unknown_provider"

    planned = _connect(alice, "oanda")
    assert planned.status_code == 400
    assert planned.json()["detail"]["state"] == "not_supported_yet"

    assert fake_providers["calls"] == []
    assert _get(alice)["connected_provider_id"] is None


def test_disconnect_clears_completion_preserves_selection(two_users, fake_providers):
    alice, bob, _alice_id, _bob_id, tmp_path = two_users
    _connected(fake_providers["control"], "deriv")
    assert _connect(alice, "deriv").json()["connected"] is True
    assert _get(alice)["status"] == "completed"

    disconnected = _disconnect(alice)
    assert disconnected.status_code == 200
    body = disconnected.json()
    assert body["status"] == "pending"
    assert body["connected_provider_id"] is None
    assert body["connected_at"] is None
    # The choice itself is preserved so reconnecting needs no re-selection.
    assert body["selected_provider_id"] == "deriv"
    assert _platform(body, "deriv")["onboarding_state"] == "not_connected"

    # Disconnect persists across sign-out/sign-in and is per-user: Bob's
    # completed Kraken setup is unaffected by Alice's disconnect.
    _connected(fake_providers["control"], "kraken")
    assert _connect(bob, "kraken").json()["connected"] is True
    again = _sign_out_and_back_in(tmp_path, "alice@example.com")
    assert again["status"] == "pending"
    assert again["connected_provider_id"] is None
    assert again["selected_provider_id"] == "deriv"
    assert _get(bob)["status"] == "completed"
    assert _get(bob)["connected_provider_id"] == "kraken"

    # Disconnecting again is a harmless no-op, and the preserved selection
    # can reconnect straight away.
    assert _disconnect(alice).json()["status"] == "pending"
    reconnected = _connect(alice, "deriv").json()
    assert reconnected["connected"] is True
    assert reconnected["onboarding"]["status"] == "completed"


def test_disconnect_requires_authentication_and_csrf(two_users, fake_providers):
    alice, *_ = two_users
    anon = TestClient(app)
    assert anon.post("/api/onboarding/disconnect").status_code == 401
    assert alice.post("/api/onboarding/disconnect").status_code == 403
    assert _get(alice)["status"] == "pending"


def test_existing_users_and_connections_are_preserved(two_users, fake_providers):
    alice, _bob, alice_id, bob_id, tmp_path = two_users

    # The additive onboarding table must not disturb the existing auth users.
    _select(alice, "deriv")
    _skip(alice)
    users = _db_rows(tmp_path, "users")
    assert {row["id"] for row in users} == {alice_id, bob_id}
    rows = _db_rows(tmp_path, "user_onboarding")
    assert [row["user_id"] for row in rows] == [alice_id]
