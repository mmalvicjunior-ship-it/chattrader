"""Credit/debit card (Visa/Mastercard gateway) readiness tests (backend).

The card provider is a separate adapter on the shared payment ledger: in
sandbox mock mode it models an authorised gateway's hosted-checkout lifecycle
(pending -> successful/failed-declined/cancelled, refund status tracked
separately) without ever receiving or storing card details. Live mode is
recognised but never activated, and no gateway endpoint or credential is
invented. Every test uses temporary databases; no provider is contacted and
paper-trading balances are asserted untouched.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from app.auth import csrf_cookie_name, reset_auth_state
from app.main import app
from app.services.paper_storage import connect
from app.services.payment_transactions import get_payment_transaction
from app.services.provider_connections import reset_provider_connection_state
from app.services.user_services import clear_user_services

pytestmark = pytest.mark.real_auth

STRONG_SECRET = "payments-cards-test-secret-0123456789abcd"
PASSWORD = "correct-horse-battery"
CARD_CALLBACK_SECRET = "unit-test-card-callback-secret"
ECO_CALLBACK_SECRET = "unit-test-eco-callback-secret"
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


def _register(client: TestClient, email: str = "cardpayer@example.com") -> TestClient:
    response = client.post(
        "/api/auth/register", json={"email": email, "password": PASSWORD}
    )
    assert response.status_code == 201, response.text
    return client


def _csrf(client: TestClient) -> dict[str, str]:
    token = client.cookies.get(csrf_cookie_name())
    return {"X-CSRF-Token": token} if token else {}


@pytest.fixture
def signed_in(client):
    return _register(client)


def _enable_card_sandbox(monkeypatch, *, callback_secret: str | None = CARD_CALLBACK_SECRET):
    monkeypatch.setenv("CARD_GATEWAY_MODE", "sandbox")
    monkeypatch.setenv("CARD_GATEWAY_BASE_URL", "https://sandbox.invalid/cards")
    monkeypatch.setenv("CARD_GATEWAY_MERCHANT_ID", "test-card-merchant")
    if callback_secret is None:
        monkeypatch.delenv("CARD_GATEWAY_CALLBACK_SECRET", raising=False)
    else:
        monkeypatch.setenv("CARD_GATEWAY_CALLBACK_SECRET", callback_secret)


def _enable_eco_sandbox(monkeypatch):
    monkeypatch.setenv("PAYMENTS_MODE", "sandbox")
    monkeypatch.setenv("ECOCASH_BASE_URL", "https://sandbox.invalid/ecocash")
    monkeypatch.setenv("ECOCASH_MERCHANT_ID", "test-eco-merchant")
    monkeypatch.setenv("ECOCASH_CALLBACK_SECRET", ECO_CALLBACK_SECRET)


def _create_card(client: TestClient, **overrides):
    body = {
        "payment_method": "card",
        "kind": "deposit",
        "amount_cents": 4200,
        "currency": "USD",
    }
    body.update(overrides)
    return client.post("/api/payments/transactions", json=body, headers=_csrf(client))


def _sign(body: bytes, secret: str, timestamp: int) -> str:
    digest = hmac.new(
        secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + body, hashlib.sha256
    ).hexdigest()
    return f"sha256={digest}"


def _card_callback(client: TestClient, reference: str, status: str, *, event_id="card-evt-1",
                   secret=CARD_CALLBACK_SECRET, timestamp=None, amount_cents=None, sign=True):
    payload = {"reference": reference, "status": status, "provider_event_id": event_id}
    if amount_cents is not None:
        payload["amount_cents"] = amount_cents
    raw = json.dumps(payload).encode("utf-8")
    stamp = int(time.time()) if timestamp is None else timestamp
    signature = _sign(raw, secret, stamp) if sign else "0" * 64
    return client.post(
        "/api/payments/callbacks/card",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Payment-Timestamp": str(stamp),
            "X-Payment-Signature": signature,
        },
    )


def _detail_code(response) -> str | None:
    detail = response.json().get("detail")
    return detail.get("code") if isinstance(detail, dict) else None


def _all_keys(node):
    if isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _all_keys(value)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _all_keys(item)


def _confirm(client: TestClient, reference: str, outcome: str):
    return client.post(
        f"/api/payments/transactions/{reference}/mock-confirm",
        json={"outcome": outcome},
        headers=_csrf(client),
    )


# ---------------------------------------------------------------------------
# Availability / configuration
# ---------------------------------------------------------------------------

def test_card_capabilities_unavailable_by_default(signed_in):
    payload = signed_in.get("/api/payments/capabilities").json()
    by_id = {item["id"]: item for item in payload["providers"]}
    assert "ecocash" in by_id and "card_gateway" in by_id
    card = by_id["card_gateway"]
    assert card["name"] == "Credit / debit card"
    assert card["payment_method"] == "card"
    assert card["checkout_flow"] == "hosted_checkout"
    assert card["refunds_tracked"] is True
    assert card["status"] == "coming_soon"
    assert card["mode"] == "unavailable"
    assert card["configured"] is False
    assert card["sandbox_enabled"] is False
    assert card["deposits_enabled"] is False
    assert card["withdrawals_enabled"] is False
    assert card["credential_collection"] == "none"
    assert card["live_processing_enabled"] is False
    assert payload["card_mode"] == "unavailable"
    assert payload["live_processing_enabled"] is False
    for key in _all_keys(payload):
        for fragment in FORBIDDEN_KEY_FRAGMENTS:
            assert fragment not in key.lower(), key


def test_card_writes_require_csrf(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    # Signed-in client without CSRF header cannot create.
    response = signed_in.post(
        "/api/payments/transactions",
        json={"payment_method": "card", "kind": "deposit", "amount_cents": 100, "currency": "USD"},
    )
    assert response.status_code == 403


def test_card_create_requires_authentication(client, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    response = client.post(
        "/api/payments/transactions",
        json={"payment_method": "card", "kind": "deposit", "amount_cents": 100, "currency": "USD"},
    )
    assert response.status_code == 401


def test_card_provider_unavailable_by_default(signed_in):
    response = _create_card(signed_in)
    assert response.status_code == 503
    assert _detail_code(response) == "provider_unavailable"
    assert signed_in.get("/api/payments/transactions").json()["count"] == 0


def test_card_live_without_config_fails_closed(signed_in, monkeypatch):
    monkeypatch.setenv("CARD_GATEWAY_MODE", "live")
    response = _create_card(signed_in)
    assert response.status_code == 503
    assert _detail_code(response) == "provider_not_configured"
    payload = signed_in.get("/api/payments/capabilities").json()
    card = next(p for p in payload["providers"] if p["id"] == "card_gateway")
    assert card["status"] == "unavailable"
    assert card["live_processing_enabled"] is False


def test_card_live_never_activated_even_when_configured(signed_in, monkeypatch):
    monkeypatch.setenv("CARD_GATEWAY_MODE", "live")
    monkeypatch.setenv("CARD_GATEWAY_BASE_URL", "https://gateway.invalid/cards")
    monkeypatch.setenv("CARD_GATEWAY_MERCHANT_ID", "live-card-merchant")
    monkeypatch.setenv("CARD_GATEWAY_CALLBACK_SECRET", CARD_CALLBACK_SECRET)
    response = _create_card(signed_in)
    assert response.status_code == 503
    assert _detail_code(response) == "provider_unavailable"
    assert signed_in.get("/api/payments/transactions").json()["count"] == 0


# ---------------------------------------------------------------------------
# Sandbox hosted-checkout lifecycle
# ---------------------------------------------------------------------------

def test_sandbox_card_checkout_creates_pending(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    created = _create_card(signed_in, client_reference="checkout-1")
    assert created.status_code == 201, created.text
    txn = created.json()
    assert txn["provider"] == "card_gateway"
    assert txn["payment_method"] == "card"
    assert txn["reference"].startswith("CRD-")
    assert txn["status"] == "pending"
    assert txn["refund_status"] == "none"
    assert txn["mode"] == "sandbox"
    assert txn["amount_cents"] == 4200


def test_card_validation_and_sensitive_fields_rejected(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    for body in (
        {"payment_method": "card", "kind": "withdrawal", "amount_cents": 100, "currency": "USD"},
        {"payment_method": "card", "kind": "deposit", "amount_cents": 100},
        {"payment_method": "card", "kind": "deposit", "amount_cents": 100, "currency": "US"},
        {"payment_method": "card", "kind": "deposit", "amount_cents": 0, "currency": "USD"},
        {"payment_method": "paypal", "kind": "deposit", "amount_cents": 100, "currency": "USD"},
        {"payment_method": "card", "provider_id": "ecocash", "kind": "deposit",
         "amount_cents": 100, "currency": "USD"},
        # Cardholder data is never accepted by Chattrader — gateway-hosted only.
        {"payment_method": "card", "kind": "deposit", "amount_cents": 100,
         "currency": "USD", "card_number": "4111111111111111"},
        {"payment_method": "card", "kind": "deposit", "amount_cents": 100,
         "currency": "USD", "cvv": "123"},
        {"payment_method": "card", "kind": "deposit", "amount_cents": 100,
         "currency": "USD", "expiry": "12/30"},
    ):
        response = signed_in.post(
            "/api/payments/transactions", json=body, headers=_csrf(signed_in)
        )
        assert response.status_code == 422, body
    assert signed_in.get("/api/payments/transactions").json()["count"] == 0


def test_sandbox_card_success_and_idempotent_replay(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    txn = _create_card(signed_in).json()
    confirmed = _confirm(signed_in, txn["reference"], "successful")
    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "successful"
    replay = _confirm(signed_in, txn["reference"], "successful")
    assert replay.status_code == 200
    assert replay.json()["status"] == "successful"


def test_sandbox_card_declined_records_failure(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    txn = _create_card(signed_in).json()
    declined = _confirm(signed_in, txn["reference"], "declined")
    assert declined.status_code == 200
    body = declined.json()
    assert body["status"] == "failed"
    assert body["failure_code"] == "card_declined"


def test_sandbox_card_cancelled_outcome(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    txn = _create_card(signed_in).json()
    cancelled = _confirm(signed_in, txn["reference"], "cancelled")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"


def test_card_invalid_transitions_rejected(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    txn = _create_card(signed_in).json()
    assert _confirm(signed_in, txn["reference"], "successful").status_code == 200
    conflict = _confirm(signed_in, txn["reference"], "declined")
    assert conflict.status_code == 409
    assert _detail_code(conflict) == "invalid_transition"
    cancel = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/cancel", headers=_csrf(signed_in)
    )
    assert cancel.status_code == 409


def test_card_duplicate_client_reference(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    _enable_eco_sandbox(monkeypatch)
    first = _create_card(signed_in, client_reference="dup-card-1")
    second = _create_card(signed_in, client_reference="dup-card-1")
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["reference"] == second.json()["reference"]

    conflict = _create_card(signed_in, client_reference="dup-card-1", amount_cents=1)
    assert conflict.status_code == 409
    assert _detail_code(conflict) == "duplicate_reference_conflict"

    # The same client reference cannot be reused for the other method either.
    cross = signed_in.post(
        "/api/payments/transactions",
        json={
            "payment_method": "ecocash", "kind": "deposit", "amount_cents": 4200,
            "currency": "USD", "client_reference": "dup-card-1",
        },
        headers=_csrf(signed_in),
    )
    assert cross.status_code == 409


def test_card_cancel_pending(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    txn = _create_card(signed_in).json()
    cancelled = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/cancel", headers=_csrf(signed_in)
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["payment_method"] == "card"


# ---------------------------------------------------------------------------
# Card callbacks
# ---------------------------------------------------------------------------

def test_card_callback_valid_and_replay_idempotent(signed_in, monkeypatch, paper_db):
    _enable_card_sandbox(monkeypatch)
    txn = _create_card(signed_in).json()
    signed_in.cookies.clear()  # webhook needs no session

    response = _card_callback(signed_in, txn["reference"], "successful", event_id="card-evt-42")
    assert response.status_code == 200, response.text
    assert response.json()["transaction"]["status"] == "successful"
    assert response.json()["transaction"]["payment_method"] == "card"

    replay = _card_callback(signed_in, txn["reference"], "successful", event_id="card-evt-42")
    assert replay.status_code == 200

    connection = sqlite3.connect(paper_db)
    try:
        applied = connection.execute(
            "SELECT COUNT(*) FROM payment_events WHERE reference = ? "
            "AND event_type = 'provider_callback_applied'",
            (txn["reference"],),
        ).fetchone()[0]
        provider = connection.execute(
            "SELECT provider FROM payment_events WHERE reference = ? LIMIT 1",
            (txn["reference"],),
        ).fetchone()[0]
    finally:
        connection.close()
    assert applied == 1
    assert provider == "card_gateway"


def test_card_callback_declined_maps_to_failed(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    txn = _create_card(signed_in).json()
    response = _card_callback(signed_in, txn["reference"], "declined", event_id="card-evt-d")
    assert response.status_code == 200
    body = response.json()["transaction"]
    assert body["status"] == "failed"
    assert body["failure_code"] == "card_declined"


def test_card_callback_bad_signature_stale_and_amount(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    txn = _create_card(signed_in).json()

    bad = _card_callback(signed_in, txn["reference"], "successful", sign=False)
    assert bad.status_code == 401
    assert _detail_code(bad) == "invalid_callback_signature"

    stale = _card_callback(
        signed_in, txn["reference"], "successful", timestamp=int(time.time()) - 3600
    )
    assert stale.status_code == 401

    mismatch = _card_callback(
        signed_in, txn["reference"], "successful", event_id="card-evt-m", amount_cents=1
    )
    assert mismatch.status_code == 422

    current = signed_in.get(f"/api/payments/transactions/{txn['reference']}").json()
    assert current["status"] == "pending"


def test_card_callback_without_secret_fails_closed(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch, callback_secret=None)
    txn = _create_card(signed_in).json()
    response = _card_callback(signed_in, txn["reference"], "successful")
    assert response.status_code == 503
    assert _detail_code(response) == "provider_not_configured"
    current = signed_in.get(f"/api/payments/transactions/{txn['reference']}").json()
    assert current["status"] == "pending"


def test_card_callback_rejects_ecocash_reference(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    _enable_eco_sandbox(monkeypatch)
    eco = signed_in.post(
        "/api/payments/transactions",
        json={"payment_method": "ecocash", "kind": "deposit", "amount_cents": 500, "currency": "USD"},
        headers=_csrf(signed_in),
    ).json()
    response = _card_callback(signed_in, eco["reference"], "successful", event_id="card-evt-x")
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# Refunds (status tracked separately from payment status)
# ---------------------------------------------------------------------------

def test_card_refund_lifecycle(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    txn = _create_card(signed_in).json()
    assert _confirm(signed_in, txn["reference"], "successful").status_code == 200

    requested = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/refund-request",
        headers=_csrf(signed_in),
    )
    assert requested.status_code == 200
    body = requested.json()
    assert body["status"] == "successful"  # payment status unchanged
    assert body["refund_status"] == "pending"

    replay = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/refund-request",
        headers=_csrf(signed_in),
    )
    assert replay.status_code == 200
    assert replay.json()["refund_status"] == "pending"

    confirmed = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/mock-confirm-refund",
        json={"outcome": "successful"},
        headers=_csrf(signed_in),
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["refund_status"] == "successful"
    assert confirmed.json()["status"] == "successful"


def test_card_refund_failure_and_retry(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    txn = _create_card(signed_in).json()
    assert _confirm(signed_in, txn["reference"], "successful").status_code == 200
    signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/refund-request",
        headers=_csrf(signed_in),
    )
    failed = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/mock-confirm-refund",
        json={"outcome": "failed"},
        headers=_csrf(signed_in),
    )
    assert failed.status_code == 200
    assert failed.json()["refund_status"] == "failed"

    again = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/refund-request",
        headers=_csrf(signed_in),
    )
    assert again.status_code == 200
    assert again.json()["refund_status"] == "pending"


def test_card_refund_rejections(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    _enable_eco_sandbox(monkeypatch)

    pending = _create_card(signed_in, client_reference="refund-pending").json()
    refusal = signed_in.post(
        f"/api/payments/transactions/{pending['reference']}/refund-request",
        headers=_csrf(signed_in),
    )
    assert refusal.status_code == 409

    eco = signed_in.post(
        "/api/payments/transactions",
        json={"payment_method": "ecocash", "kind": "deposit", "amount_cents": 500, "currency": "USD"},
        headers=_csrf(signed_in),
    ).json()
    assert _confirm(signed_in, eco["reference"], "successful").status_code == 200
    eco_refund = signed_in.post(
        f"/api/payments/transactions/{eco['reference']}/refund-request",
        headers=_csrf(signed_in),
    )
    assert eco_refund.status_code == 409
    assert _detail_code(eco_refund) == "refund_not_supported"

    bad_outcome = signed_in.post(
        f"/api/payments/transactions/{pending['reference']}/mock-confirm-refund",
        json={"outcome": "pending"},
        headers=_csrf(signed_in),
    )
    assert bad_outcome.status_code == 422


def test_card_refund_confirm_requires_sandbox(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    txn = _create_card(signed_in).json()
    assert _confirm(signed_in, txn["reference"], "successful").status_code == 200
    signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/refund-request",
        headers=_csrf(signed_in),
    )
    monkeypatch.delenv("CARD_GATEWAY_MODE", raising=False)
    response = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/mock-confirm-refund",
        json={"outcome": "successful"},
        headers=_csrf(signed_in),
    )
    assert response.status_code == 503


# ---------------------------------------------------------------------------
# Shared ledger: history, ownership, persistence, balance preservation
# ---------------------------------------------------------------------------

def test_shared_history_and_method_filter(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    _enable_eco_sandbox(monkeypatch)
    card_txn = _create_card(signed_in).json()
    eco_txn = signed_in.post(
        "/api/payments/transactions",
        json={"payment_method": "ecocash", "kind": "deposit", "amount_cents": 700, "currency": "USD"},
        headers=_csrf(signed_in),
    ).json()

    everything = signed_in.get("/api/payments/transactions").json()["transactions"]
    assert {t["payment_method"] for t in everything} == {"card", "ecocash"}
    assert {t["reference"] for t in everything} == {card_txn["reference"], eco_txn["reference"]}

    cards_only = signed_in.get("/api/payments/transactions?payment_method=card").json()
    assert [t["reference"] for t in cards_only["transactions"]] == [card_txn["reference"]]

    bad_filter = signed_in.get("/api/payments/transactions?payment_method=paypal")
    assert bad_filter.status_code == 422


def test_card_transactions_are_owner_scoped(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    txn = _create_card(signed_in).json()
    with TestClient(app) as other:
        _register(other, "other-card@example.com")
        assert other.get(f"/api/payments/transactions/{txn['reference']}").status_code == 404
        assert other.get("/api/payments/transactions").json()["count"] == 0
        forged = other.post(
            f"/api/payments/transactions/{txn['reference']}/refund-request",
            headers=_csrf(other),
        )
        assert forged.status_code == 404


def test_card_persistence_audit_and_no_secret_leakage(signed_in, monkeypatch, paper_db):
    _enable_card_sandbox(monkeypatch)
    txn = _create_card(signed_in, client_reference="card-persist").json()
    assert _confirm(signed_in, txn["reference"], "successful").status_code == 200
    signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/refund-request",
        headers=_csrf(signed_in),
    )

    signed_in.post("/api/auth/logout")
    login = signed_in.post(
        "/api/auth/login", json={"email": "cardpayer@example.com", "password": PASSWORD}
    )
    assert login.status_code == 200, login.text
    listed = signed_in.get("/api/payments/transactions?payment_method=card").json()
    assert listed["transactions"][0]["refund_status"] == "pending"

    connection = sqlite3.connect(paper_db)
    try:
        events = connection.execute(
            "SELECT provider, event_type, actor FROM payment_events "
            "WHERE reference = ? ORDER BY id",
            (txn["reference"],),
        ).fetchall()
        dump = str(connection.execute("SELECT * FROM payment_events").fetchall())
        dump += str(connection.execute("SELECT * FROM payment_transactions").fetchall())
    finally:
        connection.close()
    assert events == [
        ("card_gateway", "created", "user"),
        ("card_gateway", "sandbox_confirmed", "sandbox_mock"),
        ("card_gateway", "refund_requested", "user"),
    ]
    assert CARD_CALLBACK_SECRET not in dump
    assert "test-card-merchant" not in dump


def test_card_flow_never_moves_paper_balance(signed_in, monkeypatch):
    _enable_card_sandbox(monkeypatch)
    before = signed_in.get("/api/paper/account").json()

    txn = _create_card(signed_in, amount_cents=9900).json()
    assert _card_callback(signed_in, txn["reference"], "successful", event_id="card-bal").status_code == 200
    signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/refund-request",
        headers=_csrf(signed_in),
    )

    after = signed_in.get("/api/paper/account").json()
    assert after["cash"] == before["cash"]
    assert after["available_balance"] == before["available_balance"]
    assert after["total_realized_pnl"] == before["total_realized_pnl"]
    assert after["trades"] == before["trades"]
    assert after["positions"] == before["positions"]


def test_v6_database_upgrades_preserving_rows(tmp_path):
    """A pre-existing v6 payment ledger gains method/refund/provider columns safely."""
    db_path = tmp_path / "legacy-v6.sqlite3"
    connection = sqlite3.connect(db_path)
    with connection:
        connection.execute(
            "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO schema_meta VALUES ('schema_version', '6')")
        connection.execute(
            """
            CREATE TABLE payment_transactions (
                provider TEXT NOT NULL,
                reference TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('deposit', 'withdrawal')),
                amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
                currency TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL CHECK (status IN ('pending', 'successful', 'failed', 'cancelled')),
                mode TEXT NOT NULL CHECK (mode IN ('sandbox', 'live')),
                client_reference TEXT,
                provider_event_id TEXT UNIQUE,
                failure_code TEXT,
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
            "INSERT INTO payment_transactions VALUES "
            "('ecocash', 'ECO-legacy1', 7, 'deposit', 1234, 'USD', 'successful', "
            "'sandbox', NULL, NULL, NULL, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
        )
    connection.close()

    with connect(db_path, postgres=False) as upgraded:
        version = upgraded.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()[0]
        row = upgraded.execute(
            "SELECT payment_method, refund_status, amount_cents FROM payment_transactions "
            "WHERE reference = 'ECO-legacy1'"
        ).fetchone()
    assert int(version) >= 8
    assert tuple(row) == ("ecocash", "none", 1234)

    fetched = get_payment_transaction(
        user_id=7, reference="ECO-legacy1", db_path=db_path, postgres=False
    )
    assert fetched["payment_method"] == "ecocash"
    assert fetched["refund_status"] == "none"
