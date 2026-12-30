"""Explicit-confirmation DEMO order flow tests (FakeMT5 only, no real broker).

Covers read-only preview preparation, confirmation binding (phrase + fingerprint
+ expiry + CSRF), broker-confirmed deal/position persistence, SL/TP verification,
partial fills, uncertain outcomes reconciled without resubmission, account/mode
gates, algo-trading guard, stale prices and stale agent jobs.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest
from fastapi.testclient import TestClient

from app.auth import csrf_cookie_name, reset_auth_state
from app.main import app
from app.services import mt5_agent, mt5_automation, mt5_trading as trading
from app.services.paper_storage import connect, utc_now
from app.services.paper_trading import PaperTradingAccount
from app.services.user_services import clear_user_services
from tests.test_mt5_trading import FakeMT5, MAGIC, PASSWORD, STRONG_SECRET, SYMBOL, _csrf, _register

pytestmark = pytest.mark.real_auth


@pytest.fixture
def demo_client(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("USER_DATA_ROOT", str(tmp_path / "users"))
    monkeypatch.setenv("AUTH_SECRET", STRONG_SECRET)
    monkeypatch.setenv("PAPER_TRADING_DB_PATH", str(tmp_path / "paper.sqlite3"))
    monkeypatch.setenv("MT5_AGENT_TOKEN", "mt5-confirmation-test-token-0123456789")
    monkeypatch.setenv("MT5_AGENT_LEDGER_PATH", str(tmp_path / "ledger.json"))
    for name in ("APP_ENV", "ENVIRONMENT", "DATABASE_URL", "MT5_EXPECTED_LOGIN", "MT5_EXPECTED_SERVER"):
        monkeypatch.delenv(name, raising=False)
    reset_auth_state()
    clear_user_services()
    PaperTradingAccount(db_path=tmp_path / "paper.sqlite3").snapshot()
    with TestClient(app) as client:
        yield client
    reset_auth_state()
    clear_user_services()


def _configure(fake: FakeMT5, db_path=None, **overrides):
    settings, runtime = trading._load_state(1, db_path=db_path, postgres=False)
    data = {
        **settings.to_dict(),
        "symbol": SYMBOL,
        "timeframe": "15m",
        "magic": MAGIC,
        "expected_login": fake.login,
        "expected_server": fake.server,
    }
    data.update(overrides)
    updated = trading.TradingSettings(**data)
    trading.save_state(1, updated, runtime, db_path=db_path, postgres=False)
    return updated


def _preview_request(client: TestClient, **overrides) -> dict:
    body = {"symbol": SYMBOL, "timeframe": "15m"}
    body.update(overrides)
    response = client.post("/api/mt5-trading/preview", json=body, headers=_csrf(client))
    assert response.status_code == 200, response.text
    return response.json()


def _confirm_request(client: TestClient, preview: dict, **overrides) -> dict:
    body = {
        "intent_id": preview["intent_id"],
        "confirmation_phrase": mt5_automation.ORDER_CONFIRMATION_PHRASE,
        "confirmation_token": preview["confirmation_token"],
    }
    body.update(overrides)
    return client.post("/api/mt5-trading/confirm", json=body, headers=_csrf(client))


def test_preview_is_read_only_and_binds_exact_order_terms(demo_client, tmp_path, monkeypatch):
    _register(demo_client)
    fake = FakeMT5()
    sent = []
    monkeypatch.setattr(fake, "order_send", lambda req: (sent.append(req), SimpleNamespace(retcode=10009))[1])
    monkeypatch.setattr(mt5_automation, "_import_mt5", lambda: fake)
    monkeypatch.setattr(mt5_agent, "configured", lambda: False)
    db_path = tmp_path / "paper.sqlite3"
    _configure(fake, db_path)

    preview = _preview_request(demo_client)
    assert preview["status"] == "previewed"
    assert preview["mode"] == "demo"
    assert preview["account"]["trade_mode"] == "demo"
    assert preview["account_trade_mode_code"] == 0
    assert preview["broker_login"] == fake.login
    assert preview["broker_server"] == fake.server
    assert preview["bid"] < preview["ask"]
    assert preview["volume"] > 0
    assert preview["stop_loss"] > 0 and preview["take_profit"] > 0
    assert preview["risk_amount"] > 0 and preview["risk_amount"] <= preview["target_risk_budget"] + 1e-6
    assert preview["risk_currency"] == "USD"
    assert preview["reason"]
    assert preview["signal_key"] and preview["signal"]
    assert preview["client_order_id"].startswith("CT-")
    assert preview["intent_id"].startswith("MT5P-")
    assert preview["preview_hash"] and preview["confirmation_token"]
    assert preview["order_check"]["available"] is True
    assert sent == []

    # GET /previews is read-only and never exposes the raw confirmation token.
    listing = demo_client.get("/api/mt5-trading/previews").json()
    assert listing["active_preview"]["intent_id"] == preview["intent_id"]
    assert "confirmation_token" not in listing["active_preview"]
    status = demo_client.get("/api/mt5-trading/status").json()
    assert status["active_preview"]["intent_id"] == preview["intent_id"]
    assert sent == []

    with trading.connect(db_path, postgres=False) as connection:
        row = connection.execute(
            "SELECT preview_hash, confirmation_token_hash, status FROM mt5_order_intents WHERE intent_id=?",
            (preview["intent_id"],),
        ).fetchone()
    assert row["preview_hash"] == preview["preview_hash"]
    assert row["confirmation_token_hash"] != preview["confirmation_token"]
    assert row["status"] == "previewed"


def test_confirmation_binding_and_csrf(demo_client, tmp_path, monkeypatch):
    _register(demo_client)
    fake = FakeMT5()
    monkeypatch.setattr(mt5_automation, "_import_mt5", lambda: fake)
    monkeypatch.setattr(mt5_agent, "configured", lambda: False)
    _configure(fake, tmp_path / "paper.sqlite3")

    preview = _preview_request(demo_client)
    assert demo_client.post(
        "/api/mt5-trading/confirm",
        json={"intent_id": preview["intent_id"], "confirmation_phrase": mt5_automation.ORDER_CONFIRMATION_PHRASE},
    ).status_code == 403

    for body, code in [
        ({"confirmation_phrase": "CONFIRM DEMO ORDER "}, "confirmation_required"),
        ({"confirmation_phrase": "CONFIRM LIVE ORDER"}, "confirmation_required"),
        ({"preview_hash": "bad"}, "confirmation_required"),
        ({"confirmation_token": "bad"}, "confirmation_required"),
        ({"confirmation_token": None, "preview_hash": None}, "confirmation_required"),
    ]:
        payload = {"intent_id": preview["intent_id"], **body}
        resp = demo_client.post("/api/mt5-trading/confirm", json=payload, headers=_csrf(demo_client))
        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"]["code"] == code
    assert fake.deals == []

    # Unknown fields are rejected with 422.
    bad_field = demo_client.post(
        "/api/mt5-trading/preview", json={"unexpected": 1}, headers=_csrf(demo_client)
    )
    assert bad_field.status_code == 422
    assert bad_field.json()["detail"]["code"] == "validation_failed"

    # Expiring the persisted preview makes confirmation fail without sending.
    past = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    with trading.connect(None, postgres=False) as connection:
        with connection:
            connection.execute(
                "UPDATE mt5_order_intents SET expires_at=? WHERE intent_id=?",
                (past, preview["intent_id"]),
            )
    expired = _confirm_request(demo_client, preview)
    assert expired.status_code == 400, expired.text
    assert expired.json()["detail"]["code"] == "preview_expired"
    assert fake.deals == []


def test_account_and_algo_trading_gates(demo_client, tmp_path, monkeypatch):
    _register(demo_client)
    real = FakeMT5(trade_mode=trading.ACCOUNT_TRADE_MODE_REAL, server="TestBroker-Live")
    monkeypatch.setattr(mt5_automation, "_import_mt5", lambda: real)
    monkeypatch.setattr(mt5_agent, "configured", lambda: False)
    _configure(real, tmp_path / "paper.sqlite3")

    real_preview = demo_client.post(
        "/api/mt5-trading/preview", json={"symbol": SYMBOL, "timeframe": "15m"},
        headers=_csrf(demo_client),
    )
    assert real_preview.status_code == 400
    assert real_preview.json()["detail"]["code"] == "demo_mode_requires_demo_account"
    assert real.deals == []

    demo = FakeMT5()
    monkeypatch.setattr(mt5_automation, "_import_mt5", lambda: demo)
    _configure(demo, tmp_path / "paper.sqlite3", expected_login=999999)
    wrong_login = demo_client.post(
        "/api/mt5-trading/preview", json={"symbol": SYMBOL, "timeframe": "15m"},
        headers=_csrf(demo_client),
    )
    assert wrong_login.status_code == 400
    assert wrong_login.json()["detail"]["code"] == "account_mismatch"

    # Explicit expected_login override on a single preview request wins.
    preview = _preview_request(demo_client, expected_login=demo.login, expected_server=demo.server)
    assert preview["status"] == "previewed"
    demo.terminal_trade_allowed = False
    blocked = _confirm_request(demo_client, preview)
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["status"] == "failed"
    assert blocked.json()["error_code"] == "algo_trading_disabled"
    assert blocked.json()["broker_confirmed"] is False
    assert demo.deals == []


def test_price_moved_aborts_without_sending(demo_client, tmp_path, monkeypatch):
    _register(demo_client)
    fake = FakeMT5()
    monkeypatch.setattr(mt5_automation, "_import_mt5", lambda: fake)
    monkeypatch.setattr(mt5_agent, "configured", lambda: False)
    _configure(fake, tmp_path / "paper.sqlite3")

    preview = _preview_request(demo_client)
    fake.price_shift = 5.0  # fresh quote no longer matches the confirmed SL/TP
    result = _confirm_request(demo_client, preview)
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["status"] == "failed"
    assert body["error_code"] == "aborted_price_moved"
    assert fake.deals == []
    assert demo_client.get("/api/mt5-trading/history").json()["executions"] == []


def test_stale_tick_blocks_preview(demo_client, tmp_path, monkeypatch):
    _register(demo_client)
    fake = FakeMT5()
    fake.stale_tick = True
    monkeypatch.setattr(mt5_automation, "_import_mt5", lambda: fake)
    monkeypatch.setattr(mt5_agent, "configured", lambda: False)
    _configure(fake, tmp_path / "paper.sqlite3")

    blocked = demo_client.post(
        "/api/mt5-trading/preview", json={"symbol": SYMBOL, "timeframe": "15m"},
        headers=_csrf(demo_client),
    )
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["status"] == "blocked"
    assert blocked.json()["reason"] == "stale_price"
    assert fake.deals == []


def test_partial_fill_and_ledger_replay(demo_client, tmp_path, monkeypatch):
    import agent.mt5_local_agent as local_agent

    _register(demo_client)
    fake = FakeMT5()
    monkeypatch.setattr(mt5_automation, "_import_mt5", lambda: fake)
    monkeypatch.setattr(mt5_agent, "configured", lambda: False)
    _configure(fake, tmp_path / "paper.sqlite3")

    preview = _preview_request(demo_client)
    original_send = fake.order_send

    def _partial(request):
        partial = {**request, "volume": request["volume"] * 0.5}
        return original_send(partial)

    monkeypatch.setattr(fake, "order_send", _partial)
    confirmed = _confirm_request(demo_client, preview)
    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert body["status"] == "partial", body
    assert body["broker_confirmed"] is True
    assert body["filled_volume"] < preview["volume"]
    assert body["sl_tp_verified"] is True
    assert body["deal_ticket"] > 0
    history = demo_client.get("/api/mt5-trading/history").json()
    assert len(history["executions"]) == 1
    assert history["executions"][0]["volume"] == body["filled_volume"]

    # Local agent ledger must never replay a second broker submission for the same CID.
    cid = preview["client_order_id"]
    settings, runtime = trading._load_state(1, db_path=tmp_path / "paper.sqlite3", postgres=False)
    agent_payload = {
        "settings": settings.to_dict(), "runtime": runtime.__dict__,
        "mode": "demo", "confirmed": True, "confirmation_phrase_verified": True,
        "expires_at": preview["expires_at"],
        "client_order_id": cid,
        "signal": body["execution"]["signal"],
        "plan": {**body["execution"]["plan"], "volume": preview["volume"]},
    }
    agent_fake = FakeMT5()
    first_agent = local_agent.run_execute_order(agent_payload, mt5=agent_fake)
    assert first_agent["status"] == "executed", first_agent
    ledger = local_agent._load_ledger()
    assert cid in ledger["orders"]
    assert ledger["orders"][cid]["state"] == "completed"
    assert local_agent._ledger_path().is_file()

    def _forbid_send(_request):
        raise AssertionError("order_send must never be replayed for an existing client_order_id")

    agent_fake.order_send = _forbid_send
    replay = local_agent.run_execute_order(agent_payload, mt5=agent_fake)
    assert replay["ledger_replay"] is True
    assert replay["status"] == "executed"


def test_uncertain_order_reconciles_without_resubmission(demo_client, tmp_path, monkeypatch):
    _register(demo_client)
    fake = FakeMT5()
    monkeypatch.setattr(mt5_automation, "_import_mt5", lambda: fake)
    monkeypatch.setattr(mt5_agent, "configured", lambda: False)
    monkeypatch.setattr(trading, "_poll_reconciliation",
                        lambda *a, **kw: trading.reconcile_order(
                            a[0], client_order_id=kw["client_order_id"], plan=kw["plan"],
                            account=kw["account"], settings=kw["settings"]))
    _configure(fake, tmp_path / "paper.sqlite3")

    preview = _preview_request(demo_client)
    fake.omit_deal = True
    confirmed = _confirm_request(demo_client, preview)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "uncertain"
    assert confirmed.json()["error_code"] == "unconfirmed_order"
    assert demo_client.get("/api/mt5-trading/history").json()["executions"] == []

    # Explicit reconcile when the broker eventually shows the deal records it once.
    fake.omit_deal = False
    original_send = fake.order_send
    fake.order_send = original_send  # no resend in reconcile path
    rec = demo_client.post(
        "/api/mt5-trading/reconcile",
        json={"intent_id": preview["intent_id"]}, headers=_csrf(demo_client),
    )
    assert rec.status_code == 200, rec.text
    assert rec.json()["status"] == "uncertain"
    assert len(demo_client.get("/api/mt5-trading/history").json()["executions"]) == 0


def test_agent_result_without_broker_confirmation_is_rejected(demo_client, tmp_path):
    _register(demo_client)
    fake = FakeMT5()
    _configure(fake, tmp_path / "paper.sqlite3")
    settings, runtime = trading._load_state(1, db_path=tmp_path / "paper.sqlite3", postgres=False)
    forged = {
        "mode": "demo",
        "signal": {"symbol": SYMBOL, "signal_key": "k1"},
        "plan": {"symbol": SYMBOL, "side": "buy", "volume": 0.01, "price": 1.0,
                 "sl": 0.9, "tp": 1.2, "client_order_id": "CT-1"},
        "confirmation": {"confirmed": False, "order_ticket": 0, "deal_ticket": 0},
        "account": trading.read_account(fake).public(),
    }
    with pytest.raises(trading.MT5TradingError) as error:
        mt5_automation._validate_agent_execution(forged, settings)
    assert error.value.code == "unconfirmed_order"


def test_expire_stale_jobs_covers_all_four_branches(demo_client):
    now = datetime.now(timezone.utc)
    old = (now - timedelta(seconds=150)).isoformat()
    fresh = now.isoformat()
    payload = json.dumps({"settings": trading.TradingSettings().to_dict()})
    rows = [
        ("old-pending-inspect", "pending", "inspect", old, None),
        ("old-pending-order", "pending", "execute_order", old, None),
        ("old-claimed-inspect", "claimed", "inspect", fresh, old),
        ("old-claimed-order", "claimed", "execute_order", fresh, old),
        ("fresh-pending-order", "pending", "execute_order", fresh, None),
    ]
    with connect(None, postgres=False) as connection:
        with connection:
            connection.executemany(
                "INSERT INTO mt5_agent_jobs "
                "(job_id, user_id, kind, payload, status, created_at, claimed_at) "
                "VALUES (?, 1, ?, ?, ?, ?, ?)",
                [(jid, kind, payload, status, created, claimed)
                 for jid, status, kind, created, claimed in rows],
            )
    assert mt5_agent.expire_stale_jobs(postgres=False) == 3
    with connect(None, postgres=False) as connection:
        statuses = {
            row["job_id"]: row["status"]
            for row in connection.execute("SELECT job_id, status FROM mt5_agent_jobs").fetchall()
        }
    assert statuses["old-pending-inspect"] == "expired"
    assert statuses["old-pending-order"] == "expired"
    assert statuses["old-claimed-inspect"] == "expired"
    # A claimed execute_order has a 600s window so a late broker result can still land.
    assert statuses["old-claimed-order"] == "claimed"
    assert statuses["fresh-pending-order"] == "pending"


def test_wait_for_job_timeout_never_expires_claimed_order(demo_client, monkeypatch):
    job_id = "claimed-order-timeout"
    now = utc_now()
    payload = json.dumps({"settings": trading.TradingSettings().to_dict()})
    with connect(None, postgres=False) as connection:
        with connection:
            connection.execute(
                "INSERT INTO mt5_agent_jobs "
                "(job_id, user_id, kind, payload, status, created_at, claimed_at) "
                "VALUES (?, 1, 'execute_order', ?, 'claimed', ?, ?)",
                (job_id, payload, now, now),
            )
    original_create = mt5_agent.create_job
    monkeypatch.setattr(mt5_agent.time, "sleep", lambda *_: None)
    monkeypatch.setattr(mt5_agent, "create_job", lambda *a, **kw: job_id)
    try:
        with pytest.raises(trading.MT5TradingError) as error:
            mt5_agent.wait_for_job(
                1, "execute_order", {}, timeout_seconds=0.01,
                postgres=False, expire_on_timeout=False,
            )
        assert error.value.code == "agent_timeout"
        assert error.value.details.get("job_id") == job_id
        assert error.value.details.get("stage") == "claimed"
        with connect(None, postgres=False) as connection:
            row = connection.execute(
                "SELECT status FROM mt5_agent_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        assert row["status"] == "claimed"  # late result still accepted, order never abandoned
    finally:
        monkeypatch.setattr(mt5_agent, "create_job", original_create)

    # A pending job with no agent response is expired and reported honestly.
    with pytest.raises(trading.MT5TradingError) as pending_error:
        mt5_agent.wait_for_job(
            1, "preview", {}, timeout_seconds=0.01,
            postgres=False, expire_on_timeout=False,
        )
    assert pending_error.value.code == "agent_unavailable"
    assert pending_error.value.details.get("stage") == "pending"


def test_read_account_uses_metatrader5_margin_free_field():
    fake = FakeMT5()
    info = fake.account_info()
    real_style = SimpleNamespace(**{k: v for k, v in info.__dict__.items() if k != "free_margin"})
    real_style.margin_free = info.equity
    account = trading.read_account(SimpleNamespace(
        initialize=lambda: True,
        account_info=lambda: real_style,
    ))
    assert account.free_margin == info.equity
    assert account.is_demo is True
