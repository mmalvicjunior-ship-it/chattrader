"""Paynow-style EcoCash/card sandbox adapter tests (backend).

These tests exercise the documented Paynow form interface through an injected
local transport: no network call, real provider, credential or customer payment
data is used. They cover signed initiation, public checkout URL handling,
authenticated status polls, signed status updates, duplicate/conflicting
outcomes, explicit timeout/failure handling, customer isolation and paper
balance preservation. Live processing stays inert throughout.
"""

from __future__ import annotations

import json
import sqlite3
import urllib.parse

import pytest
from fastapi.testclient import TestClient

from app.auth import csrf_cookie_name, reset_auth_state
from app.integrations import paynow as paynow_module
from app.integrations.paynow import PaynowError, paynow_signature
from app.main import app
from app.services.paper_storage import connect
from app.services.provider_connections import reset_provider_connection_state
from app.services.user_services import clear_user_services

pytestmark = pytest.mark.real_auth

STRONG_SECRET = "paynow-sandbox-test-secret-0123456789"
PASSWORD = "correct-horse-battery"
INTEGRATION_ID = "test-integration-214"
API_KEY = "test-integration-key-do-not-leak"
CALLBACK_SECRET = "test-callback-secret-do-not-leak"
BASE_URL = "https://sandbox.invalid/paynow/initiate"
POLL_URL = "https://sandbox.invalid/paynow/poll"
BROWSER_URL = "https://sandbox.invalid/paynow/checkout/start"
RETURN_URL = "https://app.invalid/payments/return"
RESULT_URL = "https://app.invalid/api/payments/callbacks/paynow"
OWNER_EMAIL = "mmalvicjunior@gmail.com"
FORBIDDEN_KEY_FRAGMENTS = ("pin", "password", "otp", "secret", "token", "api_key")


@pytest.fixture
def paper_db(tmp_path):
    return tmp_path / "paper.sqlite3"


@pytest.fixture
def client(tmp_path, monkeypatch, paper_db):
    monkeypatch.setenv("AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("USER_DATA_ROOT", str(tmp_path / "users"))
    monkeypatch.setenv("AUTH_SECRET", STRONG_SECRET)
    monkeypatch.setenv("PAPER_TRADING_DB_PATH", str(paper_db))
    for name in (
        "APP_ENV",
        "ENVIRONMENT",
        "DATABASE_URL",
        "PAYMENTS_MODE",
        "ECOCASH_BASE_URL",
        "ECOCASH_MERCHANT_ID",
        "ECOCASH_CALLBACK_SECRET",
        "ECOCASH_INTEGRATION_ID",
        "ECOCASH_API_KEY",
        "ECOCASH_RETURN_URL",
        "ECOCASH_RESULT_URL",
        "ECOCASH_SANDBOX_ADAPTER",
        "ECOCASH_TIMEOUT_SECONDS",
        "CARD_GATEWAY_MODE",
        "CARD_GATEWAY_BASE_URL",
        "CARD_GATEWAY_MERCHANT_ID",
        "CARD_GATEWAY_CALLBACK_SECRET",
        "CARD_GATEWAY_INTEGRATION_ID",
        "CARD_GATEWAY_API_KEY",
        "CARD_GATEWAY_RETURN_URL",
        "CARD_GATEWAY_RESULT_URL",
        "CARD_GATEWAY_SANDBOX_ADAPTER",
        "CARD_GATEWAY_TIMEOUT_SECONDS",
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


def _enable_paynow_sandbox(monkeypatch):
    monkeypatch.setenv("PAYMENTS_MODE", "sandbox")
    monkeypatch.setenv("ECOCASH_BASE_URL", BASE_URL)
    monkeypatch.setenv("ECOCASH_MERCHANT_ID", "test-merchant")
    monkeypatch.setenv("ECOCASH_CALLBACK_SECRET", CALLBACK_SECRET)
    monkeypatch.setenv("ECOCASH_INTEGRATION_ID", INTEGRATION_ID)
    monkeypatch.setenv("ECOCASH_API_KEY", API_KEY)
    monkeypatch.setenv("ECOCASH_RETURN_URL", RETURN_URL)
    monkeypatch.setenv("ECOCASH_RESULT_URL", RESULT_URL)
    monkeypatch.setenv("ECOCASH_SANDBOX_ADAPTER", "paynow")
    monkeypatch.setenv("ECOCASH_TIMEOUT_SECONDS", "2")


def _csrf(client: TestClient) -> dict[str, str]:
    token = client.cookies.get(csrf_cookie_name())
    return {"X-CSRF-Token": token} if token else {}


def _register(client: TestClient, email: str) -> int:
    response = client.post(
        "/api/auth/register", json={"email": email, "password": PASSWORD}
    )
    assert response.status_code == 201, response.text
    me = client.get("/api/auth/me")
    assert me.status_code == 200, me.text
    return int(me.json()["user"]["id"])


def _create(client: TestClient, **overrides):
    body = {"kind": "deposit", "amount_cents": 2500, "currency": "USD"}
    body.update(overrides)
    return client.post("/api/payments/transactions", json=body, headers=_csrf(client))


def _initiate(client: TestClient, reference: str):
    return client.post(
        f"/api/payments/transactions/{reference}/initiate",
        headers=_csrf(client),
    )


def _check(client: TestClient, reference: str):
    return client.post(
        f"/api/payments/transactions/{reference}/check-status",
        headers=_csrf(client),
    )


def _detail_code(response) -> str | None:
    detail = response.json().get("detail")
    return detail.get("code") if isinstance(detail, dict) else None


def _signed_form(fields: list[tuple[str, object]]) -> bytes:
    values = [str(value) for _, value in fields]
    pairs = list(fields) + [("hash", paynow_signature(values, API_KEY))]
    return urllib.parse.urlencode(
        [(key, str(value)) for key, value in pairs]
    ).encode("utf-8")


def _install_transport(monkeypatch, poll_status="Sent", *, reference_override=None,
                       amount_override=None, timeout=False, bad_signature=False):
    """Local test double for the documented Paynow form endpoints."""

    def post(url, data, headers, timeout_seconds):
        assert headers.get("Content-Type") == "application/x-www-form-urlencoded"
        assert 0 < timeout_seconds <= 30
        if timeout:
            raise PaynowError("provider_timeout", "Payment provider did not respond in time.")
        if url == BASE_URL:
            fields = urllib.parse.parse_qsl(data.decode("utf-8"), keep_blank_values=True)
            values = [value for key, value in fields if key != "hash"]
            digest = dict(fields).get("hash", "")
            assert digest == paynow_signature(values, API_KEY)
            body = _signed_form([
                ("status", "Ok"),
                ("browserurl", BROWSER_URL),
                ("pollurl", POLL_URL),
                ("paynowreference", "PN-12345"),
            ])
            if bad_signature:
                return body.replace(b"hash=", b"hash=0", 1)
            return body
        if url == POLL_URL:
            reference = reference_override or "ECO-expected"
            amount = amount_override or "25.00"
            body = _signed_form([
                ("reference", reference),
                ("amount", amount),
                ("status", poll_status),
                ("paynowreference", "PN-12345"),
                ("pollurl", POLL_URL),
            ])
            if bad_signature:
                return body.replace(b"hash=", b"hash=0", 1)
            return body
        raise AssertionError(f"unexpected provider URL: {url}")

    monkeypatch.setattr(paynow_module, "_default_post", post)


def _initiated_transaction(client):
    created = _create(client)
    assert created.status_code == 201, created.text
    reference = created.json()["reference"]
    initiated = _initiate(client, reference)
    assert initiated.status_code == 200, initiated.text
    return reference


# ---------------------------------------------------------------------------
# Capability and configuration safety
# ---------------------------------------------------------------------------

def test_capability_exposes_adapter_without_credentials(client, monkeypatch):
    _enable_paynow_sandbox(monkeypatch)
    _register(client, "payer@example.com")
    payload = client.get("/api/payments/capabilities").json()
    eco = next(item for item in payload["providers"] if item["id"] == "ecocash")
    assert eco["status"] == "sandbox"
    assert eco["sandbox_adapter"] == "paynow"
    assert eco["provider_client_ready"] is True
    assert eco["live_processing_enabled"] is False
    assert eco["callback_verification"] == "hmac_sha256"
    for key in eco:
        for fragment in FORBIDDEN_KEY_FRAGMENTS:
            assert fragment not in key.lower(), key
    serialized = json.dumps(payload)
    assert API_KEY not in serialized
    assert INTEGRATION_ID not in serialized
    assert RESULT_URL not in serialized


def test_missing_paynow_configuration_fails_closed(client, monkeypatch):
    monkeypatch.setenv("PAYMENTS_MODE", "sandbox")
    monkeypatch.setenv("ECOCASH_SANDBOX_ADAPTER", "paynow")
    _register(client, "payer@example.com")
    payload = client.get("/api/payments/capabilities").json()
    eco = next(item for item in payload["providers"] if item["id"] == "ecocash")
    assert eco["sandbox_enabled"] is True
    assert eco["provider_client_ready"] is False

    created = _create(client)
    assert created.status_code == 201
    response = _initiate(client, created.json()["reference"])
    assert response.status_code == 503
    assert _detail_code(response) == "provider_unavailable"
    row = client.get(
        f"/api/payments/transactions/{created.json()['reference']}"
    ).json()
    assert row["status"] == "pending"
    assert row["initiation_status"] in {"not_initiated", "failed"}


# ---------------------------------------------------------------------------
# Initiation
# ---------------------------------------------------------------------------

def test_signed_initiation_records_public_checkout_and_owner(client, monkeypatch):
    _enable_paynow_sandbox(monkeypatch)
    _install_transport(monkeypatch)
    owner_id = _register(client, OWNER_EMAIL)
    customer_id = _register(client, "payer@example.com")
    created = _create(client)
    assert created.status_code == 201
    txn = created.json()
    assert "merchant_owner_user_id" not in txn
    assert txn["customer_user_id"] == customer_id
    assert txn["initiation_status"] == "not_initiated"
    assert txn["checkout_url"] is None
    with connect(None, postgres=False) as connection:
        stored_owner = connection.execute(
            "SELECT merchant_owner_user_id FROM payment_transactions WHERE reference = ?",
            (txn["reference"],),
        ).fetchone()[0]
    assert stored_owner == owner_id

    initiated = _initiate(client, txn["reference"]).json()
    assert initiated["status"] == "pending"
    assert initiated["initiation_status"] == "initiated"
    assert initiated["checkout_url"] == BROWSER_URL
    assert initiated["provider_payment_id"] == "PN-12345"
    assert "poll_url" not in initiated
    assert API_KEY not in json.dumps(initiated)
    assert POLL_URL not in json.dumps(initiated)

    replay = _initiate(client, txn["reference"])
    assert replay.status_code == 200
    assert replay.json()["checkout_url"] == BROWSER_URL


def test_initiation_timeout_and_bad_signature_never_succeed(client, monkeypatch):
    _enable_paynow_sandbox(monkeypatch)
    _register(client, "payer@example.com")
    _install_transport(monkeypatch, timeout=True)
    reference = _create(client).json()["reference"]
    timed_out = _initiate(client, reference)
    assert timed_out.status_code == 504
    assert _detail_code(timed_out) == "provider_timeout"
    row = client.get(f"/api/payments/transactions/{reference}").json()
    assert row["status"] == "pending"
    assert row["initiation_status"] == "failed"
    assert row["last_provider_status"] == "provider_timeout"

    _install_transport(monkeypatch, bad_signature=True)
    # Re-enable initiation after a recorded failure so transport errors can be
    # retried without changing the ledger status.
    with connect(None, postgres=False) as connection:
        connection.execute(
            "UPDATE payment_transactions SET initiation_status = 'not_initiated' "
            "WHERE reference = ?",
            (reference,),
        )
    bad = _initiate(client, reference)
    assert bad.status_code == 502
    assert _detail_code(bad) == "invalid_provider_signature"
    row = client.get(f"/api/payments/transactions/{reference}").json()
    assert row["status"] == "pending"
    assert row["initiation_status"] == "failed"


# ---------------------------------------------------------------------------
# Status polling and signed status updates
# ---------------------------------------------------------------------------

def test_status_poll_maps_pending_success_failure_and_cancel(client, monkeypatch):
    _enable_paynow_sandbox(monkeypatch)
    _install_transport(monkeypatch)
    _register(client, "payer@example.com")
    before = client.get("/api/paper/account").json()

    pending_ref = _initiated_transaction(client)
    _install_transport(monkeypatch, poll_status="Sent", reference_override=pending_ref)
    pending = _check(client, pending_ref)
    assert pending.status_code == 200, pending.text
    assert pending.json()["status"] == "pending"
    assert pending.json()["last_provider_status"] == "Sent"

    _install_transport(monkeypatch, poll_status="Paid", reference_override=pending_ref)
    successful = _check(client, pending_ref)
    assert successful.status_code == 200
    assert successful.json()["status"] == "successful"
    replay = _check(client, pending_ref)
    assert replay.status_code == 200
    assert replay.json()["status"] == "successful"
    conflict = _check(client, pending_ref)
    assert conflict.status_code == 200  # terminal replay remains idempotent

    failed_ref = _initiated_transaction(client)
    _install_transport(monkeypatch, poll_status="Disputed", reference_override=failed_ref)
    failed = _check(client, failed_ref)
    assert failed.status_code == 200
    assert failed.json()["status"] == "failed"
    assert failed.json()["failure_code"] == "provider_disputed"

    cancelled_ref = _initiated_transaction(client)
    _install_transport(monkeypatch, poll_status="Cancelled", reference_override=cancelled_ref)
    cancelled = _check(client, cancelled_ref)
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    after = client.get("/api/paper/account").json()
    for key in (
        "starting_balance", "cash", "available_balance", "total_realized_pnl",
        "trades", "positions",
    ):
        assert after[key] == before[key]


def test_status_poll_timeout_and_mismatch_are_typed_failures(client, monkeypatch):
    _enable_paynow_sandbox(monkeypatch)
    _install_transport(monkeypatch)
    _register(client, "payer@example.com")

    timeout_ref = _initiated_transaction(client)
    _install_transport(monkeypatch, timeout=True)
    timeout = _check(client, timeout_ref)
    assert timeout.status_code == 504
    assert _detail_code(timeout) == "provider_timeout"
    assert client.get(f"/api/payments/transactions/{timeout_ref}").json()["status"] == "pending"

    _install_transport(monkeypatch)
    wrong_ref = _initiated_transaction(client)
    _install_transport(
        monkeypatch, poll_status="Paid", reference_override="ECO-another-order"
    )
    mismatch = _check(client, wrong_ref)
    assert mismatch.status_code == 502
    assert _detail_code(mismatch) == "provider_reference_mismatch"

    _install_transport(monkeypatch)
    bad_amount_ref = _initiated_transaction(client)
    _install_transport(
        monkeypatch, poll_status="Paid", reference_override=bad_amount_ref,
        amount_override="99.00",
    )
    amount_error = _check(client, bad_amount_ref)
    assert amount_error.status_code == 502
    assert _detail_code(amount_error) == "provider_amount_mismatch"
    assert client.get(f"/api/payments/transactions/{bad_amount_ref}").json()["status"] == "pending"


def test_check_status_requires_initiation(client, monkeypatch):
    _enable_paynow_sandbox(monkeypatch)
    _install_transport(monkeypatch)
    _register(client, "payer@example.com")
    created = _create(client).json()
    response = _check(client, created["reference"])
    assert response.status_code == 409
    assert _detail_code(response) == "provider_not_initiated"


def test_signed_status_update_applies_and_replays(client, monkeypatch):
    _enable_paynow_sandbox(monkeypatch)
    _install_transport(monkeypatch)
    _register(client, "payer@example.com")
    reference = _initiated_transaction(client)
    body = _signed_form([
        ("reference", reference),
        ("amount", "25.00"),
        ("status", "Paid"),
        ("paynowreference", "PN-12345"),
        ("pollurl", POLL_URL),
    ])
    first = client.post(
        "/api/payments/callbacks/paynow",
        content=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert first.status_code == 200, first.text
    assert first.json()["transaction"]["status"] == "successful"
    replay = client.post(
        "/api/payments/callbacks/paynow",
        content=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert replay.status_code == 200
    assert replay.json()["transaction"]["status"] == "successful"

    other_ref = _initiated_transaction(client)
    forged = _signed_form([
        ("reference", other_ref),
        ("amount", "25.00"),
        ("status", "Paid"),
        ("paynowreference", "PN-999"),
    ]).replace(b"hash=", b"hash=0", 1)
    forged_response = client.post(
        "/api/payments/callbacks/paynow",
        content=forged,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert forged_response.status_code == 401
    assert _detail_code(forged_response) == "invalid_callback_signature"
    assert client.get(f"/api/payments/transactions/{other_ref}").json()["status"] == "pending"


def test_signed_status_update_fails_closed_without_key(client, monkeypatch):
    monkeypatch.setenv("PAYMENTS_MODE", "sandbox")
    monkeypatch.setenv("ECOCASH_SANDBOX_ADAPTER", "paynow")
    _register(client, "payer@example.com")
    body = _signed_form([
        ("reference", "ECO-1"),
        ("amount", "25.00"),
        ("status", "Paid"),
    ])
    response = client.post(
        "/api/payments/callbacks/paynow",
        content=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 503
    assert _detail_code(response) == "provider_unavailable"


# ---------------------------------------------------------------------------
# Isolation, mock honesty and safe migration
# ---------------------------------------------------------------------------

def test_customer_isolation_and_no_paper_balance_movement(client, monkeypatch):
    _enable_paynow_sandbox(monkeypatch)
    _install_transport(monkeypatch)
    _register(client, "owner-a@example.com")
    first_ref = _initiated_transaction(client)
    before = client.get("/api/paper/account").json()

    # Registering another user replaces the session; the first transaction is
    # now completely invisible to this customer.
    _register(client, "owner-b@example.com")
    assert client.get(f"/api/payments/transactions/{first_ref}").status_code == 404
    assert _initiate(client, first_ref).status_code == 404
    assert _check(client, first_ref).status_code == 404
    assert client.get("/api/payments/transactions").json()["count"] == 0
    after = client.get("/api/paper/account").json()
    for key in (
        "starting_balance", "cash", "available_balance", "total_realized_pnl",
        "trades", "positions",
    ):
        assert after[key] == before[key]


def test_mock_adapter_stays_pending_and_honest(client, monkeypatch):
    monkeypatch.setenv("PAYMENTS_MODE", "sandbox")
    _register(client, "payer@example.com")
    created = _create(client)
    assert created.status_code == 201
    initiated = _initiate(client, created.json()["reference"])
    assert initiated.status_code == 200
    assert initiated.json()["initiation_status"] == "initiated"
    assert initiated.json()["checkout_url"] is None
    checked = _check(client, created.json()["reference"])
    assert checked.status_code == 200
    assert checked.json()["status"] == "pending"
    assert checked.json()["last_provider_status"] == "mock_pending"


def test_payments_routes_require_authentication(client, monkeypatch):
    _enable_paynow_sandbox(monkeypatch)
    assert client.post("/api/payments/transactions/ECO-x/initiate").status_code == 401
    assert client.post("/api/payments/transactions/ECO-x/check-status").status_code == 401


def test_v7_database_upgrades_to_v8_preserving_rows(tmp_path):
    """Legacy payment rows survive the additive provider-metadata migration."""
    db_path = tmp_path / "legacy-v7.sqlite3"
    connection = sqlite3.connect(db_path)
    with connection:
        connection.execute(
            "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO schema_meta VALUES ('schema_version', '7')")
        connection.execute(
            """
            CREATE TABLE payment_transactions (
                provider TEXT NOT NULL,
                payment_method TEXT NOT NULL DEFAULT 'ecocash',
                reference TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                currency TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                mode TEXT NOT NULL,
                client_reference TEXT,
                provider_event_id TEXT UNIQUE,
                failure_code TEXT,
                refund_status TEXT NOT NULL DEFAULT 'none',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (provider, reference),
                UNIQUE (user_id, client_reference)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE payment_events (
                id INTEGER PRIMARY KEY,
                provider TEXT NOT NULL,
                reference TEXT NOT NULL,
                event_type TEXT NOT NULL,
                from_status TEXT,
                to_status TEXT,
                actor TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT INTO payment_transactions (provider, reference, user_id, kind, "
            "amount_cents, currency, status, mode, created_at, updated_at) VALUES "
            "('ecocash', 'ECO-legacy7', 7, 'deposit', 1234, 'USD', 'successful', "
            "'sandbox', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
        )
    connection.close()

    with connect(db_path, postgres=False) as upgraded:
        version = upgraded.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()[0]
        row = upgraded.execute(
            "SELECT amount_cents, initiation_status, merchant_owner_user_id "
            "FROM payment_transactions WHERE reference = 'ECO-legacy7'"
        ).fetchone()
    assert int(version) >= 8
    assert tuple(row) == (1234, "not_initiated", None)
