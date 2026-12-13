"""EcoCash coming-soon capability tests (backend).

EcoCash is registered as coming soon with deposits and withdrawals disabled,
and no payment credential is ever collected. The endpoint is session-gated
like account connections. Every account lives in a temporary auth database;
production/local data is never touched and no payment API is contacted.
"""

from __future__ import annotations

import contextlib

import pytest
from fastapi.testclient import TestClient

from app.auth import reset_auth_state
from app.main import app
from app.services.provider_connections import reset_provider_connection_state
from app.services.user_services import clear_user_services
from app.integrations.payments import (
    ECOCASH_CAPABILITY,
    list_payment_capabilities,
    payments_capabilities_response,
)

pytestmark = pytest.mark.real_auth

STRONG_SECRET = "payments-capabilities-test-secret-0123456789ab"
PASSWORD = "correct-horse-battery"

FORBIDDEN_KEY_FRAGMENTS = ("pin", "password", "otp", "secret", "token", "api_key")


def _all_keys(node):
    if isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _all_keys(value)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _all_keys(item)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("USER_DATA_ROOT", str(tmp_path / "users"))
    monkeypatch.setenv("AUTH_SECRET", STRONG_SECRET)
    monkeypatch.setenv("PAPER_TRADING_DB_PATH", str(tmp_path / "paper.sqlite3"))
    for name in (
        "APP_ENV",
        "ENVIRONMENT",
        "AUTH_MAX_FAILED_ATTEMPTS",
        "AUTH_LOCKOUT_SECONDS",
        "AUTH_FAILURE_WINDOW_SECONDS",
        "AUTH_COOKIE_SECURE",
        "AUTH_SESSION_SECONDS",
        "DATABASE_URL",
        "PAYMENTS_MODE",
        "ECOCASH_BASE_URL",
        "ECOCASH_MERCHANT_ID",
        "ECOCASH_CALLBACK_SECRET",
        "CARD_GATEWAY_MODE",
        "CARD_GATEWAY_BASE_URL",
        "CARD_GATEWAY_MERCHANT_ID",
        "CARD_GATEWAY_CALLBACK_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_auth_state()
    reset_provider_connection_state()
    clear_user_services()

    with TestClient(app) as test_client:
        yield test_client

    reset_auth_state()
    reset_provider_connection_state()
    clear_user_services()


@pytest.fixture
def signed_in(client):
    register = client.post(
        "/api/auth/register",
        json={"email": "payer@example.com", "password": PASSWORD},
    )
    assert register.status_code == 201
    return client


def test_capabilities_require_authentication(client):
    response = client.get("/api/payments/capabilities")
    assert response.status_code == 401


def test_ecocash_capabilities_are_coming_soon_and_disabled(signed_in):
    response = signed_in.get("/api/payments/capabilities")
    assert response.status_code == 200
    payload = response.json()

    by_id = {item["id"]: item for item in payload["providers"]}
    assert "ecocash" in by_id
    ecocash = by_id["ecocash"]
    assert ecocash["name"] == "EcoCash"
    assert ecocash["status"] == "coming_soon"
    assert ecocash["deposits_enabled"] is False
    assert ecocash["withdrawals_enabled"] is False
    assert ecocash["credential_collection"] == "none"
    assert ecocash["requires_authorized_integration"] is True

    funding = payload["paper_funding"]
    assert funding["virtual_only"] is True
    assert funding["deposits_enabled"] is False
    assert funding["withdrawals_enabled"] is False
    assert funding["profits_withdrawable"] is False


def test_no_payment_credential_field_is_ever_offered(signed_in):
    payload = signed_in.get("/api/payments/capabilities").json()
    for key in _all_keys(payload):
        lowered = key.lower()
        for fragment in FORBIDDEN_KEY_FRAGMENTS:
            assert fragment not in lowered, f"unexpected credential field: {key}"


def test_registry_defaults_stay_disabled():
    assert ECOCASH_CAPABILITY.id == "ecocash"
    assert ECOCASH_CAPABILITY.status == "coming_soon"
    assert ECOCASH_CAPABILITY.deposits_enabled is False
    assert ECOCASH_CAPABILITY.withdrawals_enabled is False
    assert ECOCASH_CAPABILITY.credential_collection == "none"
    assert list_payment_capabilities()[0]["id"] == "ecocash"
    assert payments_capabilities_response()["paper_funding"]["virtual_only"] is True


def test_no_payment_action_routes_exist(signed_in):
    # There is deliberately no deposit/withdraw/transfer endpoint: payment
    # attempts must not find a route (404/405), never a fake success.
    for method, path in (
        ("post", "/api/payments/deposit"),
        ("post", "/api/payments/withdraw"),
        ("post", "/api/payments/ecocash/deposit"),
        ("post", "/api/payments/ecocash/withdraw"),
    ):
        response = getattr(signed_in, method)(path, json={})
        assert response.status_code in (404, 405), path
        assert response.status_code != 200
