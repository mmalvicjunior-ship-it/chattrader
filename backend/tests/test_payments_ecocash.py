"""EcoCash integration-readiness tests (backend).

Covers the payment transaction ledger in sandbox/unavailable mode only:
provider unavailable by default, live mode recognised but never activated,
missing configuration failing closed, sandbox create/confirm/cancel,
idempotent client references, enforced status transitions, owner scoping,
HMAC-verified callbacks (bad signature, stale timestamp, replay, conflict),
audit events without secrets, and paper-balance preservation. Every test
runs against temporary databases; no real provider is ever contacted and no
production/local data is touched.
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
from app.services.payment_transactions import verify_callback_signature
from app.services.provider_connections import reset_provider_connection_state
from app.services.user_services import clear_user_services

pytestmark = pytest.mark.real_auth

STRONG_SECRET = "payments-ecocash-test-secret-0123456789ab"
PASSWORD = "correct-horse-battery"
CALLBACK_SECRET = "unit-test-callback-secret-do-not-leak"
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


def _register(client: TestClient, email: str = "payer@example.com") -> TestClient:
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


def _enable_sandbox(monkeypatch, *, callback_secret: str | None = CALLBACK_SECRET):
    monkeypatch.setenv("PAYMENTS_MODE", "sandbox")
    monkeypatch.setenv("ECOCASH_BASE_URL", "https://sandbox.invalid/ecocash")
    monkeypatch.setenv("ECOCASH_MERCHANT_ID", "test-merchant-001")
    if callback_secret is None:
        monkeypatch.delenv("ECOCASH_CALLBACK_SECRET", raising=False)
    else:
        monkeypatch.setenv("ECOCASH_CALLBACK_SECRET", callback_secret)


def _create(client: TestClient, **overrides):
    body = {"kind": "deposit", "amount_cents": 2500, "currency": "USD"}
    body.update(overrides)
    return client.post("/api/payments/transactions", json=body, headers=_csrf(client))


def _sign(body: bytes, secret: str, timestamp: int) -> str:
    digest = hmac.new(
        secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + body, hashlib.sha256
    ).hexdigest()
    return f"sha256={digest}"


def _callback(client: TestClient, reference: str, status: str, *, event_id="evt-1",
              secret=CALLBACK_SECRET, timestamp=None, amount_cents=None, sign=True):
    payload = {"reference": reference, "status": status, "provider_event_id": event_id}
    if amount_cents is not None:
        payload["amount_cents"] = amount_cents
    raw = json.dumps(payload).encode("utf-8")
    stamp = int(time.time()) if timestamp is None else timestamp
    signature = _sign(raw, secret, stamp) if sign else "0" * 64
    return client.post(
        "/api/payments/callbacks/ecocash",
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


# ---------------------------------------------------------------------------
# Authentication / availability
# ---------------------------------------------------------------------------

def test_payment_transaction_routes_require_authentication(client):
    assert client.get("/api/payments/transactions").status_code == 401
    assert client.get("/api/payments/transactions/ECO-x").status_code == 401
    assert client.post(
        "/api/payments/transactions", json={"kind": "deposit", "amount_cents": 100}
    ).status_code == 401


def test_provider_unavailable_by_default(signed_in, monkeypatch):
    response = _create(signed_in)
    assert response.status_code == 503
    assert _detail_code(response) == "provider_unavailable"

    payload = signed_in.get("/api/payments/capabilities").json()
    ecocash = next(p for p in payload["providers"] if p["id"] == "ecocash")
    assert ecocash["status"] == "coming_soon"
    assert ecocash["mode"] == "unavailable"
    assert ecocash["configured"] is False
    assert ecocash["sandbox_enabled"] is False
    assert ecocash["live_processing_enabled"] is False
    assert payload["live_processing_enabled"] is False


def test_live_mode_without_config_fails_closed(signed_in, monkeypatch):
    monkeypatch.setenv("PAYMENTS_MODE", "live")
    response = _create(signed_in)
    assert response.status_code == 503
    assert _detail_code(response) == "provider_not_configured"

    payload = signed_in.get("/api/payments/capabilities").json()
    ecocash = next(p for p in payload["providers"] if p["id"] == "ecocash")
    assert ecocash["status"] == "unavailable"
    assert ecocash["live_processing_enabled"] is False


def test_live_mode_is_never_activated_even_when_configured(signed_in, monkeypatch):
    monkeypatch.setenv("PAYMENTS_MODE", "live")
    monkeypatch.setenv("ECOCASH_BASE_URL", "https://provider.invalid/ecocash")
    monkeypatch.setenv("ECOCASH_MERCHANT_ID", "live-merchant")
    monkeypatch.setenv("ECOCASH_CALLBACK_SECRET", CALLBACK_SECRET)
    response = _create(signed_in)
    assert response.status_code == 503
    assert _detail_code(response) == "provider_unavailable"
    # Nothing was recorded: live processing stayed inert.
    assert signed_in.get("/api/payments/transactions").json()["count"] == 0


def test_sandbox_capabilities_report_mock_only(signed_in, monkeypatch):
    _enable_sandbox(monkeypatch)
    payload = signed_in.get("/api/payments/capabilities").json()
    ecocash = next(p for p in payload["providers"] if p["id"] == "ecocash")
    assert ecocash["status"] == "sandbox"
    assert ecocash["mode"] == "sandbox"
    assert ecocash["configured"] is True
    assert ecocash["sandbox_enabled"] is True
    assert ecocash["live_processing_enabled"] is False
    assert ecocash["deposits_enabled"] is False
    assert ecocash["withdrawals_enabled"] is False
    for key in ecocash:
        for fragment in FORBIDDEN_KEY_FRAGMENTS:
            assert fragment not in key.lower(), key


def test_writes_require_csrf(signed_in, monkeypatch):
    _enable_sandbox(monkeypatch)
    response = signed_in.post(
        "/api/payments/transactions",
        json={"kind": "deposit", "amount_cents": 100},
    )
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Sandbox lifecycle
# ---------------------------------------------------------------------------

def test_sandbox_create_confirm_success(signed_in, monkeypatch):
    _enable_sandbox(monkeypatch)
    created = _create(signed_in, client_reference="order-1")
    assert created.status_code == 201, created.text
    txn = created.json()
    assert txn["status"] == "pending"
    assert txn["mode"] == "sandbox"
    assert txn["provider"] == "ecocash"
    assert txn["reference"].startswith("ECO-")
    assert txn["amount_cents"] == 2500

    confirmed = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/mock-confirm",
        json={"outcome": "successful"},
        headers=_csrf(signed_in),
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "successful"

    # Idempotent replay of the same outcome stays successful.
    replay = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/mock-confirm",
        json={"outcome": "successful"},
        headers=_csrf(signed_in),
    )
    assert replay.status_code == 200
    assert replay.json()["status"] == "successful"


def test_sandbox_confirm_failed_records_failure_code(signed_in, monkeypatch):
    _enable_sandbox(monkeypatch)
    txn = _create(signed_in).json()
    confirmed = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/mock-confirm",
        json={"outcome": "failed"},
        headers=_csrf(signed_in),
    )
    assert confirmed.status_code == 200
    body = confirmed.json()
    assert body["status"] == "failed"
    assert body["failure_code"] == "sandbox_failed"


def test_cancel_pending_and_idempotent(signed_in, monkeypatch):
    _enable_sandbox(monkeypatch)
    txn = _create(signed_in).json()
    cancelled = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/cancel",
        headers=_csrf(signed_in),
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    again = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/cancel",
        headers=_csrf(signed_in),
    )
    assert again.status_code == 200
    assert again.json()["status"] == "cancelled"


def test_invalid_transitions_are_rejected(signed_in, monkeypatch):
    _enable_sandbox(monkeypatch)
    txn = _create(signed_in).json()
    signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/mock-confirm",
        json={"outcome": "successful"},
        headers=_csrf(signed_in),
    )
    # Terminal state is immutable: opposite outcome and cancel both conflict.
    conflict = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/mock-confirm",
        json={"outcome": "failed"},
        headers=_csrf(signed_in),
    )
    assert conflict.status_code == 409
    assert _detail_code(conflict) == "invalid_transition"
    cancel = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/cancel",
        headers=_csrf(signed_in),
    )
    assert cancel.status_code == 409

    other = _create(signed_in, client_reference="to-cancel").json()
    signed_in.post(
        f"/api/payments/transactions/{other['reference']}/cancel",
        headers=_csrf(signed_in),
    )
    late_confirm = signed_in.post(
        f"/api/payments/transactions/{other['reference']}/mock-confirm",
        json={"outcome": "successful"},
        headers=_csrf(signed_in),
    )
    assert late_confirm.status_code == 409

    # A non-terminal outcome value is a validation error, not a transition.
    third = _create(signed_in, client_reference="third").json()
    bad = signed_in.post(
        f"/api/payments/transactions/{third['reference']}/mock-confirm",
        json={"outcome": "pending"},
        headers=_csrf(signed_in),
    )
    assert bad.status_code == 422


def test_mock_confirm_requires_sandbox_mode(signed_in, monkeypatch):
    _enable_sandbox(monkeypatch)
    txn = _create(signed_in).json()
    monkeypatch.delenv("PAYMENTS_MODE", raising=False)
    response = signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/mock-confirm",
        json={"outcome": "successful"},
        headers=_csrf(signed_in),
    )
    assert response.status_code == 503
    assert _detail_code(response) == "provider_unavailable"


def test_duplicate_client_reference_is_idempotent(signed_in, monkeypatch):
    _enable_sandbox(monkeypatch)
    first = _create(signed_in, client_reference="dup-1")
    second = _create(signed_in, client_reference="dup-1")
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["reference"] == second.json()["reference"]
    assert signed_in.get("/api/payments/transactions").json()["count"] == 1

    conflict = _create(signed_in, client_reference="dup-1", amount_cents=9999)
    assert conflict.status_code == 409
    assert _detail_code(conflict) == "duplicate_reference_conflict"
    assert signed_in.get("/api/payments/transactions").json()["count"] == 1


def test_create_validation_rejects_bad_and_credential_fields(signed_in, monkeypatch):
    _enable_sandbox(monkeypatch)
    for body in (
        {"kind": "transfer", "amount_cents": 100},
        {"kind": "deposit", "amount_cents": 0},
        {"kind": "deposit", "amount_cents": -5},
        {"kind": "deposit", "amount_cents": True},
        {"kind": "deposit", "amount_cents": 10.5},
        {"kind": "deposit"},
        {"amount_cents": 100},
        {"kind": "deposit", "amount_cents": 100, "currency": "US"},
        # Credential-shaped and server-owned fields are never accepted.
        {"kind": "deposit", "amount_cents": 100, "pin": "1234"},
        {"kind": "deposit", "amount_cents": 100, "password": "hunter2"},
        {"kind": "deposit", "amount_cents": 100, "otp": "999999"},
        {"kind": "deposit", "amount_cents": 100, "reference": "ECO-forged"},
        {"kind": "deposit", "amount_cents": 100, "status": "successful"},
    ):
        response = signed_in.post(
            "/api/payments/transactions", json=body, headers=_csrf(signed_in)
        )
        assert response.status_code == 422, body
    assert signed_in.get("/api/payments/transactions").json()["count"] == 0


def test_transactions_are_owner_scoped(signed_in, monkeypatch):
    _enable_sandbox(monkeypatch)
    txn = _create(signed_in).json()

    with TestClient(app) as other:
        _register(other, "other@example.com")
        assert other.get(
            f"/api/payments/transactions/{txn['reference']}"
        ).status_code == 404
        assert other.get("/api/payments/transactions").json()["count"] == 0
        forged = other.post(
            f"/api/payments/transactions/{txn['reference']}/cancel",
            headers=_csrf(other),
        )
        assert forged.status_code == 404

    # The owner still sees the untouched pending transaction.
    fetched = signed_in.get(f"/api/payments/transactions/{txn['reference']}")
    assert fetched.status_code == 200
    assert fetched.json()["status"] == "pending"


def test_persistence_and_audit_trail(signed_in, monkeypatch, paper_db):
    _enable_sandbox(monkeypatch)
    txn = _create(signed_in, client_reference="persist-1").json()
    signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/mock-confirm",
        json={"outcome": "successful"},
        headers=_csrf(signed_in),
    )

    # Survives a fresh login session (data is in the database, not memory).
    signed_in.post("/api/auth/logout")
    _login = signed_in.post(
        "/api/auth/login", json={"email": "payer@example.com", "password": PASSWORD}
    )
    assert _login.status_code == 200, _login.text
    listed = signed_in.get("/api/payments/transactions").json()
    assert [t["reference"] for t in listed["transactions"]] == [txn["reference"]]
    assert listed["transactions"][0]["status"] == "successful"

    connection = sqlite3.connect(paper_db)
    try:
        events = connection.execute(
            "SELECT event_type, from_status, to_status, actor FROM payment_events "
            "WHERE reference = ? ORDER BY id",
            (txn["reference"],),
        ).fetchall()
        dump = str(connection.execute("SELECT * FROM payment_events").fetchall())
        dump += str(connection.execute("SELECT * FROM payment_transactions").fetchall())
    finally:
        connection.close()
    assert events == [
        ("created", None, "pending", "user"),
        ("sandbox_confirmed", "pending", "successful", "sandbox_mock"),
    ]
    # Audit rows never contain the callback secret or configured values.
    assert CALLBACK_SECRET not in dump
    assert "test-merchant-001" not in dump


def test_paper_balance_is_never_moved(signed_in, monkeypatch):
    _enable_sandbox(monkeypatch)
    before = signed_in.get("/api/paper/account").json()

    txn = _create(signed_in, amount_cents=5000).json()
    signed_in.post(
        f"/api/payments/transactions/{txn['reference']}/mock-confirm",
        json={"outcome": "successful"},
        headers=_csrf(signed_in),
    )
    callback_txn = _create(signed_in, client_reference="cb-balance").json()
    assert _callback(signed_in, callback_txn["reference"], "successful").status_code == 200

    after = signed_in.get("/api/paper/account").json()
    assert after["cash"] == before["cash"]
    assert after["available_balance"] == before["available_balance"]
    assert after["total_realized_pnl"] == before["total_realized_pnl"]
    assert after["trades"] == before["trades"]
    assert after["positions"] == before["positions"]


# ---------------------------------------------------------------------------
# Callback verification
# ---------------------------------------------------------------------------

def test_callback_without_secret_fails_closed(signed_in, monkeypatch):
    _enable_sandbox(monkeypatch, callback_secret=None)
    txn = _create(signed_in).json()
    response = _callback(signed_in, txn["reference"], "successful")
    assert response.status_code == 503
    assert _detail_code(response) == "provider_not_configured"
    # Nothing changed.
    current = signed_in.get(f"/api/payments/transactions/{txn['reference']}").json()
    assert current["status"] == "pending"


def test_callback_valid_signature_applies_and_replays_idempotently(signed_in, monkeypatch, paper_db):
    _enable_sandbox(monkeypatch)
    txn = _create(signed_in).json()
    signed_in.cookies.clear()  # the webhook needs no session at all

    response = _callback(signed_in, txn["reference"], "successful", event_id="evt-42")
    assert response.status_code == 200, response.text
    assert response.json()["transaction"]["status"] == "successful"

    replay = _callback(signed_in, txn["reference"], "successful", event_id="evt-42")
    assert replay.status_code == 200
    assert replay.json()["transaction"]["status"] == "successful"

    connection = sqlite3.connect(paper_db)
    try:
        applied = connection.execute(
            "SELECT COUNT(*) FROM payment_events WHERE reference = ? "
            "AND event_type = 'provider_callback_applied'",
            (txn["reference"],),
        ).fetchone()[0]
    finally:
        connection.close()
    assert applied == 1  # replay did not double-apply


def test_callback_conflicting_terminal_state_rejected(signed_in, monkeypatch):
    _enable_sandbox(monkeypatch)
    txn = _create(signed_in).json()
    assert _callback(signed_in, txn["reference"], "successful", event_id="evt-a").status_code == 200
    conflict = _callback(signed_in, txn["reference"], "failed", event_id="evt-b")
    assert conflict.status_code == 409
    assert _detail_code(conflict) == "invalid_transition"


def test_callback_bad_signature_stale_and_tampered_rejected(signed_in, monkeypatch):
    _enable_sandbox(monkeypatch)
    txn = _create(signed_in).json()

    bad = _callback(signed_in, txn["reference"], "successful", sign=False)
    assert bad.status_code == 401
    assert _detail_code(bad) == "invalid_callback_signature"

    stale = _callback(
        signed_in, txn["reference"], "successful", timestamp=int(time.time()) - 3600
    )
    assert stale.status_code == 401

    wrong_secret = _callback(
        signed_in, txn["reference"], "successful", secret="attacker-guess"
    )
    assert wrong_secret.status_code == 401

    current = signed_in.get(f"/api/payments/transactions/{txn['reference']}").json()
    assert current["status"] == "pending"


def test_callback_amount_mismatch_and_unknown_reference(signed_in, monkeypatch):
    _enable_sandbox(monkeypatch)
    txn = _create(signed_in, amount_cents=2500).json()
    mismatch = _callback(
        signed_in, txn["reference"], "successful", event_id="evt-m", amount_cents=1
    )
    assert mismatch.status_code == 422
    unknown = _callback(signed_in, "ECO-does-not-exist", "successful", event_id="evt-u")
    assert unknown.status_code == 404


def test_callback_signature_helper():
    body = b'{"reference":"ECO-1"}'
    stamp = 1_700_000_000
    signature = _sign(body, CALLBACK_SECRET, stamp)
    assert verify_callback_signature(body, stamp, signature, CALLBACK_SECRET, now_epoch=stamp)
    assert verify_callback_signature(
        body, str(stamp), signature.removeprefix("sha256="), CALLBACK_SECRET, now_epoch=stamp
    )
    assert not verify_callback_signature(body + b" ", stamp, signature, CALLBACK_SECRET, now_epoch=stamp)
    assert not verify_callback_signature(body, stamp - 301, signature, CALLBACK_SECRET, now_epoch=stamp)
    assert not verify_callback_signature(body, stamp, signature, "", now_epoch=stamp)
    assert not verify_callback_signature(body, stamp, "not-hex", CALLBACK_SECRET, now_epoch=stamp)
