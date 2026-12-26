"""Withdrawal management, verified balances, owner settlement and audit tests."""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

from app.auth import csrf_cookie_name, reset_auth_state
from app.main import app
from app.services import mt5_automation, mt5_trading as trading
from app.services.paper_storage import connect
from app.services.paper_trading import PaperTradingAccount
from app.services.user_services import clear_user_services
from test_mt5_trading import FakeMT5

pytestmark = pytest.mark.real_auth

STRONG_SECRET = "withdrawals-test-secret-0123456789abcd"
PASSWORD = "correct-horse-battery"
OWNER_EMAIL = "owner-withdrawals@example.com"
CUSTOMER_EMAIL = "customer-withdrawals@example.com"
WEBHOOK_SECRET = "unit-test-withdrawal-webhook-secret"


@pytest.fixture
def paper_db(tmp_path):
    return tmp_path / "paper.sqlite3"


@pytest.fixture
def client(tmp_path, monkeypatch, paper_db):
    monkeypatch.setenv("AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("USER_DATA_ROOT", str(tmp_path / "users"))
    monkeypatch.setenv("AUTH_SECRET", STRONG_SECRET)
    monkeypatch.setenv("CHATTRADER_OWNER_EMAIL", OWNER_EMAIL)
    monkeypatch.setenv("PAPER_TRADING_DB_PATH", str(paper_db))
    for name in (
        "APP_ENV", "ENVIRONMENT", "DATABASE_URL", "PAYMENTS_MODE",
        "PAYNOW_MODE", "PAYNOW_INTEGRATION_ID", "PAYNOW_INTEGRATION_KEY",
        "PAYNOW_CALLBACK_SECRET", "PAYNOW_BASE_URL", "PAYNOW_RETURN_URL",
        "PAYNOW_RESULT_URL", "PAYNOW_LIVE_APPROVED", "WITHDRAWALS_LIVE_ENABLED",
        "BANK_WITHDRAWALS_ENABLED", "WITHDRAWAL_WEBHOOK_SECRET",
        "WITHDRAWAL_DESTINATIONS_JSON", "ECOCASH_BASE_URL",
        "ECOCASH_MERCHANT_ID", "ECOCASH_CALLBACK_SECRET",
        "CARD_GATEWAY_BASE_URL", "CARD_GATEWAY_MERCHANT_ID",
        "CARD_GATEWAY_CALLBACK_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_auth_state()
    clear_user_services()
    PaperTradingAccount(db_path=paper_db).snapshot()
    with TestClient(app) as test_client:
        yield test_client
    reset_auth_state()
    clear_user_services()


def _register(client: TestClient, email: str) -> None:
    response = client.post(
        "/api/auth/register", json={"email": email, "password": PASSWORD}
    )
    assert response.status_code == 201, response.text


def _csrf(client: TestClient) -> dict[str, str]:
    token = client.cookies.get(csrf_cookie_name())
    return {"X-CSRF-Token": token} if token else {}


def _enable_payouts(monkeypatch, user_email: str = CUSTOMER_EMAIL):
    monkeypatch.setenv("PAYNOW_MODE", "live")
    monkeypatch.setenv("PAYNOW_INTEGRATION_ID", "approved-merchant")
    monkeypatch.setenv("PAYNOW_INTEGRATION_KEY", "approved-key")
    monkeypatch.setenv("PAYNOW_CALLBACK_SECRET", "approved-callback-secret")
    monkeypatch.setenv("PAYNOW_BASE_URL", "https://api.paynow.co.zw/interface")
    monkeypatch.setenv("PAYNOW_RETURN_URL", "https://staging.example/return")
    monkeypatch.setenv("PAYNOW_RESULT_URL", "https://staging.example/result")
    monkeypatch.setenv("PAYNOW_LIVE_APPROVED", "true")
    monkeypatch.setenv("WITHDRAWALS_LIVE_ENABLED", "true")
    monkeypatch.setenv("BANK_WITHDRAWALS_ENABLED", "true")
    monkeypatch.setenv("WITHDRAWAL_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv(
        "WITHDRAWAL_DESTINATIONS_JSON",
        json.dumps(
            [
                {
                    "user_email": user_email,
                    "method": "ecocash",
                    "destination_masked": "26377****4321",
                    "verified": True,
                },
                {
                    "user_email": user_email,
                    "method": "bank",
                    "destination_masked": "Bank ****9876",
                    "verified": True,
                },
            ]
        ),
    )


def _sign(payload: dict) -> dict[str, str]:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    stamp = str(int(time.time()))
    sig = hmac.new(
        WEBHOOK_SECRET.encode("utf-8"),
        f"{stamp}.".encode("utf-8") + raw,
        hashlib.sha256,
    ).hexdigest()
    return {
        "content-type": "application/json",
        "X-Chattrader-Timestamp": stamp,
        "X-Chattrader-Signature": sig,
    }


def test_withdrawals_fail_closed_by_default(client):
    _register(client, CUSTOMER_EMAIL)
    caps = client.get("/api/withdrawals/capabilities").json()
    assert all(not item["enabled"] for item in caps["methods"].values())
    assert caps["paynow_readiness"]["live_processing_ready"] is False
    balance = client.get("/api/withdrawals/balance").json()
    assert balance["withdrawable_cents"] == 0
    assert balance["verified"] is False
    response = client.post(
        "/api/withdrawals/requests",
        json={
            "method": "ecocash", "amount_cents": 1000,
            "currency": "USD", "client_request_id": "wd-1",
        },
        headers=_csrf(client),
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "payout_unavailable"


def test_verified_balance_request_transitions_webhook_and_audit(
    client, tmp_path, monkeypatch, paper_db
):
    _register(client, CUSTOMER_EMAIL)
    _enable_payouts(monkeypatch)
    real = FakeMT5(
        trade_mode=trading.ACCOUNT_TRADE_MODE_REAL,
        server="TestBroker-Live",
        equity=1000.0,  # 1000.00 settled balance; equity = balance (no unrealized)
        login=777001,
    )
    monkeypatch.setattr(mt5_automation, "_import_mt5", lambda: real)
    monkeypatch.setattr(trading, "_import_mt5", lambda: real)
    db_path = tmp_path / "paper.sqlite3"
    settings, runtime = trading._load_state(1, db_path=db_path, postgres=False)
    trading.save_state(
        1,
        trading.TradingSettings(
            **{
                **settings.to_dict(),
                "mode": "live",
                "live_authorized": True,
                "expected_login": real.login,
                "expected_server": real.server,
                "symbol": "EURUSD",
            }
        ),
        runtime,
        db_path=db_path,
        postgres=False,
    )

    balance = client.get("/api/withdrawals/balance").json()
    assert balance["verified"] is True
    assert balance["balance_cents"] == 100000
    assert balance["withdrawable_cents"] == 100000
    assert balance["unrealized_profit_cents"] == 0
    assert {d["destination_masked"] for d in balance["destinations"]} == {
        "26377****4321", "Bank ****9876"
    }

    # Credential-shaped fields are refused; only the four allowlisted fields work.
    bad = client.post(
        "/api/withdrawals/requests",
        json={
            "method": "ecocash", "amount_cents": 2000, "currency": "USD",
            "client_request_id": "wd-1", "ecocash_pin": "1234",
        },
        headers=_csrf(client),
    )
    assert bad.status_code == 422

    created = client.post(
        "/api/withdrawals/requests",
        json={
            "method": "ecocash", "amount_cents": 2000, "currency": "USD",
            "client_request_id": "wd-1",
        },
        headers=_csrf(client),
    )
    assert created.status_code == 201, created.text
    row = created.json()
    assert row["status"] == "requested"
    assert row["destination_masked"] == "26377****4321"
    assert row["provider_reference"] is None

    # Idempotent duplicate and conflicting duplicate.
    repeat = client.post(
        "/api/withdrawals/requests",
        json={
            "method": "ecocash", "amount_cents": 2000, "currency": "USD",
            "client_request_id": "wd-1",
        },
        headers=_csrf(client),
    )
    assert repeat.json()["request_id"] == row["request_id"]
    conflict = client.post(
        "/api/withdrawals/requests",
        json={
            "method": "ecocash", "amount_cents": 3000, "currency": "USD",
            "client_request_id": "wd-1",
        },
        headers=_csrf(client),
    )
    assert conflict.status_code == 409

    # Reserved amount reduces withdrawable balance; equity/unrealized excluded.
    balance2 = client.get("/api/withdrawals/balance").json()
    assert balance2["reserved_cents"] == 2000
    assert balance2["withdrawable_cents"] == 98000
    too_big = client.post(
        "/api/withdrawals/requests",
        json={
            "method": "ecocash", "amount_cents": 99000, "currency": "USD",
            "client_request_id": "wd-2",
        },
        headers=_csrf(client),
    )
    assert too_big.status_code == 422

    # Forged webhook is rejected.
    forged = client.post(
        "/api/withdrawals/callbacks/provider",
        content=json.dumps(
            {
                "request_id": row["request_id"], "status": "completed",
                "amount_cents": 2000, "provider_reference": "PAYOUT-1",
                "event_id": "evt-1",
            }
        ),
        headers={
            "content-type": "application/json",
            "X-Chattrader-Timestamp": str(int(time.time())),
            "X-Chattrader-Signature": "0" * 64,
        },
    )
    assert forged.status_code == 401

    # No browser/owner write can mark a withdrawal complete.
    owner_client = TestClient(app)
    _register(owner_client, OWNER_EMAIL)
    denied = owner_client.post(
        f"/api/withdrawals/owner/{row['request_id']}/status",
        json={"status": "completed"},
        headers=_csrf(owner_client),
    )
    assert denied.status_code == 422

    pending = owner_client.post(
        f"/api/withdrawals/owner/{row['request_id']}/status",
        json={"status": "pending"},
        headers=_csrf(owner_client),
    )
    assert pending.status_code == 200, pending.text
    approved = owner_client.post(
        f"/api/withdrawals/owner/{row['request_id']}/status",
        json={"status": "approved"},
        headers=_csrf(owner_client),
    )
    assert approved.status_code == 200

    payload = {
        "request_id": row["request_id"], "status": "processing",
        "amount_cents": 2000, "provider_reference": "PAYOUT-1",
        "event_id": "evt-1",
    }
    processing = client.post(
        "/api/withdrawals/callbacks/provider",
        content=json.dumps(payload, separators=(",", ":")),
        headers=_sign(payload),
    )
    assert processing.status_code == 200, processing.text
    assert processing.json()["status"] == "processing"

    payload["status"] = "completed"
    payload["event_id"] = "evt-2"
    completed = client.post(
        "/api/withdrawals/callbacks/provider",
        content=json.dumps(payload, separators=(",", ":")),
        headers=_sign(payload),
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["status"] == "completed"
    assert completed.json()["provider_reference"] == "PAYOUT-1"

    audit = client.get(f"/api/withdrawals/requests/{row['request_id']}/audit").json()
    assert [event["to_status"] for event in audit["events"]] == [
        "requested", "pending", "approved", "processing", "completed"
    ]
    with connect(db_path, postgres=False) as connection:
        assert connection.execute("SELECT cash FROM account_state WHERE id = 1").fetchone()[0] == 10000.0


def test_owner_payment_dashboard_and_settlement(client, tmp_path, monkeypatch, paper_db):
    _register(client, OWNER_EMAIL)
    customer = TestClient(app)
    _register(customer, CUSTOMER_EMAIL)

    monkeypatch.setenv("PAYMENTS_MODE", "sandbox")
    monkeypatch.setenv("ECOCASH_BASE_URL", "https://sandbox.invalid/ecocash")
    monkeypatch.setenv("ECOCASH_MERCHANT_ID", "merchant")
    monkeypatch.setenv("ECOCASH_CALLBACK_SECRET", "callback-secret")

    created = customer.post(
        "/api/payments/transactions",
        json={
            "kind": "deposit", "amount_cents": 2500, "currency": "USD",
            "selected_method": "onemoney", "client_reference": "dash-1",
        },
        headers=_csrf(customer),
    )
    assert created.status_code == 201, created.text
    reference = created.json()["reference"]
    assert created.json()["selected_method"] == "onemoney"
    assert created.json()["settlement_status"] == "unsettled"

    denied = customer.get("/api/payments/owner-dashboard")
    assert denied.status_code == 403
    dashboard = client.get("/api/payments/owner-dashboard").json()
    assert dashboard["totals_by_status"]["pending"] == 1
    assert dashboard["by_method"]["onemoney"]["count"] == 1
    item = dashboard["transactions"][0]
    assert item["reference"] == reference
    assert item["customer_email"] == CUSTOMER_EMAIL
    assert item["provider_verification_status"] == "awaiting_provider_verification"
    assert item["settlement_status"] == "unsettled"
    assert dashboard["paynow_readiness"]["live_processing_ready"] is False

    # Settlement cannot be recorded before provider verification.
    too_early = client.post(
        "/api/payments/owner-dashboard/settlement",
        json={"reference": reference, "settlement_status": "settled"},
        headers=_csrf(client),
    )
    assert too_early.status_code == 409

    # Provider callback verifies the transaction; settlement is then recorded.
    from app.services.payment_transactions import verify_callback_signature

    assert verify_callback_signature(
        b'{"status":"successful"}', "123", None, "callback-secret"
    ) is False
    stamp = str(int(time.time()))
    body = json.dumps(
        {
            "reference": reference, "amount_cents": 2500,
            "status": "successful", "provider_event_id": "evt-dash-1",
            "timestamp": stamp,
        }
    ).encode("utf-8")
    sig = hmac.new(b"callback-secret", stamp.encode("utf-8") + b"." + body, hashlib.sha256).hexdigest()
    callback = customer.post(
        "/api/payments/callbacks/ecocash",
        content=body,
        headers={
            "content-type": "application/json",
            "X-Payment-Timestamp": stamp,
            "X-Payment-Signature": sig,
        },
    )
    assert callback.status_code == 200, callback.text
    settled = client.post(
        "/api/payments/owner-dashboard/settlement",
        json={"reference": reference, "settlement_status": "settled"},
        headers=_csrf(client),
    )
    assert settled.status_code == 200, settled.text
    final = client.get("/api/payments/owner-dashboard").json()
    assert final["totals_by_currency"]["USD"]["deposited_cents"] == 2500
    assert final["totals_by_currency"]["USD"]["settled_cents"] == 2500
    assert final["transactions"][0]["provider_verification_status"] == "verified_by_provider_callback"
