"""Existing-account connection tests (backend).

Covers per-user isolation, connect/disconnect/reconnect/switch, CSRF and
authentication, unsupported providers, and the genuine MT5/Deriv/Kraken
verification helpers with fake transports. No real provider is contacted and
no secret is ever expected in a response or in the stored rows. Every account
lives in a temporary auth database; production/local data is never touched.
"""

from __future__ import annotations

import base64
import contextlib
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.auth import csrf_cookie_name, reset_auth_state
from app.data import deriv_client, kraken_client, mt5_client
from app.data.deriv_client import DerivError
from app.data.kraken_client import KrakenError
from app.main import app
from app.services.provider_connections import reset_provider_connection_state
from app.services.user_services import clear_user_services

pytestmark = pytest.mark.real_auth

STRONG_SECRET = "account-connections-test-secret-0123456789abcdef"
PASSWORD = "correct-horse-battery"

ALICE_TOKEN_1 = "alice-deriv-demo-token-1111"
ALICE_TOKEN_2 = "alice-deriv-demo-token-2222"
ALICE_DEMO_TOKEN = "alice-deriv-demo-token-3333"
ALICE_REAL_TOKEN = "alice-deriv-real-token-4444"
ALICE_KRAKEN_KEY = "alice-kraken-key-1111"
ALICE_KRAKEN_SECRET = base64.b64encode(b"alice-kraken-secret").decode("ascii")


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
                tmp_path,
            )
        finally:
            pass

    reset_auth_state()
    reset_provider_connection_state()
    clear_user_services()


@pytest.fixture
def fake_providers(monkeypatch):
    """Controllable fake provider transports (no network, no terminal)."""
    control = {
        "deriv_calls": [],
        "kraken_calls": [],
        "mt5_snapshot": {
            "state": "package_missing",
            "detail": "Fake: package missing.",
            "account": None,
        },
    }

    deriv_accounts = {
        ALICE_TOKEN_1: [
            {
                "account_id": "VRTC11112222",
                "account_type": "demo",
                "status": "active",
                "currency": "USD",
                "group": "Deriv (BVI) Ltd",
                "balance": 10000,
            }
        ],
        ALICE_TOKEN_2: [
            {
                "account_id": "VRTC33334444",
                "account_type": "demo",
                "status": "active",
                "currency": "EUR",
                "group": "Deriv EU",
                "balance": 5000,
            }
        ],
        ALICE_DEMO_TOKEN: [
            {
                "account_id": "VRTC55556666",
                "account_type": "demo",
                "status": "active",
                "currency": "USD",
                "group": "Deriv (BVI) Ltd",
                "balance": 1000,
            },
            {
                "account_id": "CR99990000",
                "account_type": "real",
                "status": "active",
                "currency": "USD",
                "group": "Deriv (BVI) Ltd",
                "balance": 424242,
            },
        ],
        ALICE_REAL_TOKEN: [
            {
                "account_id": "CR88887777",
                "account_type": "real",
                "status": "active",
                "currency": "USD",
                "group": "Deriv (BVI) Ltd",
                "balance": 424242,
            }
        ],
    }

    def fake_rest_accounts(api_token, *, app_id=None, **_kwargs):
        control["deriv_calls"].append(api_token)
        if api_token in deriv_accounts:
            return [dict(item) for item in deriv_accounts[api_token]]
        raise DerivError("Invalid token for secret-owner@example.com")

    def fake_verify_key(api_key, api_secret, **kwargs):
        control["kraken_calls"].append((api_key, api_secret))
        if api_key == ALICE_KRAKEN_KEY and api_secret == ALICE_KRAKEN_SECRET:
            return {"asset_codes": ["XXBT", "ZUSD"], "asset_count": 2}
        raise KrakenError("Kraken rejected this API key.")

    monkeypatch.setattr(deriv_client, "rest_get_accounts", fake_rest_accounts)
    monkeypatch.setattr(kraken_client, "verify_readonly_key", fake_verify_key)
    monkeypatch.setattr(
        mt5_client, "account_snapshot", lambda mt5=None: dict(control["mt5_snapshot"])
    )
    monkeypatch.setattr(
        mt5_client,
        "list_symbols",
        lambda force=False: [{"name": "EURUSD"}, {"name": "GBPUSD"}, {"name": ""}],
    )
    return control


def _csrf(client: TestClient) -> dict[str, str]:
    token = client.cookies.get(csrf_cookie_name())
    return {"X-CSRF-Token": token} if token else {}


def _connect(client: TestClient, provider_id: str, payload: dict | None = None):
    return client.post(
        f"/api/account-connections/{provider_id}/connect",
        json=payload or {},
        headers=_csrf(client),
    )


def _list(client: TestClient):
    response = client.get("/api/account-connections")
    assert response.status_code == 200
    return response.json()


def _db_rows(tmp_path) -> list[dict]:
    connection = sqlite3.connect(tmp_path / "auth.sqlite3")
    connection.row_factory = sqlite3.Row
    try:
        return [
            dict(row)
            for row in connection.execute("SELECT * FROM provider_connections ORDER BY id")
        ]
    finally:
        connection.close()


def _mt5_connected_snapshot():
    return {
        "state": "connected",
        "detail": "Fake terminal reported a logged-in account.",
        "account": {
            "login": 12345678,
            "name": "Fake User",
            "server": "FakeServer-EU",
            "company": "FakeBroker Ltd",
            "currency": "USD",
            "trade_mode": 0,
            "is_demo": True,
            "balance": 999999.0,  # must never reach the API
        },
    }


# ──────────────────────────────────────────────
# Authentication, CSRF and capabilities
# ──────────────────────────────────────────────


def test_account_connections_require_authentication(two_users, fake_providers):
    anon = TestClient(app)
    assert anon.get("/api/account-connections").status_code == 401
    assert (
        anon.post(
            "/api/account-connections/deriv/connect", json={"api_token": ALICE_TOKEN_1}
        ).status_code
        == 401
    )


def test_account_connect_requires_csrf_header(two_users, fake_providers):
    alice, _bob, *_ = two_users
    response = alice.post(
        "/api/account-connections/deriv/connect",
        json={"api_token": ALICE_TOKEN_1},
    )
    assert response.status_code == 403
    assert fake_providers["deriv_calls"] == []


def test_capabilities_report_genuine_support_only(two_users, fake_providers):
    alice, *_ = two_users
    payload = _list(alice)
    assert payload["connections"] == []
    by_id = {item["provider_id"]: item for item in payload["capabilities"]}

    assert by_id["metatrader-5"]["account_connection_supported"] is True
    assert by_id["metatrader-5"]["secret_fields"] == []
    assert by_id["deriv"]["account_connection_supported"] is True
    assert by_id["deriv"]["secret_fields"] == ["api_token"]
    assert by_id["kraken"]["account_connection_supported"] is True
    assert by_id["kraken"]["secret_fields"] == ["api_key", "api_secret"]
    assert by_id["metatrader-5"]["capabilities"]["account_info"] is True
    assert by_id["deriv"]["capabilities"]["account_info"] is True
    assert by_id["kraken"]["capabilities"]["account_info"] is True

    assert by_id["yahoo-finance"]["account_connection_supported"] is False
    assert "historical" in by_id["yahoo-finance"]["detail"]
    assert by_id["metatrader-4"]["account_connection_supported"] is False
    assert "market data only" in by_id["metatrader-4"]["detail"]
    assert by_id["ctrader"]["account_connection_supported"] is False


# ──────────────────────────────────────────────
# Deriv verification lifecycle
# ──────────────────────────────────────────────


def test_deriv_connect_masks_identity_and_never_stores_token(two_users, fake_providers):
    alice, bob, alice_id, _bob_id, tmp_path = two_users

    response = _connect(alice, "deriv", {"api_token": ALICE_DEMO_TOKEN})
    assert response.status_code == 200
    body = response.json()
    connection = body["connection"]
    assert connection["provider_id"] == "deriv"
    assert connection["masked_identifier"] == "VRTC••••6666"
    assert connection["account_type"] == "demo"
    assert connection["currency"] == "USD"
    assert connection["is_active"] is True
    assert body["symbols"]

    text = response.text
    assert ALICE_DEMO_TOKEN not in text
    assert "VRTC55556666" not in text
    assert "424242" not in text  # balances discarded in-process
    assert "CR99990000" not in text  # real account ignored

    alice_list = _list(alice)["connections"]
    assert [item["id"] for item in alice_list] == [connection["id"]]
    assert _list(bob)["connections"] == []

    rows = _db_rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["user_id"] == alice_id
    stored = " ".join(str(value) for value in rows[0].values())
    assert ALICE_DEMO_TOKEN not in stored
    assert "VRTC55556666" not in stored
    assert rows[0]["masked_identifier"] == "VRTC••••6666"
    assert rows[0]["account_key_hash"]


def test_deriv_reconnect_reuses_row_and_switching_changes_active(two_users, fake_providers):
    alice, _bob, *_ = two_users

    first = _connect(alice, "deriv", {"api_token": ALICE_TOKEN_1}).json()["connection"]
    again = _connect(alice, "deriv", {"api_token": ALICE_TOKEN_1}).json()["connection"]
    assert again["id"] == first["id"]
    assert len(_list(alice)["connections"]) == 1

    second = _connect(alice, "deriv", {"api_token": ALICE_TOKEN_2}).json()["connection"]
    assert second["id"] != first["id"]
    connections = {item["id"]: item for item in _list(alice)["connections"]}
    assert connections[first["id"]]["is_active"] is False
    assert connections[second["id"]]["is_active"] is True

    activated = alice.post(
        f"/api/account-connections/{first['id']}/activate", headers=_csrf(alice)
    )
    assert activated.status_code == 200
    connections = {item["id"]: item for item in _list(alice)["connections"]}
    assert connections[first["id"]]["is_active"] is True
    assert connections[second["id"]]["is_active"] is False

    demo = _connect(alice, "deriv", {"api_token": ALICE_DEMO_TOKEN}).json()["connection"]
    assert demo["account_type"] == "demo"
    assert demo["masked_identifier"] == "VRTC••••6666"

    real_only = _connect(alice, "deriv", {"api_token": ALICE_REAL_TOKEN})
    assert real_only.status_code == 403
    assert real_only.json()["detail"]["state"] == "real_account_rejected"
    assert ALICE_REAL_TOKEN not in real_only.text


def test_deriv_rejected_and_missing_tokens_are_safe(two_users, fake_providers):
    alice, *_ = two_users

    rejected = _connect(alice, "deriv", {"api_token": "bad-token-9999"})
    # 400 (not 401): the session is valid; only the provider credential was
    # rejected, so the frontend can show the message instead of signing out.
    assert rejected.status_code == 400
    assert rejected.json()["detail"]["state"] == "authorize_failed"
    assert "bad-token-9999" not in rejected.text
    assert "secret-owner@example.com" not in rejected.text

    missing = _connect(alice, "deriv", {"api_token": ""})
    assert missing.status_code == 400
    assert missing.json()["detail"]["state"] == "missing_secret"
    assert _list(alice)["connections"] == []


def test_deriv_authorize_account_uses_rest_and_discards_balance():
    seen = {}

    class FakeResponse:
        def read(self):
            return json.dumps(
                {
                    "data": [
                        {
                            "account_id": "VRTC99998888",
                            "account_type": "demo",
                            "currency": "USD",
                            "group": "Deriv (BVI) Ltd",
                            "balance": 424242,
                        },
                        {
                            "account_id": "CR77778888",
                            "account_type": "real",
                            "currency": "EUR",
                            "balance": 999999,
                        },
                    ]
                }
            ).encode()

    def fake_opener(request, timeout=None):
        seen["url"] = request.full_url
        seen["headers"] = {key.lower(): value for key, value in request.header_items()}
        return FakeResponse()

    result = deriv_client.authorize_account("tok-abc", app_id="12345", opener=fake_opener)
    assert seen["url"] == deriv_client.DERIV_ACCOUNTS_URL
    assert seen["headers"]["authorization"] == "Bearer tok-abc"
    assert seen["headers"]["deriv-app-id"] == "12345"
    assert result == {
        "loginid": "VRTC99998888",
        "currency": "USD",
        "company": "Deriv (BVI) Ltd",
        "is_virtual": True,
    }
    assert "424242" not in str(result)
    assert "999999" not in str(result)
    assert "tok-abc" not in str(result)


# ──────────────────────────────────────────────
# Kraken verification lifecycle
# ──────────────────────────────────────────────


def test_kraken_connect_masks_key_and_never_stores_secret(two_users, fake_providers):
    alice, bob, _alice_id, _bob_id, tmp_path = two_users

    response = _connect(
        alice,
        "kraken",
        {"api_key": ALICE_KRAKEN_KEY, "api_secret": ALICE_KRAKEN_SECRET},
    )
    assert response.status_code == 200
    body = response.json()
    connection = body["connection"]
    assert connection["masked_identifier"] == "API key ••••1111"
    assert connection["display_name"] == "Kraken read-only API key"
    assert connection["is_active"] is True
    assert any("BTC" in symbol for symbol in body["symbols"])

    assert ALICE_KRAKEN_SECRET not in response.text
    assert ALICE_KRAKEN_KEY not in response.text
    assert "XXBT" not in response.text  # balances/asset values never returned
    assert fake_providers["kraken_calls"] == [(ALICE_KRAKEN_KEY, ALICE_KRAKEN_SECRET)]

    assert _list(bob)["connections"] == []
    rows = _db_rows(tmp_path)
    assert len(rows) == 1
    stored = " ".join(str(value) for value in rows[0].values())
    assert ALICE_KRAKEN_SECRET not in stored
    assert ALICE_KRAKEN_KEY not in stored


def test_kraken_rejected_key_is_safe(two_users, fake_providers):
    alice, *_ = two_users
    response = _connect(
        alice, "kraken", {"api_key": "wrong-key", "api_secret": ALICE_KRAKEN_SECRET}
    )
    # 400 alongside the Deriv case: credential rejected, session still valid.
    assert response.status_code == 400
    assert ALICE_KRAKEN_SECRET not in response.text
    assert _list(alice)["connections"] == []


def test_kraken_verify_readonly_key_signs_and_discards_balances():
    secret = base64.b64encode(b"unit-secret").decode("ascii")
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(
                {
                    "error": [],
                    "result": {"ZUSD": "12345.67890123", "XXBT": "1.50000000"},
                }
            ).encode("utf-8")

    def fake_opener(request, timeout=None):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.header_items())
        captured["data"] = request.data.decode("utf-8")
        return FakeResponse()

    result = kraken_client.verify_readonly_key(
        "unit-key-1234", secret, opener=fake_opener, nonce="12345"
    )
    assert captured["url"] == kraken_client.KRAKEN_PRIVATE_BALANCE_URL
    assert captured["data"] == "nonce=12345"
    expected_sign = kraken_client._kraken_private_signature(secret, "12345", "nonce=12345")
    headers = {key.lower(): value for key, value in captured["headers"].items()}
    assert headers["api-sign"] == expected_sign
    assert headers["api-key"] == "unit-key-1234"
    assert result == {"asset_codes": ["XXBT", "ZUSD"], "asset_count": 2}
    assert "12345.67890123" not in str(result)
    assert "1.50000000" not in str(result)
    assert secret not in str(result)


def test_kraken_verify_readonly_key_rejection_is_safe():
    secret = base64.b64encode(b"unit-secret").decode("ascii")

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"error": ["EAPI:Invalid key"], "result": {}}).encode()

    with pytest.raises(KrakenError) as raised:
        kraken_client.verify_readonly_key(
            "bad-key", secret, opener=lambda request, timeout=None: FakeResponse()
        )
    assert secret not in str(raised.value)
    assert "read/query" in str(raised.value)


# ──────────────────────────────────────────────
# MT5 terminal recognition lifecycle
# ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "state",
    [
        "package_missing",
        "terminal_not_installed",
        "terminal_not_running",
        "terminal_disconnected",
        "not_logged_in",
    ],
)
def test_mt5_unavailable_states_are_honest_409s(two_users, fake_providers, state):
    alice, _bob, *_ = two_users
    fake_providers["mt5_snapshot"] = {
        "state": state,
        "detail": f"Fake terminal state: {state}.",
        "account": None,
    }
    response = _connect(alice, "metatrader-5", {})
    assert response.status_code == 409
    assert response.json()["detail"]["state"] == state
    assert _list(alice)["connections"] == []


def test_mt5_connected_recognizes_masked_account_without_balance(
    two_users, fake_providers
):
    alice, _bob, _alice_id, _bob_id, tmp_path = two_users
    fake_providers["mt5_snapshot"] = _mt5_connected_snapshot()

    response = _connect(alice, "metatrader-5", {})
    assert response.status_code == 200
    body = response.json()
    connection = body["connection"]
    assert connection["masked_identifier"] == "••••5678"
    assert connection["display_name"] == "FakeBroker Ltd • FakeServer-EU"
    assert connection["account_type"] == "demo"
    assert connection["currency"] == "USD"
    assert body["symbols"] == ["EURUSD", "GBPUSD"]
    assert "999999" not in response.text
    assert "Fake User" not in response.text

    again = _connect(alice, "metatrader-5", {}).json()["connection"]
    assert again["id"] == connection["id"]

    rows = _db_rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["masked_identifier"] == "••••5678"


class _FakeMt5Module:
    def __init__(self, *, initialize_ok=True, terminal_connected=True, account=None):
        self._initialize_ok = initialize_ok
        self._terminal_connected = terminal_connected
        self._account = account

    def initialize(self):
        return self._initialize_ok

    def last_error(self):
        return (-10002, "MT5 not initialized")

    def terminal_info(self):
        return type("Terminal", (), {"connected": self._terminal_connected})()

    def account_info(self):
        return self._account


def _fake_account(**overrides):
    fields = {
        "login": 87654321,
        "name": "Fake User",
        "server": "Broker-DC",
        "company": "Broker Ltd",
        "currency": "EUR",
        "trade_mode": 2,
        "balance": 31337.0,
    }
    fields.update(overrides)
    return type("Account", (), fields)()


def test_mt5_account_snapshot_state_machine(monkeypatch):
    monkeypatch.setattr(mt5_client, "_initialized", False)
    monkeypatch.setattr(mt5_client, "package_available", lambda: False)
    assert mt5_client.account_snapshot(_FakeMt5Module())["state"] == "package_missing"

    monkeypatch.setattr(mt5_client, "package_available", lambda: True)
    monkeypatch.setattr(mt5_client, "find_terminal_installations", lambda force=False: [])
    assert (
        mt5_client.account_snapshot(_FakeMt5Module())["state"]
        == "terminal_not_installed"
    )

    monkeypatch.setattr(
        mt5_client, "find_terminal_installations", lambda force=False: ["terminal64.exe"]
    )
    monkeypatch.setattr(mt5_client, "_initialized", False)
    assert (
        mt5_client.account_snapshot(_FakeMt5Module(initialize_ok=False))["state"]
        == "terminal_not_running"
    )

    monkeypatch.setattr(mt5_client, "_initialized", False)
    disconnected = mt5_client.account_snapshot(
        _FakeMt5Module(terminal_connected=False, account=_fake_account())
    )
    assert disconnected["state"] == "terminal_disconnected"
    assert disconnected["account"] is None

    monkeypatch.setattr(mt5_client, "_initialized", False)
    assert (
        mt5_client.account_snapshot(_FakeMt5Module(account=None))["state"]
        == "not_logged_in"
    )

    monkeypatch.setattr(mt5_client, "_initialized", False)
    connected = mt5_client.account_snapshot(_FakeMt5Module(account=_fake_account()))
    assert connected["state"] == "connected"
    account = connected["account"]
    assert account["login"] == 87654321
    assert account["server"] == "Broker-DC"
    assert account["is_demo"] is False
    assert "balance" not in account
    assert "31337" not in str(account)
    monkeypatch.setattr(mt5_client, "_initialized", False)


# ──────────────────────────────────────────────
# Unsupported providers and cross-user isolation
# ──────────────────────────────────────────────


def test_unsupported_providers_offer_no_fake_connect(two_users, fake_providers):
    alice, *_ = two_users

    yahoo = _connect(alice, "yahoo-finance", {})
    assert yahoo.status_code == 400
    assert yahoo.json()["detail"]["state"] == "account_connection_unsupported"
    assert "historical" in yahoo.json()["detail"]["message"]

    mt4 = _connect(alice, "metatrader-4", {})
    assert mt4.status_code == 400
    assert mt4.json()["detail"]["state"] == "account_connection_unsupported"
    assert "market data only" in mt4.json()["detail"]["message"]

    unknown = _connect(alice, "not-a-provider", {})
    assert unknown.status_code == 404
    assert unknown.json()["detail"]["state"] == "unknown_provider"

    assert _list(alice)["connections"] == []


def test_connections_are_isolated_between_users(two_users, fake_providers):
    alice, bob, *_ = two_users
    connection = _connect(alice, "deriv", {"api_token": ALICE_TOKEN_1}).json()[
        "connection"
    ]

    bob_disconnect = bob.post(
        f"/api/account-connections/{connection['id']}/disconnect", headers=_csrf(bob)
    )
    assert bob_disconnect.status_code == 404

    bob_activate = bob.post(
        f"/api/account-connections/{connection['id']}/activate", headers=_csrf(bob)
    )
    assert bob_activate.status_code == 404

    assert _list(bob)["connections"] == []
    assert len(_list(alice)["connections"]) == 1

    deleted = alice.post(
        f"/api/account-connections/{connection['id']}/disconnect", headers=_csrf(alice)
    )
    assert deleted.status_code == 200
    assert deleted.json()["disconnected"] is True
    assert _list(alice)["connections"] == []

    assert (
        alice.post(
            f"/api/account-connections/{connection['id']}/disconnect",
            headers=_csrf(alice),
        ).status_code
        == 404
    )
