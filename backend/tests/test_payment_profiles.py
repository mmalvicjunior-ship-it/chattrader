"""Owner payment profile and customer payment summary tests (backend).

Everything runs against temporary auth/paper SQLite databases with real
registration and sessions. The owner is selected by CHATTRADER_OWNER_EMAIL;
no token, PIN, OTP, card detail or provider credential is ever accepted or
stored. Customer endpoints are checked for strict per-user isolation and the
owner merchant table is checked separately from paper balances and trades.
"""

from __future__ import annotations

import contextlib
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.auth import csrf_cookie_name, reset_auth_state
from app.main import app
from app.services.payment_profiles import reset_payment_profile_state
from app.services.provider_connections import reset_provider_connection_state
from app.services.user_services import clear_user_services

pytestmark = pytest.mark.real_auth

STRONG_SECRET = "payment-profiles-test-secret-0123456789ab"
PASSWORD = "correct-horse-battery"
OWNER_EMAIL = "owner@example.com"
CUSTOMER_EMAIL = "customer@example.com"
FORBIDDEN_KEY_FRAGMENTS = ("pin", "password", "otp", "secret", "token", "api_key")
CALLBACK_SECRET = "profile-test-callback-secret-do-not-leak"


def _all_keys(node):
    if isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _all_keys(value)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _all_keys(item)


@pytest.fixture
def two_users(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("USER_DATA_ROOT", str(tmp_path / "users"))
    monkeypatch.setenv("PAPER_TRADING_DB_PATH", str(tmp_path / "paper.sqlite3"))
    monkeypatch.setenv("AUTH_SECRET", STRONG_SECRET)
    monkeypatch.setenv("CHATTRADER_OWNER_EMAIL", OWNER_EMAIL)
    for name in (
        "APP_ENV",
        "ENVIRONMENT",
        "DATABASE_URL",
        "PAYMENTS_MODE",
        "PAYNOW_MODE",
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
    reset_payment_profile_state()
    clear_user_services()

    with contextlib.ExitStack() as stack:
        owner = stack.enter_context(TestClient(app))
        customer = stack.enter_context(TestClient(app))
        owner_register = owner.post(
            "/api/auth/register",
            json={"email": OWNER_EMAIL, "password": PASSWORD},
        )
        customer_register = customer.post(
            "/api/auth/register",
            json={"email": CUSTOMER_EMAIL, "password": PASSWORD},
        )
        assert owner_register.status_code == 201, owner_register.text
        assert customer_register.status_code == 201, customer_register.text
        yield (
            owner,
            customer,
            int(owner_register.json()["user"]["id"]),
            int(customer_register.json()["user"]["id"]),
            tmp_path,
        )

    reset_auth_state()
    reset_provider_connection_state()
    reset_payment_profile_state()
    clear_user_services()


def _csrf(client: TestClient) -> dict[str, str]:
    token = client.cookies.get(csrf_cookie_name())
    return {"X-CSRF-Token": token} if token else {}


def _save(owner: TestClient, body: dict):
    return owner.post(
        "/api/payment-profiles/owner", json=body, headers=_csrf(owner)
    )


def _enable_sandbox(monkeypatch):
    monkeypatch.setenv("PAYMENTS_MODE", "sandbox")
    monkeypatch.setenv("PAYNOW_MODE", "sandbox")
    monkeypatch.setenv("ECOCASH_BASE_URL", "https://sandbox.invalid/ecocash")
    monkeypatch.setenv("ECOCASH_MERCHANT_ID", "profile-test-merchant")
    monkeypatch.setenv("ECOCASH_CALLBACK_SECRET", CALLBACK_SECRET)
    monkeypatch.setenv("CARD_GATEWAY_MODE", "sandbox")
    monkeypatch.setenv("CARD_GATEWAY_BASE_URL", "https://sandbox.invalid/card")
    monkeypatch.setenv("CARD_GATEWAY_MERCHANT_ID", "profile-test-card-merchant")
    monkeypatch.setenv("CARD_GATEWAY_CALLBACK_SECRET", CALLBACK_SECRET)
    monkeypatch.setenv("PAYNOW_BASE_URL", "https://sandbox.invalid/paynow")
    monkeypatch.setenv("PAYNOW_INTEGRATION_ID", "profile-test-paynow")
    monkeypatch.setenv("PAYNOW_CALLBACK_SECRET", CALLBACK_SECRET)


def _owner_rows(tmp_path):
    connection = sqlite3.connect(tmp_path / "auth.sqlite3")
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(
            "SELECT * FROM owner_payment_profiles ORDER BY user_id"
        )]
    finally:
        connection.close()


def _paper_count(tmp_path) -> int:
    connection = sqlite3.connect(tmp_path / "paper.sqlite3")
    try:
        return int(connection.execute(
            "SELECT COUNT(*) FROM payment_transactions"
        ).fetchone()[0])
    finally:
        connection.close()


def test_authentication_and_owner_gate(two_users):
    owner, customer, *_ = two_users
    anonymous = TestClient(app)

    assert anonymous.get("/api/payment-profiles/me").status_code == 401
    assert anonymous.get("/api/payment-profiles/owner").status_code == 401

    assert customer.get("/api/payment-profiles/me").status_code == 200
    denied = customer.get("/api/payment-profiles/owner")
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "owner_access_required"

    denied_save = _save(customer, {"ecocash_phone_number": "0771234567"})
    assert denied_save.status_code == 403
    assert denied_save.json()["detail"]["code"] == "owner_access_required"

    # Writes via browser cookies also require the existing CSRF token.
    assert owner.post(
        "/api/payment-profiles/owner", json={"ecocash_phone_number": "0771234567"}
    ).status_code == 403


def test_owner_can_save_update_and_clear_masked_number(two_users):
    owner, _, owner_id, _, tmp_path = two_users

    initial = owner.get("/api/payment-profiles/owner")
    assert initial.status_code == 200
    assert initial.json()["has_ecocash_number"] is False
    assert initial.json()["ecocash_number_masked"] is None

    saved = _save(owner, {"ecocash_phone_number": "+263 77 123 4567"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["has_ecocash_number"] is True
    assert saved.json()["ecocash_number_masked"] == "****4567"

    rows = _owner_rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["user_id"] == owner_id
    assert rows[0]["ecocash_number"] == "263771234567"

    updated = _save(owner, {"ecocash_phone_number": "077-234-5678"})
    assert updated.status_code == 200
    assert updated.json()["ecocash_number_masked"] == "****5678"
    assert _owner_rows(tmp_path)[0]["ecocash_number"] == "0772345678"

    cleared = _save(owner, {"ecocash_phone_number": None})
    assert cleared.status_code == 200
    assert cleared.json()["has_ecocash_number"] is False
    assert cleared.json()["ecocash_number_masked"] is None
    assert _owner_rows(tmp_path)[0]["ecocash_number"] is None


def test_owner_profile_rejects_credentials_and_invalid_numbers(two_users):
    owner, _, _, _, tmp_path = two_users

    for body in (
        {"ecocash_phone_number": "0771234567", "ecocash_pin": "1234"},
        {"ecocash_phone_number": "0771234567", "password": "hunter2"},
        {"ecocash_number": "0771234567"},
        {"card_number": "4111111111111111", "cvv": "123"},
        {"ecocash_phone_number": "not-a-phone"},
        {"ecocash_phone_number": "1234"},
    ):
        response = _save(owner, body)
        assert response.status_code == 422, body
        detail = response.json()["detail"]
        code = detail.get("code") if isinstance(detail, dict) else "validation_failed"
        assert code in {"invalid_ecocash_number", "validation_failed"}

    assert _owner_rows(tmp_path) == []
    dump = str(_owner_rows(tmp_path))
    for fragment in ("pin", "password", "otp", "secret", "token", "api_key"):
        assert fragment not in dump.lower()


def test_customer_profile_is_scoped_and_excludes_owner_settings(
    two_users, monkeypatch
):
    owner, customer, _, _, tmp_path = two_users
    _enable_sandbox(monkeypatch)

    customer_txn = customer.post(
        "/api/payments/transactions",
        json={
            "kind": "deposit",
            "amount_cents": 2500,
            "currency": "USD",
            "client_reference": "customer-only",
            "payment_method": "ecocash",
        },
        headers=_csrf(customer),
    )
    owner_txn = owner.post(
        "/api/payments/transactions",
        json={
            "kind": "deposit",
            "amount_cents": 9900,
            "currency": "USD",
            "client_reference": "owner-only",
            "payment_method": "card",
        },
        headers=_csrf(owner),
    )
    assert customer_txn.status_code == 201, customer_txn.text
    assert owner_txn.status_code == 201, owner_txn.text
    _save(owner, {"ecocash_phone_number": "+263771234567"})

    payload = customer.get("/api/payment-profiles/me").json()
    assert payload["account"]["email"] == CUSTOMER_EMAIL
    assert payload["history_count"] == 1
    assert [item["client_reference"] for item in payload["payment_history"]] == [
        "customer-only"
    ]
    assert all(
        "owner-only" not in str(item) for item in payload["payment_history"]
    )
    for key in _all_keys(payload):
        lowered = key.lower()
        assert "merchant" not in lowered
        assert "ecocash_number" not in lowered
    for fragment in FORBIDDEN_KEY_FRAGMENTS:
        assert all(fragment not in key.lower() for key in _all_keys(payload))

    owner_payload = owner.get("/api/payment-profiles/me").json()
    assert owner_payload["account"]["email"] == OWNER_EMAIL
    assert [item["client_reference"] for item in owner_payload["payment_history"]] == [
        "owner-only"
    ]
    assert _paper_count(tmp_path) == 2


def test_profile_survives_logout_and_sign_in(two_users):
    owner, _, _, _, _ = two_users
    saved = _save(owner, {"ecocash_phone_number": "+263771234567"})
    assert saved.status_code == 200

    assert owner.post("/api/auth/logout").status_code == 200
    signed_back_in = TestClient(app)
    login = signed_back_in.post(
        "/api/auth/login", json={"email": OWNER_EMAIL, "password": PASSWORD}
    )
    assert login.status_code == 200, login.text
    reloaded = signed_back_in.get("/api/payment-profiles/owner")
    assert reloaded.status_code == 200
    assert reloaded.json()["ecocash_number_masked"] == "****4567"


def test_payment_options_report_configuration_and_sandbox_state(
    two_users, monkeypatch
):
    owner, _, _, _, _ = two_users
    _enable_sandbox(monkeypatch)

    payload = owner.get("/api/payment-profiles/owner").json()
    options = {item["id"]: item for item in payload["payment_options"]}
    assert set(options) == {
        "ecocash", "visa", "mastercard", "onemoney", "telecash", "paynow"
    }
    for option in options.values():
        assert option["availability"] == "sandbox"
        assert option["configuration_status"] == "configured"
        assert option["sandbox_enabled"] is True
        assert option["live_processing_enabled"] is False
        assert option["display_label"] == "Sandbox — test only"

    monkeypatch.setenv("PAYMENTS_MODE", "live")
    monkeypatch.setenv("CARD_GATEWAY_MODE", "unavailable")
    monkeypatch.setenv("PAYNOW_MODE", "unavailable")
    monkeypatch.delenv("ECOCASH_MERCHANT_ID", raising=False)
    monkeypatch.delenv("CARD_GATEWAY_MERCHANT_ID", raising=False)
    monkeypatch.delenv("PAYNOW_INTEGRATION_ID", raising=False)
    monkeypatch.delenv("PAYNOW_CALLBACK_SECRET", raising=False)
    monkeypatch.delenv("PAYNOW_BASE_URL", raising=False)
    payload = owner.get("/api/payment-profiles/owner").json()
    options = {item["id"]: item for item in payload["payment_options"]}
    assert options["ecocash"]["availability"] == "unavailable"
    assert options["ecocash"]["configuration_status"] == "requires_configuration"
    assert options["ecocash"]["sandbox_enabled"] is False
    for option_id in ("onemoney", "telecash"):
        assert options[option_id]["availability"] == "unavailable"
        assert options[option_id]["configuration_status"] == "requires_configuration"
        assert options[option_id]["sandbox_enabled"] is False
    for option_id in ("visa", "mastercard", "paynow"):
        assert options[option_id]["availability"] == "coming_soon"
        assert options[option_id]["configuration_status"] == "requires_configuration"
        assert options[option_id]["sandbox_enabled"] is False
    for fragment in FORBIDDEN_KEY_FRAGMENTS:
        assert all(fragment not in key.lower() for key in _all_keys(payload))


def test_additive_profile_table_preserves_auth_and_paper_rows(two_users, monkeypatch):
    owner, _, _, _, tmp_path = two_users
    _enable_sandbox(monkeypatch)
    response = owner.post(
        "/api/payments/transactions",
        json={
            "kind": "deposit",
            "amount_cents": 100,
            "currency": "USD",
            "client_reference": "preserved",
            "payment_method": "ecocash",
        },
        headers=_csrf(owner),
    )
    assert response.status_code == 201
    _save(owner, {"ecocash_phone_number": "+263771234567"})

    connection = sqlite3.connect(tmp_path / "auth.sqlite3")
    try:
        users = connection.execute("SELECT email FROM users ORDER BY email").fetchall()
        sessions = connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    finally:
        connection.close()
    assert [row[0] for row in users] == sorted([OWNER_EMAIL, CUSTOMER_EMAIL])
    assert sessions >= 2
    assert {"users", "sessions", "owner_payment_profiles"} <= tables
    assert _paper_count(tmp_path) == 1
