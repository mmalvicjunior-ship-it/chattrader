"""Deriv official API DEMO-only trading backend tests.

Uses deterministic fake REST/WebSocket transports and temporary databases; no
real Deriv network call, credential, balance or order is ever involved.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import time
from typing import Any

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.auth import csrf_cookie_name, reset_auth_state
from app.data import deriv_client
from app.data.deriv_client import DerivError
from app.main import app
from app.services import deriv_trading
from app.services.deriv_trading import (
    DEMO_MAX_STAKE_USD,
    DerivDemoSession,
    DerivTradingError,
    decrypt_secret,
    encrypt_secret,
)
from app.services.provider_connections import reset_provider_connection_state
from app.services.user_services import clear_user_services

pytestmark = pytest.mark.real_auth

STRONG_SECRET = "deriv-demo-trading-test-secret-0123456789abcdef"
PASSWORD = "correct-horse-battery"
DEMO_TOKEN = "deriv-demo-pat-secret-token-9999"
DEMO_ACCOUNT_ID = "VRTC55556666"
APP_ID = "12345"
OTP_URL = (
    "wss://api.derivws.com/trading/v1/options/ws/demo"
    "?otp=one-time-session-secret"
)


@pytest.fixture
def env(tmp_path, monkeypatch):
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
    deriv_trading.reset_deriv_demo_state()
    with contextlib.ExitStack() as stack:
        alice = stack.enter_context(TestClient(app))
        bob = stack.enter_context(TestClient(app))
        ar = alice.post(
            "/api/auth/register",
            json={"email": "alice@example.com", "password": PASSWORD},
        )
        br = bob.post(
            "/api/auth/register",
            json={"email": "bob@example.com", "password": PASSWORD},
        )
        assert ar.status_code == br.status_code == 201
        try:
            yield {
                "alice": alice,
                "bob": bob,
                "alice_id": int(ar.json()["user"]["id"]),
                "bob_id": int(br.json()["user"]["id"]),
                "tmp_path": tmp_path,
            }
        finally:
            deriv_trading.shutdown_deriv_demo_services()
    reset_auth_state()
    reset_provider_connection_state()
    clear_user_services()
    deriv_trading.reset_deriv_demo_state()


def _csrf(client: TestClient) -> dict[str, str]:
    token = client.cookies.get(csrf_cookie_name())
    return {"X-CSRF-Token": token} if token else {}


def _post(client: TestClient, path: str, payload: dict | None = None):
    return client.post(path, json=payload or {}, headers=_csrf(client))


def _conn_rows(tmp_path):
    connection = sqlite3.connect(tmp_path / "auth.sqlite3")
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute("SELECT * FROM deriv_trading_connections")]
    finally:
        connection.close()


def _order_rows(tmp_path):
    connection = sqlite3.connect(tmp_path / "auth.sqlite3")
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute("SELECT * FROM deriv_trading_orders ORDER BY id")]
    finally:
        connection.close()


class FakeTransport:
    """Deterministic request/response WebSocket with recorded outbound messages."""

    def __init__(self, url: str, timeout: float, *, persistent: bool = False, responses=None):
        self.url = url
        self.timeout = timeout
        self.persistent = persistent
        self.responses = list(responses or [])
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self.connect_calls = 0

    def connect(self):
        self.connect_calls += 1

    def send_json(self, payload):
        self.sent.append(dict(payload))

    def receive_text(self):
        if not self.responses:
            raise RuntimeError("Provider connection closed.")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, str):
            return item
        result = dict(item)
        if "req_id" in self.sent[-1]:
            result.setdefault("req_id", self.sent[-1]["req_id"])
        return json.dumps(result)

    def close(self):
        self.closed = True


def _rest_accounts(token, *, app_id=None, opener=None):
    if token != DEMO_TOKEN:
        raise DerivError("Provider rejected the credential.")
    return [
        {"account_id": DEMO_ACCOUNT_ID, "account_type": "demo", "status": "active", "currency": "USD", "balance": 10000},
        {"account_id": "CR12345678", "account_type": "real", "status": "active", "currency": "USD", "balance": 99999},
    ]


def _rest_otp(token, account_id, *, app_id=None, opener=None):
    assert account_id == DEMO_ACCOUNT_ID
    return OTP_URL


def _connect_demo(client: TestClient, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr(deriv_client, "rest_get_accounts", _rest_accounts)
        monkeypatch.setattr(deriv_client, "rest_request_otp", _rest_otp)
    response = _post(
        client,
        "/api/deriv-trading/connect",
        {"api_token": DEMO_TOKEN, "app_id": APP_ID},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _signal_dict(direction: str = "buy", marker: str = "100") -> dict[str, Any]:
    import hashlib

    return {
        "signal_key": hashlib.sha256(marker.encode()).hexdigest()[:40],
        "symbol": "R_50",
        "timeframe": "1m",
        "direction": direction,
        "candle_time": "2027-01-02T00:00:00+00:00",
        "reason": "Rule-based EMA/RSI breakout",
        "indicators": {"ema_fast": 102.0, "ema_slow": 100.0, "rsi": 60.0, "atr": 1.0},
        "mode": "demo",
    }


def _candles_result(*, stale: bool = False):
    now = int(time.time()) - (10_000 if stale else 30)
    epochs = list(range(now - 40 * 60, now + 1, 60))
    frame = pd.DataFrame(
        {
            "open": [100.0 + i * 0.1 for i in range(len(epochs))],
            "high": [100.2 + i * 0.1 for i in range(len(epochs))],
            "low": [99.8 + i * 0.1 for i in range(len(epochs))],
            "close": [100.1 + i * 0.1 for i in range(len(epochs))],
        },
        index=pd.to_datetime(epochs, unit="s", utc=True).tz_convert(None),
    )
    frame.index.name = "time"
    frame["volume"] = 0.0
    return deriv_client.DerivCandleResult(frame=frame, requested_count=len(frame), received_count=len(frame))


def _public_tick(*, stale: bool = False):
    return {
        "symbol": "R_50",
        "epoch": int(time.time()) - (10_000 if stale else 2),
        "quote": 104.0,
        "age_seconds": 10_000 if stale else 2.0,
        "received_at": "2027-01-02T00:00:00Z",
    }


class FakeDerivWebSocket:
    """Scripted OTP-authenticated demo session with safe defaults."""

    def __init__(
        self,
        *,
        proposal_id: str = "proposal-1",
        contract_id: int = 444444,
        buy_error: BaseException | None = None,
        statement_buys: list[dict] | None = None,
        portfolio: list[dict] | None = None,
        profit_table: list[dict] | None = None,
        otp_url: str = OTP_URL,
    ) -> None:
        self.proposal_id = proposal_id
        self.contract_id = contract_id
        self.buy_error = buy_error
        self.statement_buys = statement_buys or []
        self.portfolio = portfolio if portfolio is not None else []
        self.profit_table = profit_table or []
        self.otp_url = otp_url
        self.buy_calls: list[dict] = []
        self.sell_calls: list[dict] = []
        self.cancel_calls: list[dict] = []
        self.contract_update_calls: list[dict] = []
        self.error_requests: list[dict] = []
        self.proposal_calls: list[dict] = []
        self.urls: list[str] = []

    def rest_otp(self, token, account_id, *, app_id=None, opener=None):
        self.urls.append(self.otp_url)
        return self.otp_url

    def ws_factory(self, url, timeout, *, persistent=False):
        self.urls.append(url)
        transport = FakeTransport(url, timeout, persistent=persistent)
        transport.respond = self.respond  # type: ignore[attr-defined]
        transport.fail = self.fail  # type: ignore[attr-defined]
        return transport

    @staticmethod
    def _reply(msg_type: str, body: Any):
        return {"msg_type": msg_type, msg_type: body}

    def respond(self, message: dict[str, Any]):
        if "balance" in message:
            return {"balance": {"balance": 9999.0, "currency": "USD"}}
        if "portfolio" in message:
            return {"portfolio": {"contracts": list(self.portfolio)}}
        if "statement" in message:
            # Recent buys only appear in the statement after a buy was attempted.
            return {"statement": {"transactions": list(self.statement_buys) if self.buy_calls else []}}
        if "profit_table" in message:
            return {"profit_table": {"transactions": list(self.profit_table)}}
        if "proposal_open_contract" in message:
            cid = message["proposal_open_contract"].get("contract_id") if isinstance(message["proposal_open_contract"], dict) else None
            contract = next(
                (item for item in self.portfolio if item.get("contract_id") == cid),
                {},
            )
            return {"proposal_open_contract": {**contract, "contract_id": cid, "status": "open"}}
        if "proposal" in message:
            self.proposal_calls.append(message)
            return {
                "proposal": {
                    "id": self.proposal_id,
                    "ask_price": 1.0,
                    "payout": 1.95,
                    "spot": 104.0,
                    "spot_time": int(time.time()),
                    "longcode": "Multiplier Up",
                }
            }
        if "buy" in message:
            self.buy_calls.append(message)
            if self.buy_error is not None:
                raise self.buy_error
            return {
                "buy": {
                    "contract_id": self.contract_id,
                    "balance_after": 9998.0,
                    "buy_price": 1.0,
                    "transaction_id": 777777,
                }
            }
        if "sell" in message:
            self.sell_calls.append(message)
            self.portfolio = []
            return {"sell": {"sold_for": 1.25, "balance_after": 9999.25, "transaction_id": 888888}}
        if "cancel" in message:
            self.cancel_calls.append(message)
            self.portfolio = []
            return {"cancel": {"balance_after": 9999.0, "transaction_id": 888889}}
        if "contract_update" in message:
            self.contract_update_calls.append(message)
            return {"contract_update": {"limit_order": message.get("limit_order")}}
        return {}

    def fail(self, message: dict[str, Any]):
        if "buy" in message and self.buy_error is not None:
            self.buy_calls.append(message)
            raise self.buy_error
        raise RuntimeError("Provider connection closed.")


class ScriptedTransport(FakeTransport):
    def __init__(self, url, timeout, *, persistent=False, script=None):
        super().__init__(url, timeout, persistent=persistent)
        self.script = script

    def receive_text(self):
        message = self.sent[-1]
        result = self.script.respond(message)
        self.script.error_requests.append(message)
        return json.dumps({**result, "req_id": message.get("req_id")})


# ── REST auth, encryption and demo gating ─────────────────────────────────


def test_current_rest_auth_and_otp_demo_url():
    seen = {}

    class FakeResponse:
        def read(self):
            return json.dumps({"data": {"url": OTP_URL}}).encode()

    def fake_opener(request, timeout=None):
        seen["url"] = request.full_url
        seen["method"] = request.get_method()
        seen["headers"] = {k.lower(): v for k, v in request.header_items()}
        return FakeResponse()

    url = deriv_client.rest_request_otp(DEMO_TOKEN, DEMO_ACCOUNT_ID, app_id=APP_ID, opener=fake_opener)
    assert url == OTP_URL
    assert seen["url"] == f"{deriv_client.DERIV_ACCOUNTS_URL}/{DEMO_ACCOUNT_ID}/otp"
    assert seen["method"] == "POST"
    assert seen["headers"]["authorization"] == f"Bearer {DEMO_TOKEN}"
    assert seen["headers"]["deriv-app-id"] == APP_ID

    real_url = OTP_URL.replace("/ws/demo", "/ws/real")
    with pytest.raises(DerivError, match="Real-money"):
        deriv_client.validate_demo_otp_url(real_url)
    with pytest.raises(DerivError):
        deriv_client.validate_demo_otp_url("wss://evil.example/ws/demo?otp=x")

    ws = deriv_client._MiniWebSocket(OTP_URL, 2.0)
    assert ws.path == deriv_client.DERIV_DEMO_WS_PATH + "?otp=one-time-session-secret"


def test_encryption_is_keyed_per_user_and_tamper_detected():
    blob = encrypt_secret(DEMO_TOKEN, user_id=7, record_key="3")
    assert DEMO_TOKEN not in blob
    assert decrypt_secret(blob, user_id=7, record_key="3") == DEMO_TOKEN
    with pytest.raises(DerivTradingError, match="cannot be verified"):
        decrypt_secret(blob, user_id=8, record_key="3")
    with pytest.raises(DerivTradingError, match="cannot be verified"):
        decrypt_secret(blob[:-4] + "AAAA", user_id=7, record_key="3")


def test_connect_requires_auth_and_csrf_and_never_exposes_secrets(env):
    anon = TestClient(app)
    assert anon.get("/api/deriv-trading/status").status_code == 401
    assert anon.post("/api/deriv-trading/connect", json={"api_token": DEMO_TOKEN}).status_code == 401

    alice = env["alice"]
    no_csrf = alice.post("/api/deriv-trading/connect", json={"api_token": DEMO_TOKEN})
    assert no_csrf.status_code == 403

    body = _connect_demo(alice, pytest.MonkeyPatch())
    status = body
    assert status["connected"] is True
    assert status["account_type"] == "demo"
    assert status["demo_only"] is True
    assert status["live_trading_enabled"] is False
    assert status["real_account_execution"] == "disabled"
    assert status["masked_identifier"] == "VRTC••••6666"
    assert DEMO_TOKEN not in json.dumps(status)
    assert DEMO_ACCOUNT_ID not in json.dumps(status)
    assert OTP_URL not in json.dumps(status)

    rows = _conn_rows(env["tmp_path"])
    assert len(rows) == 1
    stored = " ".join(str(value) for value in rows[0].values())
    assert DEMO_TOKEN not in stored
    assert DEMO_ACCOUNT_ID not in stored
    assert OTP_URL not in stored
    assert decrypt_secret(rows[0]["token_enc"], user_id=env["alice_id"], record_key=str(rows[0]["id"])) == DEMO_TOKEN

    # Bob cannot see Alice's connection at all.
    assert env["bob"].get("/api/deriv-trading/status").json()["connected"] is False

    # Bob's disconnect cannot delete Alice's encrypted credential.
    assert _post(env["bob"], "/api/deriv-trading/disconnect").status_code == 200
    assert len(_conn_rows(env["tmp_path"])) == 1

    # Alice's disconnect stops automation and deletes her encrypted credential.
    assert _post(alice, "/api/deriv-trading/disconnect").status_code == 200
    assert _conn_rows(env["tmp_path"]) == []


def test_real_accounts_and_real_otp_urls_are_refused(env, monkeypatch):
    alice = env["alice"]

    def only_real(token, *, app_id=None, opener=None):
        return [{"account_id": "CR12345678", "account_type": "real", "status": "active", "currency": "USD"}]

    monkeypatch.setattr(deriv_client, "rest_get_accounts", only_real)
    response = _post(alice, "/api/deriv-trading/connect", {"api_token": DEMO_TOKEN})
    assert response.status_code == 403
    assert response.json()["detail"]["state"] == "real_account_rejected"
    assert _conn_rows(env["tmp_path"]) == []

    monkeypatch.setattr(deriv_client, "rest_get_accounts", _rest_accounts)
    monkeypatch.setattr(deriv_client, "rest_request_otp", lambda *a, **k: OTP_URL.replace("/ws/demo", "/ws/real"))
    response = _post(alice, "/api/deriv-trading/connect", {"api_token": DEMO_TOKEN})
    assert response.status_code == 403
    assert response.json()["detail"]["state"] == "real_account_rejected"
    assert _conn_rows(env["tmp_path"]) == []


def test_mode_and_live_fields_are_rejected(env, monkeypatch):
    alice = env["alice"]
    _connect_demo(alice, monkeypatch)
    rejected = alice.put(
        "/api/deriv-trading/settings",
        json={"mode": "live", "live_authorized": True},
        headers=_csrf(alice),
    )
    assert rejected.status_code == 422
    assert "Live/real trading is disabled" in rejected.text
    assert _post(alice, "/api/deriv-trading/connect", {"api_token": DEMO_TOKEN, "mode": "live"}).status_code == 422

    cap = alice.put("/api/deriv-trading/settings", json={"stake_usd": 50.0}, headers=_csrf(alice))
    assert cap.status_code == 400
    assert cap.json()["detail"]["state"] == "risk_cap_exceeded"
    assert DEMO_MAX_STAKE_USD == 10.0


def test_otp_session_requires_demo_url():
    session = DerivDemoSession(
        DEMO_TOKEN,
        app_id=APP_ID,
        account_id=DEMO_ACCOUNT_ID,
        rest_fn=lambda *a, **k: OTP_URL.replace("/ws/demo", "/ws/real"),
    )
    with pytest.raises(DerivTradingError, match="Real-money trading sessions are disabled"):
        session.connect()

    script = FakeDerivWebSocket()
    scripted_transport = lambda url, limit, **kw: ScriptedTransport(url, limit, script=script, **kw)  # noqa: E731
    with DerivDemoSession(
        DEMO_TOKEN,
        app_id=APP_ID,
        account_id=DEMO_ACCOUNT_ID,
        rest_fn=script.rest_otp,
        ws_factory=scripted_transport,
    ) as session:
        assert session.request({"balance": 1})["balance"]["balance"] == 9999.0
    assert script.urls == [OTP_URL]


# ── Order execution, strategy reuse, positions & history ──────────────────


def test_full_demo_cycle_uses_strategy_proposal_and_buy(env, monkeypatch):
    alice = env["alice"]
    _connect_demo(alice, monkeypatch)
    script = FakeDerivWebSocket()
    transport_factory = lambda url, limit, **kw: ScriptedTransport(url, limit, script=script, **kw)  # noqa: E731

    monkeypatch.setattr(deriv_client, "rest_request_otp", script.rest_otp)
    monkeypatch.setattr(deriv_trading.deriv_client, "request_candles", lambda *a, **k: _candles_result())
    monkeypatch.setattr(deriv_trading.deriv_client, "latest_public_tick", lambda *a, **k: _public_tick())
    monkeypatch.setattr(
        deriv_trading.mt5_strategy,
        "generate_signal",
        lambda *a, **k: _signal_dict("buy", "cycle-1"),
    )
    service = deriv_trading.get_deriv_demo_service(env["alice_id"])
    result = service.run_cycle(ws_factory=transport_factory)
    assert result["status"] == "order_placed"
    assert result["placed"] is True
    assert result["contract_id"] == 444444
    assert len(script.buy_calls) == 1
    buy = script.buy_calls[0]
    assert buy["buy"] == "proposal-1"
    assert buy["price"] == 1.0
    assert "chattrader_order" in buy["passthrough"]
    assert script.proposal_calls[0]["underlying_symbol"] == "R_50"
    assert script.proposal_calls[0]["contract_type"] == "MULTUP"
    assert script.proposal_calls[0]["limit_order"] == {"stop_loss": 0.5, "take_profit": 1.0}

    orders = _order_rows(env["tmp_path"])
    assert len(orders) == 1
    assert orders[0]["status"] == "open"
    assert orders[0]["contract_id"] == 444444
    assert orders[0]["proposal_id"] == "proposal-1"
    assert orders[0]["idempotency_key"] == buy["passthrough"]["chattrader_order"]

    # Duplicate signal is blocked before any second buy is sent.
    again = service.run_cycle(ws_factory=transport_factory)
    assert again["status"] == "duplicate_signal"
    assert len(script.buy_calls) == 1

    # Direct duplicate proposal/idempotency insertion is blocked by unique constraints.
    with pytest.raises(Exception):
        service._record_order(
            connection_id=1,
            proposal_id="proposal-1",
            idempotency_key="different-key",
            status="pending",
        )

    # All OTP URLs are demo-scoped.
    assert all(url.startswith("wss://api.derivws.com/trading/v1/options/ws/demo?otp=") for url in script.urls)


def test_real_strategy_engine_generates_signal_from_candles(env, monkeypatch):
    alice = env["alice"]
    _connect_demo(alice, monkeypatch)
    script = FakeDerivWebSocket()
    transport_factory = lambda url, limit, **kw: ScriptedTransport(url, limit, script=script, **kw)  # noqa: E731
    monkeypatch.setattr(deriv_client, "rest_request_otp", script.rest_otp)
    monkeypatch.setattr(deriv_client, "latest_public_tick", lambda *a, **k: _public_tick())

    # Oscillating uptrend: EMA9 > EMA21, RSI stays below 72, final close breaks swing high.
    closes = [100.0, 101.6, 100.9, 102.5, 101.8, 103.4, 102.7, 104.3, 103.6, 105.2,
              104.5, 106.1, 105.4, 107.0, 106.3, 107.9, 107.2, 108.8, 108.1, 109.7,
              109.0, 110.6, 109.9, 111.5, 110.8, 112.4, 111.7, 113.3, 112.6, 114.2,
              113.5, 115.1, 114.4, 116.0, 115.3, 116.9, 116.2, 117.8, 117.1, 119.4]
    now = int(time.time()) - 30
    epochs = list(range(now - (len(closes) - 1) * 60, now + 1, 60))
    frame = pd.DataFrame(
        {
            "open": [c - 0.2 for c in closes],
            "high": [c + 0.15 for c in closes],
            "low": [c - 0.4 for c in closes],
            "close": closes,
        },
        index=pd.to_datetime(epochs, unit="s", utc=True).tz_convert(None),
    )
    frame.index.name = "time"
    frame["volume"] = 0.0
    result = deriv_client.DerivCandleResult(frame=frame, requested_count=len(frame), received_count=len(frame))
    monkeypatch.setattr(deriv_trading.deriv_client, "request_candles", lambda *a, **k: result)

    service = deriv_trading.get_deriv_demo_service(env["alice_id"])
    outcome = service.run_cycle(ws_factory=transport_factory)
    assert outcome["status"] == "order_placed", outcome
    assert outcome["direction"] == "buy"
    assert "EMA9" in outcome["signal"]["reason"]


def test_stale_data_insufficient_balance_and_api_errors_block_orders(env, monkeypatch):
    alice = env["alice"]
    _connect_demo(alice, monkeypatch)
    script = FakeDerivWebSocket()
    transport_factory = lambda url, limit, **kw: ScriptedTransport(url, limit, script=script, **kw)  # noqa: E731
    monkeypatch.setattr(deriv_client, "rest_request_otp", script.rest_otp)
    monkeypatch.setattr(
        deriv_trading.mt5_strategy,
        "generate_signal",
        lambda *a, **k: _signal_dict("buy", "stale"),
    )
    service = deriv_trading.get_deriv_demo_service(env["alice_id"])

    monkeypatch.setattr(deriv_trading.deriv_client, "request_candles", lambda *a, **k: _candles_result(stale=True))
    monkeypatch.setattr(deriv_trading.deriv_client, "latest_public_tick", lambda *a, **k: _public_tick())
    assert service.run_cycle(ws_factory=transport_factory)["status"] == "stale_price"
    assert script.buy_calls == []

    monkeypatch.setattr(deriv_trading.deriv_client, "request_candles", lambda *a, **k: _candles_result())
    monkeypatch.setattr(deriv_trading.deriv_client, "latest_public_tick", lambda *a, **k: _public_tick(stale=True))
    assert service.run_cycle(ws_factory=transport_factory)["status"] == "stale_price"
    assert script.buy_calls == []

    monkeypatch.setattr(deriv_trading.deriv_client, "latest_public_tick", lambda *a, **k: _public_tick())

    class RateLimited(FakeDerivWebSocket):
        def respond(self, message):
            if "portfolio" in message:
                return {"error": {"code": "RateLimit", "message": "Too many requests"}, "msg_type": "error"}
            return super().respond(message)

    limited = RateLimited()
    limited_factory = lambda url, limit, **kw: ScriptedTransport(url, limit, script=limited, **kw)  # noqa: E731
    result = service.run_cycle(ws_factory=limited_factory)
    assert result["status"] == "error"
    assert "limit" in result["error"].lower()
    assert limited.buy_calls == []

    monkeypatch.setattr(deriv_trading.deriv_client, "latest_public_tick", lambda *a, **k: _public_tick(stale=True))
    with pytest.raises(DerivTradingError) as raised:
        service.latest_quote("R_50")
    assert raised.value.state == "stale_price"
    assert DEMO_TOKEN not in str(raised.value)


def test_ambiguous_buy_reconciles_from_statement_without_resend(env, monkeypatch):
    alice = env["alice"]
    _connect_demo(alice, monkeypatch)
    now = int(time.time())
    script = FakeDerivWebSocket(
        buy_error=RuntimeError("Provider connection closed."),
        statement_buys=[
            {
                "action_type": "buy",
                "contract_id": 555555,
                "shortcode": "MULTUP_R_50_100x_5m",
                "amount": 1.0,
                "transaction_time": now,
            }
        ],
    )
    transport_factory = lambda url, limit, **kw: ScriptedTransport(url, limit, script=script, **kw)  # noqa: E731
    monkeypatch.setattr(deriv_client, "rest_request_otp", script.rest_otp)
    monkeypatch.setattr(deriv_trading.deriv_client, "request_candles", lambda *a, **k: _candles_result())
    monkeypatch.setattr(deriv_trading.deriv_client, "latest_public_tick", lambda *a, **k: _public_tick())
    monkeypatch.setattr(
        deriv_trading.mt5_strategy,
        "generate_signal",
        lambda *a, **k: _signal_dict("buy", "ambiguous"),
    )
    service = deriv_trading.get_deriv_demo_service(env["alice_id"])
    service._default_rest_fn = script.rest_otp
    service._default_ws_factory = transport_factory
    outcome = service.run_cycle(ws_factory=transport_factory)
    assert outcome["status"] == "reconciled"
    assert outcome["contract_id"] == 555555
    assert len(script.buy_calls) == 1  # exactly one buy attempt, never auto-resent

    # Uncertain outcome with no matching statement also never resends.
    script2 = FakeDerivWebSocket(buy_error=RuntimeError("Provider connection closed."), proposal_id="proposal-2")
    factory2 = lambda url, limit, **kw: ScriptedTransport(url, limit, script=script2, **kw)  # noqa: E731
    monkeypatch.setattr(
        deriv_trading.mt5_strategy,
        "generate_signal",
        lambda *a, **k: _signal_dict("buy", "uncertain"),
    )
    uncertain = service.run_cycle(ws_factory=factory2)
    assert uncertain["status"] == "uncertain_order"
    assert len(script2.buy_calls) == 1
    assert any(row["status"] == "failed_uncertain" for row in _order_rows(env["tmp_path"]))


def test_sync_positions_history_close_and_limit_orders(env, monkeypatch):
    alice = env["alice"]
    _connect_demo(alice, monkeypatch)
    open_contract = {
        "contract_id": 444444,
        "contract_type": "MULTUP",
        "underlying_symbol": "R_50",
        "buy_price": 1.0,
        "is_valid_to_sell": 1,
        "is_valid_to_cancel": 0,
        "bid_price": 1.3,
        "profit": 0.3,
    }
    closed_row = {
        "contract_id": 333333,
        "underlying_symbol": "R_50",
        "contract_type": "MULTUP",
        "buy_price": 1.0,
        "sell_price": 1.2,
        "profit": 0.2,
        "status": "won",
        "purchase_time": int(time.time()) - 100,
        "sell_time": int(time.time()) - 60,
    }
    script = FakeDerivWebSocket(portfolio=[open_contract], profit_table=[closed_row])
    transport_factory = lambda url, limit, **kw: ScriptedTransport(url, limit, script=script, **kw)  # noqa: E731
    monkeypatch.setattr(deriv_client, "rest_request_otp", script.rest_otp)
    service = deriv_trading.get_deriv_demo_service(env["alice_id"])
    service._default_rest_fn = script.rest_otp
    service._default_ws_factory = transport_factory

    sync = _post(alice, "/api/deriv-trading/sync")
    assert sync.status_code == 200, sync.text
    assert sync.json()["balance"] == 9999.0
    assert sync.json()["positions"][0]["contract_id"] == 444444
    assert sync.json()["history"][0]["profit"] == 0.2

    limit = _post(alice, "/api/deriv-trading/limit-orders", {"contract_id": 444444, "stop_loss": 0.5, "take_profit": 1.2})
    assert limit.status_code == 200, limit.text
    assert len(script.contract_update_calls) == 1
    assert script.contract_update_calls[0]["limit_order"] == {"stop_loss": 0.5, "take_profit": 1.2}

    closed = _post(alice, "/api/deriv-trading/close", {"contract_id": 444444})
    assert closed.status_code == 200, closed.text
    assert closed.json()["action"] == "sell"
    assert len(script.sell_calls) == 1
    assert script.sell_calls[0]["price"] == 0

    # Cancel path for non-sellable contracts.
    script.portfolio = [{**open_contract, "contract_id": 444445, "is_valid_to_sell": 0, "is_valid_to_cancel": 1}]
    cancelled = _post(alice, "/api/deriv-trading/close", {"contract_id": 444445})
    assert cancelled.status_code == 200
    assert cancelled.json()["action"] == "cancel"
    assert len(script.cancel_calls) == 1

    history = alice.get("/api/deriv-trading/history").json()
    assert history["source"] == "Deriv DEMO account (broker-confirmed)"
    assert history["transactions"][0]["contract_id"] == 333333
    assert isinstance(history["orders"], list)


# ── Engine control and emergency stop ────────────────────────────────────


def test_emergency_stop_blocks_orders_and_start(env, monkeypatch):
    alice = env["alice"]
    _connect_demo(alice, monkeypatch)
    script = FakeDerivWebSocket()
    transport_factory = lambda url, limit, **kw: ScriptedTransport(url, limit, script=script, **kw)  # noqa: E731
    monkeypatch.setattr(deriv_client, "rest_request_otp", script.rest_otp)
    monkeypatch.setattr(deriv_trading.deriv_client, "request_candles", lambda *a, **k: _candles_result())
    monkeypatch.setattr(deriv_trading.deriv_client, "latest_public_tick", lambda *a, **k: _public_tick())
    monkeypatch.setattr(
        deriv_trading.mt5_strategy,
        "generate_signal",
        lambda *a, **k: _signal_dict("buy", "emergency"),
    )
    service = deriv_trading.get_deriv_demo_service(env["alice_id"])

    stopped = _post(alice, "/api/deriv-trading/emergency-stop", {"close_positions": False})
    assert stopped.status_code == 200
    assert stopped.json()["emergency_stop"] is True
    assert stopped.json()["connection_state"] == "emergency_stopped"
    assert stopped.json()["running"] is False

    assert _post(alice, "/api/deriv-trading/start").status_code == 409
    assert service.run_cycle(ws_factory=transport_factory)["status"] == "emergency_stopped"
    assert script.buy_calls == []

    cleared = _post(alice, "/api/deriv-trading/clear-emergency-stop")
    assert cleared.status_code == 200
    assert cleared.json()["emergency_stop"] is False
    assert cleared.json()["running"] is False
    assert cleared.json()["engine_state"] == "paused"

    started = _post(alice, "/api/deriv-trading/start")
    assert started.status_code == 200
    assert started.json()["running"] is True
    assert _post(alice, "/api/deriv-trading/stop").json()["running"] is False
    deriv_trading.shutdown_deriv_demo_services()


def test_ws_bucket_pacing_honors_deriv_rate_limits(monkeypatch):
    pacer = deriv_trading._BucketPacer()
    sleeps: list[float] = []
    monkeypatch.setattr(deriv_trading.time, "sleep", lambda seconds: sleeps.append(seconds))

    assert pacer.for_message({"portfolio": 1}) == ("slow", 30)
    assert pacer.for_message({"statement": 1}) == ("slow", 30)
    assert pacer.for_message({"proposal": 1, "amount": 1}) == ("trading", 80)
    assert pacer.for_message({"buy": "proposal-1"}) == ("trading", 80)
    assert pacer.for_message({"balance": 1}) == ("fast", 220)

    for _ in range(31):
        pacer.before("slow", 30)
    assert len(sleeps) == 1 and sleeps[0] > 0
    assert deriv_trading._REST_OTP_PER_MINUTE == 80
