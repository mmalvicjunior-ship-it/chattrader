"""End-to-end onboarding -> workspace -> automated paper bot -> history tests.

The whole flow is exercised through the public HTTP API with:

* isolated temporary auth/user databases (real production/local data is never
  touched),
* fake provider probes for onboarding (no network, terminal or bridge), and
* a genuine Deriv-shaped candle fixture (zero volume, as Deriv publishes)
  processed by the real bot analysis pipeline (no mocked indicators).

The bot worker runs for real against the signed-in user's own services, so
this proves the per-user routing in ``/api/bot/*`` rather than the legacy
test singleton.
"""

from __future__ import annotations

import contextlib
import time

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import app.services.bot_trading as bot_service
from app.auth import csrf_cookie_name, reset_auth_state
from app.data import MarketData
from app.integrations.provider_registry import PROVIDERS
from app.main import app
from app.services.provider_connections import reset_provider_connection_state
from app.services.user_onboarding import reset_user_onboarding_state
from app.services.user_services import clear_user_services, shutdown_user_services

pytestmark = pytest.mark.real_auth

STRONG_SECRET = "integration-test-secret-0123456789abcdef"
PASSWORD = "correct-horse-battery"
ONBOARDING_IDS = ["deriv", "kraken", "metatrader-4", "metatrader-5", "yahoo-finance"]


def _deriv_uptrend_frame() -> pd.DataFrame:
    """Genuine uptrend candles in Deriv shape: OHLC with zero volume."""
    count = 90
    closes: list[float] = []
    price = 100.0
    for _ in range(count):
        price *= 1.01
        closes.append(price)
    opens = [closes[0] * 0.999] + closes[:-1]
    highs = [max(open_, close) * 1.002 for open_, close in zip(opens, closes)]
    lows = [min(open_, close) * 0.998 for open_, close in zip(opens, closes)]
    volumes = [0.0] * count  # Deriv publishes no volume for these instruments
    end = pd.Timestamp.now(tz="UTC").normalize() - pd.Timedelta(days=2)
    index = pd.date_range(end=end, periods=count, freq="1D", tz="UTC")
    return pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes},
        index=index,
    )


def _next_candle(frame: pd.DataFrame, fraction: float) -> pd.DataFrame:
    """Advance the fixture by one completed candle closing ``fraction`` away."""
    changed = frame.iloc[1:].copy(deep=True)
    last = changed.iloc[-1].copy()
    last["close"] = float(last["close"]) * (1.0 + fraction)
    last["high"] = max(float(last["high"]), float(last["close"]))
    last["low"] = min(float(last["low"]), float(last["close"]))
    last.name = changed.index[-1] + pd.Timedelta(minutes=1)
    changed.iloc[-1] = last
    changed.index = list(changed.index[:-1]) + [last.name]
    return changed


@pytest.fixture
def workflow(tmp_path, monkeypatch):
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
        "BOT_EXECUTION_MODE",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_auth_state()
    reset_provider_connection_state()
    reset_user_onboarding_state()
    clear_user_services()

    # Fake onboarding probes: state-free snapshots per provider.
    control = {
        provider_id: {
            "status": "not_tested",
            "detail": f"Fake: {provider_id} has not been verified in this process.",
            "last_success_at": None,
            "last_error": None,
        }
        for provider_id in ONBOARDING_IDS
    }
    for provider_id in ("metatrader-4", "metatrader-5"):
        control[provider_id].update(
            {
                "status": "unavailable",
                "detail": f"Fake: no local terminal answers for {provider_id}.",
                "last_error": "local terminal unavailable",
            }
        )
    probe_calls: list[str] = []

    def snapshot(provider_id: str) -> dict:
        provider = PROVIDERS[provider_id]
        base = dict(control[provider_id])
        base.update(
            {
                "provider_id": provider_id,
                "provider": provider.descriptor.name,
                # Mirror the real registry snapshots so /api/providers can
                # validate these fakes exactly like genuine providers.
                "readiness": provider.descriptor.readiness,
                "role": provider.descriptor.role,
                "visible": provider.descriptor.visible,
                "implemented": provider.descriptor.implemented,
                "capabilities": dict(provider.descriptor.capabilities),
                "connection_type": provider.descriptor.connection_type,
                "supported_symbols": dict(provider.descriptor.supported_symbols),
                "default_symbol": provider.descriptor.default_symbol,
            }
        )
        return base

    def make_test(provider_id: str):
        def fake_test_connection() -> dict:
            probe_calls.append(provider_id)
            return snapshot(provider_id)

        return fake_test_connection

    for provider_id in ONBOARDING_IDS:
        provider = PROVIDERS[provider_id]
        monkeypatch.setattr(
            provider, "status_snapshot", lambda pid=provider_id: snapshot(pid)
        )
        monkeypatch.setattr(provider, "test_connection", make_test(provider_id))

    # Fake bot market data: always serves the holder frame and records exactly
    # which provider the bot asked for (must stay "deriv" throughout).
    market = {"frame": _deriv_uptrend_frame(), "calls": []}

    def fake_get_ohlcv(symbol, interval, range_, *, allow_demo=True, provider="deriv"):
        market["calls"].append(
            {"symbol": symbol, "interval": interval, "range": range_, "provider": provider}
        )
        return MarketData(
            frame=market["frame"].copy(deep=True),
            source="live",
            provider="Deriv",
            symbol=symbol,
            provider_symbol=symbol,
            provider_status="ok",
            provider_error=None,
            completeness_known=True,
        )

    monkeypatch.setattr(bot_service, "get_ohlcv", fake_get_ohlcv)

    try:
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
            yield {
                "alice": alice,
                "bob": bob,
                "alice_id": int(alice_register.json()["user"]["id"]),
                "bob_id": int(bob_register.json()["user"]["id"]),
                "tmp_path": tmp_path,
                "control": control,
                "probe_calls": probe_calls,
                "market": market,
            }
    finally:
        # Stop any bot worker before the monkeypatches are undone so no thread
        # can call the real market-data layer after the test.
        try:
            shutdown_user_services()
        except Exception:
            pass
        reset_auth_state()
        reset_provider_connection_state()
        reset_user_onboarding_state()
        clear_user_services()


def _csrf(client: TestClient) -> dict[str, str]:
    token = client.cookies.get(csrf_cookie_name())
    return {"X-CSRF-Token": token} if token else {}


def _connected_control(control: dict, provider_id: str) -> None:
    control[provider_id].update(
        {
            "status": "connected",
            "detail": "Fake: verified with a real read-only request.",
            "last_success_at": "2026-12-12T12:00:00+00:00",
            "last_error": None,
        }
    )


def _platform(payload: dict, provider_id: str) -> dict:
    by_id = {item["provider_id"]: item for item in payload["platforms"]}
    assert provider_id in by_id
    return by_id[provider_id]


def _bot_status(client: TestClient) -> dict:
    response = client.get("/api/bot/status")
    assert response.status_code == 200
    return response.json()


def _wait_until(predicate, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return predicate()


def test_onboarding_to_deriv_bot_to_history_workflow(workflow):
    alice = workflow["alice"]
    bob = workflow["bob"]
    control = workflow["control"]
    market = workflow["market"]

    # -- 1. Onboarding: Deriv verifies, then a failed MT5 attempt must not
    #       invalidate the successful Deriv connection.
    _connected_control(control, "deriv")
    deriv_connect = alice.post(
        "/api/onboarding/connect",
        json={"provider_id": "deriv"},
        headers=_csrf(alice),
    )
    assert deriv_connect.status_code == 200
    assert deriv_connect.json()["connected"] is True
    assert deriv_connect.json()["platform"]["onboarding_state"] == "connected"
    assert deriv_connect.json()["platform"]["market_data_state"] == "available"

    mt5_connect = alice.post(
        "/api/onboarding/connect",
        json={"provider_id": "metatrader-5"},
        headers=_csrf(alice),
    )
    assert mt5_connect.status_code == 200
    assert mt5_connect.json()["connected"] is False
    assert "still active" in mt5_connect.json()["detail"]
    assert "setup remains complete" in mt5_connect.json()["detail"]

    onboarding = alice.get("/api/onboarding").json()
    assert onboarding["status"] == "completed"
    assert onboarding["connected_provider_id"] == "deriv"
    assert _platform(onboarding, "deriv")["onboarding_state"] == "connected"
    assert _platform(onboarding, "metatrader-5")["onboarding_state"] == (
        "requires_configuration"
    )

    # Cold snapshot (simulated restart): the saved Deriv verification remains
    # verified and market data is not reported unavailable merely because this
    # process has not re-checked yet; the detail says so plainly.
    control["deriv"].update(
        {
            "status": "not_tested",
            "detail": "Fake: has not been verified in this server process.",
            "last_success_at": None,
            "last_error": None,
        }
    )
    cold = alice.get("/api/onboarding").json()
    cold_deriv = _platform(cold, "deriv")
    assert cold["status"] == "completed"
    assert cold_deriv["onboarding_state"] == "connected"
    assert cold_deriv["provider_status"] == "not_tested"
    assert cold_deriv["market_data_state"] == "available"
    assert "has not re-checked" in cold_deriv["detail"]
    _connected_control(control, "deriv")  # warm again for the workspace checks

    # -- 2. Workspace provider directory: Deriv exposes R50 natively.
    directory = alice.get("/api/providers")
    assert directory.status_code == 200
    deriv_descriptor = next(
        item for item in directory.json()["providers"] if item["id"] == "deriv"
    )
    assert deriv_descriptor["supported_symbols"]["R50"] == "R_50"
    assert deriv_descriptor["default_symbol"] == "R50"
    deriv_status = alice.get("/api/providers/deriv")
    assert deriv_status.status_code == 200
    assert deriv_status.json()["status"] == "connected"

    # -- 3. Automated bot: start (idempotent), analyse, enter automatically.
    start_payload = {
        "symbol": "R50",
        "interval": "1d",
        "range": "6mo",
        "provider": "deriv",
    }
    started = alice.post("/api/bot/start", json=start_payload, headers=_csrf(alice))
    assert started.status_code == 200
    started_body = started.json()
    assert started_body["status"] in ("Starting", "Running")
    assert started_body["session"]["symbol"] == "R50"
    assert started_body["session"]["provider"] == "deriv"
    session_id = started_body["session"]["id"]

    duplicate = alice.post("/api/bot/start", json=start_payload, headers=_csrf(alice))
    assert duplicate.status_code == 200
    assert duplicate.json()["session"]["id"] == session_id  # no duplicate worker

    assert _wait_until(
        lambda: _bot_status(alice)["session"]
        and _bot_status(alice)["session"]["entries"] == 1
    )
    opened = _bot_status(alice)
    assert opened["status"] == "Running"
    assert opened["session"]["id"] == session_id
    signal = opened["session"]["last_signal"]
    assert signal["action"] == "buy"
    assert signal["score"] >= signal["required_score"]
    assert signal["candle_complete"] is True
    # Zero-volume Deriv candles: volume is excluded, never counted as confirmed.
    assert signal["volume_status"] == "unavailable"
    entry_price = float(market["frame"]["close"].iloc[-1])
    assert opened["session"]["stop_loss_price"] == pytest.approx(entry_price * 0.99)
    assert opened["session"]["take_profit_price"] == pytest.approx(entry_price * 1.02)
    assert [item["symbol"] for item in opened["open_positions"]] == ["R50"]
    buys = [t for t in opened["account"]["trades"] if t["side"] == "buy"]
    assert len(buys) == 1
    assert buys[0]["price"] == pytest.approx(entry_price)

    # The bot only ever asked the selected provider, for the selected symbol.
    assert market["calls"]
    assert all(call["provider"] == "deriv" for call in market["calls"])
    assert any(
        call["symbol"] == "R50" and call["interval"] == "1d"
        for call in market["calls"]
    )

    # Bob is fully isolated: no session, no trades, pristine virtual cash.
    bob_status = _bot_status(bob)
    assert bob_status["status"] == "Stopped"
    assert bob_status["session"] is None
    assert bob_status["account"]["trades"] == []
    assert bob_status["account"]["cash"] == pytest.approx(10000.0)
    assert bob.get("/api/bot/history").json()["count"] == 0

    # -- 4. Pause blocks the exit candle; resume continues the same session.
    paused = alice.post("/api/bot/pause", headers=_csrf(alice))
    assert paused.status_code == 200
    assert paused.json()["status"] == "Paused"
    assert paused.json()["session"]["id"] == session_id

    market["frame"] = _next_candle(market["frame"], -0.012)
    time.sleep(6.0)  # longer than one 5s poll: a paused bot must not exit yet
    still_open = _bot_status(alice)
    assert still_open["session"]["exits"] == 0
    assert still_open["open_positions"]

    resumed = alice.post("/api/bot/resume", headers=_csrf(alice))
    assert resumed.status_code == 200
    assert resumed.json()["session"]["id"] == session_id
    assert _wait_until(
        lambda: _bot_status(alice)["session"]["exits"] == 1
    )

    closed = _bot_status(alice)
    assert closed["open_positions"] == []
    assert len(closed["completed_trades"]) == 1
    assert "Stop-loss" in closed["completed_trades"][0]["explanation"]
    assert closed["session"]["stop_loss_price"] is None
    assert closed["session"]["take_profit_price"] is None

    # -- 5. Accounting reconciles against the recorded fills.
    buy = next(t for t in closed["account"]["trades"] if t["side"] == "buy")
    sell = next(t for t in closed["account"]["trades"] if t["side"] == "sell")
    expected_realized = (float(sell["price"]) - float(buy["price"])) * float(
        buy["quantity"]
    )
    assert float(sell["realized_pnl"]) == pytest.approx(expected_realized, abs=1e-4)
    assert closed["realized_pnl"] == pytest.approx(expected_realized, abs=1e-4)
    assert closed["account"]["total_realized_pnl"] == pytest.approx(
        expected_realized, abs=1e-4
    )
    assert closed["account"]["cash"] == pytest.approx(
        10000.0 + expected_realized, abs=0.05
    )
    assert closed["current_equity"] == pytest.approx(closed["account"]["cash"], abs=0.05)
    assert closed["account"]["positions"] == []

    # -- 6. Stop archives the session; History then records the completed
    #       automated cycle for Alice only.
    stopped = alice.post("/api/bot/stop", headers=_csrf(alice))
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "Stopped"
    assert stopped.json()["session"]["id"] == session_id

    history = alice.get("/api/bot/history")
    assert history.status_code == 200
    history_body = history.json()
    assert history_body["count"] == 1
    recorded = history_body["sessions"][0]
    assert recorded["id"] == session_id
    assert recorded["provider"] == "deriv"
    assert recorded["symbol"] == "R50"
    assert recorded["entries"] == 1
    assert recorded["exits"] == 1
    activity_types = [item["type"] for item in history_body["activity"]]
    assert "entry" in activity_types
    assert "exit" in activity_types
    assert bob.get("/api/bot/history").json()["count"] == 0

    # -- 7. The stopped state is clean and session-preserving: no late trades.
    assert _bot_status(alice)["status"] == "Stopped"
    assert _bot_status(alice)["session"]["id"] == session_id
    trades_after_stop = _bot_status(alice)["account"]["trades"]
    time.sleep(1.0)
    assert _bot_status(alice)["account"]["trades"] == trades_after_stop
