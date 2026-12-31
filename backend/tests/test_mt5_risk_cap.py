"""Server-enforced $10 USD maximum estimated risk cap for MT5 DEMO orders."""

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app.auth import reset_auth_state
from app.main import app
from app.services import mt5_agent, mt5_automation, mt5_trading as trading
from app.services.paper_trading import PaperTradingAccount
from app.services.user_services import clear_user_services
from test_mt5_trading import FakeMT5, MAGIC, PASSWORD, STRONG_SECRET, SYMBOL, _csrf, _register

pytestmark = pytest.mark.real_auth


@pytest.fixture
def demo_client(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("USER_DATA_ROOT", str(tmp_path / "users"))
    monkeypatch.setenv("AUTH_SECRET", STRONG_SECRET)
    monkeypatch.setenv("PAPER_TRADING_DB_PATH", str(tmp_path / "paper.sqlite3"))
    monkeypatch.setenv("MT5_AGENT_TOKEN", "mt5-risk-cap-test-token-0123456789")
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


def _configure(fake: FakeMT5, db_path, **overrides):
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


def _preview_request(client, **overrides) -> dict:
    body = {"symbol": SYMBOL, "timeframe": "15m"}
    body.update(overrides)
    response = client.post("/api/mt5-trading/preview", json=body, headers=_csrf(client))
    assert response.status_code == 200, response.text
    return response.json()


def _sent_order_spy(fake):
    sent = []
    original = fake.order_send
    def _spy(request):
        sent.append(request)
        return original(request)
    fake.order_send = _spy
    return sent


def test_demo_preview_caps_risk_at_ten_usd_and_displays_cap(demo_client, tmp_path, monkeypatch):
    _register(demo_client)
    fake = FakeMT5()
    sent = _sent_order_spy(fake)
    monkeypatch.setattr(mt5_automation, "_import_mt5", lambda: fake)
    monkeypatch.setattr(mt5_agent, "configured", lambda: False)
    db_path = tmp_path / "paper.sqlite3"
    # Aggressive user settings must not lift the server-side cap.
    _configure(fake, db_path, risk_percent=5.0, max_lot=10.0)

    preview = _preview_request(demo_client)
    assert preview["status"] == "previewed"
    assert preview["risk_cap_usd"] == 10.0
    assert preview["risk_cap_applied"] is True
    assert preview["risk_currency"] == "USD"
    assert preview["target_risk_budget"] <= 10.0
    assert 0 < preview["risk_amount"] <= 10.0
    assert preview["estimated_risk"] <= 10.0
    tick_risk = (
        preview["volume"]
        * abs(preview["entry_price"] - preview["stop_loss"])
        * (preview["symbol_spec"]["tick_value"] / preview["symbol_spec"]["tick_size"])
    )
    assert tick_risk <= 10.0 + 1e-6
    assert sent == [] and fake.deals == []

    status = demo_client.get("/api/mt5-trading/status").json()
    assert status["risk_gates"]["demo_max_risk_usd"] == 10.0
    listing = demo_client.get("/api/mt5-trading/previews").json()
    assert listing["active_preview"]["risk_cap_usd"] == 10.0
    assert listing["active_preview"]["risk_amount"] <= 10.0


def test_minimum_broker_volume_exceeding_cap_rejects_preview(demo_client, tmp_path, monkeypatch):
    _register(demo_client)
    # 1 lot per 1.0 price move: even the broker's 0.01 minimum lot risks > $10.
    fake = FakeMT5(tick_value=1.0)
    sent = _sent_order_spy(fake)
    monkeypatch.setattr(mt5_automation, "_import_mt5", lambda: fake)
    monkeypatch.setattr(mt5_agent, "configured", lambda: False)
    db_path = tmp_path / "paper.sqlite3"
    _configure(fake, db_path, risk_percent=5.0, max_lot=10.0)

    preview = _preview_request(demo_client)
    assert preview["status"] == "blocked"
    assert preview["code"] == "min_volume_exceeds_risk_cap"
    assert preview["risk_cap_usd"] == 10.0
    assert "10.00" in preview["detail"]
    assert "minimum volume" in preview["detail"].lower()
    assert preview["details"]["min_volume_risk"] > 10.0
    assert preview["details"]["max_risk_usd"] == 10.0
    assert sent == [] and fake.deals == []

    with trading.connect(db_path, postgres=False) as connection:
        count = connection.execute("SELECT COUNT(*) FROM mt5_order_intents").fetchone()[0]
    assert count == 0


def test_confirmation_recomputes_risk_and_ignores_inflated_payload(demo_client, tmp_path, monkeypatch):
    _register(demo_client)
    fake = FakeMT5()
    sent = _sent_order_spy(fake)
    monkeypatch.setattr(mt5_automation, "_import_mt5", lambda: fake)
    monkeypatch.setattr(mt5_agent, "configured", lambda: False)
    db_path = tmp_path / "paper.sqlite3"
    _configure(fake, db_path, risk_percent=5.0, max_lot=10.0)

    preview = _preview_request(demo_client)
    assert preview["status"] == "previewed"
    settings, runtime = trading._load_state(1, db_path=db_path, postgres=False)
    with trading.connect(db_path, postgres=False) as connection:
        row = connection.execute(
            "SELECT * FROM mt5_order_intents WHERE intent_id = ?", (preview["intent_id"],)
        ).fetchone()
    payload = mt5_automation._prepare_payload(dict(row), settings, runtime)
    # Tamper with the preview's claimed volume/risk to try to bypass the cap.
    payload["plan"]["volume"] = 50.0
    payload["plan"]["risk_amount"] = 1.0
    result = trading.execute_confirmed_order(fake, payload=payload)

    assert result["broker_confirmed"] is True, result
    assert result["plan"]["risk_amount"] <= 10.0
    assert sent
    request = sent[0]
    tick_risk = (
        float(request["volume"])
        * abs(float(request["price"]) - float(request["sl"]))
        * (fake.tick_value / 0.00001)
    )
    assert tick_risk <= 10.0 + 1e-6


def test_confirmation_rejects_terms_whose_risk_exceeds_cap(demo_client, tmp_path, monkeypatch):
    _register(demo_client)
    # Sized risk is ~$9.7, so a small in-tolerance stop widening pushes it over $10.
    fake = FakeMT5(tick_value=0.011)
    sent = _sent_order_spy(fake)
    monkeypatch.setattr(mt5_automation, "_import_mt5", lambda: fake)
    monkeypatch.setattr(mt5_agent, "configured", lambda: False)
    db_path = tmp_path / "paper.sqlite3"
    _configure(fake, db_path, risk_percent=5.0, max_lot=10.0)

    preview = _preview_request(demo_client)
    assert preview["status"] == "previewed"
    assert preview["risk_amount"] <= 10.0
    settings, runtime = trading._load_state(1, db_path=db_path, postgres=False)
    with trading.connect(db_path, postgres=False) as connection:
        row = connection.execute(
            "SELECT * FROM mt5_order_intents WHERE intent_id = ?", (preview["intent_id"],)
        ).fetchone()
    payload = mt5_automation._prepare_payload(dict(row), settings, runtime)
    # Widen the stop within the quote tolerance (25% of the confirmed distance).
    stop = float(payload["plan"]["stop_loss"])
    entry = float(payload["plan"]["entry_price"])
    payload["plan"]["stop_loss"] = round(entry + (stop - entry) * 1.2, 5)
    payload["plan"]["risk_amount"] = 1.0

    result = trading.execute_confirmed_order(fake, payload=payload)
    assert result["status"] == "rejected"
    assert result["error_code"] == "risk_cap_exceeded"
    assert "$10.00" in result["detail"]
    assert result["broker_confirmed"] is False
    assert sent == []


def test_non_usd_demo_account_fails_closed_and_live_mode_is_uncapped():
    account = FakeMT5().account_info()
    demo_settings = trading.TradingSettings(mode=trading.DEMO_MODE)
    assert trading._demo_risk_cap(demo_settings, account) == 10.0
    assert trading._demo_risk_cap(trading.TradingSettings(mode=trading.LIVE_MODE), account) is None

    non_usd = replace(trading.read_account(FakeMT5()), currency="EUR")
    with pytest.raises(trading.MT5TradingError) as raised:
        trading._demo_risk_cap(demo_settings, non_usd)
    assert raised.value.code == "unsupported_risk_currency"
