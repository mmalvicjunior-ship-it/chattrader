"""MetaTrader 5 automated trading tests (verified bridge, no real money).

A fake MetaQuotes-compatible Python bridge stands in for a locally running MT5
terminal. These tests verify account/identity/mode checks, candle freshness,
signals, position sizing, mandatory stops, broker-confirmed execution, duplicate
protection, risk limits, emergency stop, connection recovery and complete
separation from paper-trading balances. No broker or network endpoint is called.
"""

from __future__ import annotations

import math
import time
from types import SimpleNamespace

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.auth import csrf_cookie_name, reset_auth_state
from app.main import app
from app.services import mt5_automation, mt5_strategy, mt5_trading as trading
from app.services.paper_storage import connect
from app.services.paper_trading import PaperTradingAccount
from app.services.user_services import clear_user_services

pytestmark = pytest.mark.real_auth

STRONG_SECRET = "mt5-trading-test-secret-0123456789abcd"
PASSWORD = "correct-horse-battery"
SYMBOL = "EURUSD"
MAGIC = 20261224


class FakeMT5:
    """Minimal MetaTrader5-shaped bridge with broker-side confirmation."""

    TIMEFRAME_M15 = 2
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    TRADE_ACTION_DEAL = 1
    ORDER_TIME_GTC = 0
    ORDER_FILLING_IOC = 1
    TRADE_RETCODE_DONE = 10009
    TRADE_RETCODE_PLACED = 10008
    MAX_DEVIATION = 20

    def __init__(
        self,
        *,
        direction: str = "buy",
        trade_mode: int = trading.ACCOUNT_TRADE_MODE_DEMO,
        login: int = 123456,
        server: str = "TestBroker-Demo",
        equity: float = 100000.0,
        trade_allowed: bool = True,
    ) -> None:
        self.direction = direction
        self.trade_mode = trade_mode
        self.login = login
        self.server = server
        self.equity = equity
        self.trade_allowed = trade_allowed
        self.initialized = 0
        self.shutdowns = 0
        self.fail_next_initialize = False
        self.fail_next_account_info = False
        self.reject_order = False
        self.omit_deal = False
        self.stale_tick = False
        self.positions: list[dict] = []
        self.deals: list[dict] = []
        self._next_ticket = 900001
        self.now = int(time.time())
        self.step = 900

    def initialize(self) -> bool:
        self.initialized += 1
        if self.fail_next_initialize:
            self.fail_next_initialize = False
            return False
        return True

    def shutdown(self) -> None:
        self.shutdowns += 1

    def last_error(self) -> tuple[int, str]:
        return (-10005, "test terminal error")

    def account_info(self):
        if self.fail_next_account_info:
            self.fail_next_account_info = False
            raise RuntimeError("temporary terminal disconnect")
        return SimpleNamespace(
            login=self.login,
            name="Test Trader",
            server=self.server,
            company="Test Broker",
            currency="USD",
            trade_mode=self.trade_mode,
            balance=self.equity,
            equity=self.equity,
            margin=0.0,
            free_margin=self.equity,
            leverage=100,
            trade_allowed=self.trade_allowed,
        )

    def symbol_select(self, symbol: str, enable: bool) -> bool:
        return symbol == SYMBOL and bool(enable)

    def symbol_info(self, symbol: str):
        if symbol != SYMBOL:
            return None
        return SimpleNamespace(
            digits=5,
            point=0.00001,
            volume_min=0.01,
            volume_max=100.0,
            volume_step=0.01,
            trade_stops_level=0,
            trade_tick_size=0.00001,
            trade_tick_value=1.0,
            trade_mode=3,
        )

    def symbol_info_tick(self, symbol: str):
        if symbol != SYMBOL:
            return None
        close = 104.59 if self.direction == "buy" else 115.41
        return SimpleNamespace(
            bid=close - 0.01,
            ask=close + 0.01,
            time=self.now - (7200 if self.stale_tick else 2),
        )

    def candles(self, count: int = 120) -> list[dict]:
        total = max(60, int(count))
        t0 = self.now - total * self.step
        tail_start = total - 60
        baseline = 100.0 if self.direction == "buy" else 120.0
        rows = []
        for i in range(total):
            if i < tail_start:
                close = baseline
                high, low = close + 0.18, close - 0.18
                open_ = close
            else:
                j = i - tail_start
                if self.direction == "buy":
                    base = 100.0 + j * 0.06
                    wobble = 0.35 * math.sin(j * 1.7)
                    close = base + wobble + (1.0 + 0.2 * (j - 56) if j >= 56 else 0.0)
                    open_ = close - 0.05
                else:
                    base = 120.0 - j * 0.06
                    wobble = 0.35 * math.sin(j * 1.7)
                    close = base - wobble - (1.0 + 0.2 * (j - 56) if j >= 56 else 0.0)
                    open_ = close + 0.05
                high, low = close + 0.18, close - 0.18
            rows.append(
                {
                    "time": t0 + i * self.step,
                    "open": open_,
                    "high": high,
                    "low": low,
                    "close": close,
                    "tick_volume": 100,
                }
            )
        return rows

    def copy_rates_from_pos(self, symbol: str, timeframe: int, start: int, count: int):
        return self.candles(count)

    def positions_get(self):
        return list(self.positions)

    def history_deals_get(self, start: int, end: int):
        return [deal for deal in self.deals if start <= deal["time"] <= end]

    def order_send(self, request: dict):
        if self.reject_order:
            return SimpleNamespace(retcode=10016, deal=0, order=0, login=self.login, comment="Invalid volume")
        ticket = self._next_ticket
        self._next_ticket += 1
        if not self.omit_deal:
            self.deals.append(
                {
                    "ticket": ticket + 1,
                    "order": ticket,
                    "position_id": ticket + 2,
                    "symbol": request["symbol"],
                    "volume": request["volume"],
                    "magic": request["magic"],
                    "comment": request["comment"],
                    "price": request["price"],
                    "time": self.now,
                    "entry": 0,
                    "profit": 0.0,
                    "swap": 0.0,
                    "commission": 0.0,
                }
            )
            self.positions.append(
                {
                    "ticket": ticket + 2,
                    "symbol": request["symbol"],
                    "magic": request["magic"],
                    "type": request["type"],
                    "sl": request["sl"],
                    "tp": request["tp"],
                    "volume": request["volume"],
                }
            )
        return SimpleNamespace(
            retcode=10009, deal=ticket + 1, order=ticket, login=self.login, comment="Done"
        )


@pytest.fixture
def paper_db(tmp_path):
    return tmp_path / "paper.sqlite3"


@pytest.fixture
def client(tmp_path, monkeypatch, paper_db):
    monkeypatch.setenv("AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("USER_DATA_ROOT", str(tmp_path / "users"))
    monkeypatch.setenv("AUTH_SECRET", STRONG_SECRET)
    monkeypatch.setenv("PAPER_TRADING_DB_PATH", str(paper_db))
    for name in ("APP_ENV", "ENVIRONMENT", "DATABASE_URL", "MT5_EXPECTED_LOGIN", "MT5_EXPECTED_SERVER"):
        monkeypatch.delenv(name, raising=False)
    reset_auth_state()
    clear_user_services()
    # Seed a paper balance to prove MT5 execution never touches virtual cash.
    PaperTradingAccount(db_path=paper_db).snapshot()
    with TestClient(app) as test_client:
        yield test_client
    reset_auth_state()
    clear_user_services()


def _register(client: TestClient) -> None:
    response = client.post(
        "/api/auth/register", json={"email": "mt5trader@example.com", "password": PASSWORD}
    )
    assert response.status_code == 201, response.text


def _csrf(client: TestClient) -> dict[str, str]:
    token = client.cookies.get(csrf_cookie_name())
    return {"X-CSRF-Token": token} if token else {}


def _configure(mt5: FakeMT5, db_path, *, mode: str = "demo", **overrides):
    settings, runtime = trading._load_state(1, db_path=db_path, postgres=False)
    data = {
        **settings.to_dict(),
        "mode": mode,
        "symbol": SYMBOL,
        "timeframe": "15m",
        "magic": MAGIC,
        "expected_login": mt5.login,
        "expected_server": mt5.server,
    }
    data.update(overrides)
    updated = trading.TradingSettings(**data)
    trading.save_state(1, updated, runtime, db_path=db_path, postgres=False)
    return updated


def _paper_cash(db_path) -> float:
    with connect(db_path, postgres=False) as connection:
        row = connection.execute("SELECT cash FROM account_state WHERE id = 1").fetchone()
    return float(row["cash"]) if row else 0.0


def test_account_and_symbol_verification_and_recovery(tmp_path):
    db_path = tmp_path / "paper.sqlite3"
    mt5 = FakeMT5()
    account = trading.read_account(mt5)
    assert account.login == 123456
    assert account.is_demo is True
    assert account.balance == 100000.0
    spec = trading.read_symbol(mt5, SYMBOL)
    assert spec.bid < spec.ask
    frame = trading.completed_candles(mt5, SYMBOL, "15m")
    assert len(frame) >= 30
    assert int(frame.iloc[-1]["time"]) <= mt5.now - mt5.step

    mt5.stale_tick = True
    with pytest.raises(trading.MT5TradingError) as stale:
        trading.read_symbol(mt5, SYMBOL)
    assert stale.value.code == "stale_price"
    mt5.stale_tick = False

    mt5.fail_next_account_info = True
    recovered = trading.read_account(mt5)
    assert recovered.login == 123456
    assert mt5.shutdowns == 1

    mt5.fail_next_initialize = True
    with pytest.raises(trading.MT5TradingError) as unavailable:
        trading.read_account(mt5)
    assert unavailable.value.code == "terminal_unavailable"


def test_mode_and_identity_gates(tmp_path):
    settings, _ = trading._load_state(1, db_path=tmp_path / "p.sqlite3", postgres=False)
    demo = trading.read_account(FakeMT5(trade_mode=trading.ACCOUNT_TRADE_MODE_DEMO))
    real = trading.read_account(FakeMT5(trade_mode=trading.ACCOUNT_TRADE_MODE_REAL))
    trading.verify_mode(demo, settings)
    with pytest.raises(trading.MT5TradingError) as err:
        trading.verify_mode(real, settings)
    assert err.value.code == "demo_mode_requires_demo_account"

    live = trading.TradingSettings(
        **{**settings.to_dict(), "mode": "live", "live_authorized": True}
    )
    trading.verify_mode(real, live)
    with pytest.raises(trading.MT5TradingError) as err:
        trading.verify_mode(demo, live)
    assert err.value.code == "live_mode_requires_real_account"

    unauthorized = trading.TradingSettings(**{**settings.to_dict(), "mode": "live"})
    with pytest.raises(trading.MT5TradingError) as err:
        trading.verify_mode(real, unauthorized)
    assert err.value.code == "live_authorization_required"

    wrong_login = trading.TradingSettings(**{**live.to_dict(), "expected_login": 999})
    with pytest.raises(trading.MT5TradingError) as err:
        trading.verify_mode(real, wrong_login)
    assert err.value.code == "account_mismatch"


@pytest.mark.parametrize("direction,side", [("buy", "buy"), ("sell", "sell")])
def test_demo_order_execution_requires_broker_confirmation(tmp_path, direction, side):
    db_path = tmp_path / "paper.sqlite3"
    mt5 = FakeMT5(direction=direction)
    PaperTradingAccount(db_path=db_path).snapshot()
    settings = _configure(mt5, db_path)
    result = mt5_automation.run_trading_cycle(1, mt5=mt5, db_path=db_path, postgres=False)
    assert result["status"] == "executed", result
    assert result["mode"] == "demo"
    assert result["side"] == side
    assert result["broker_confirmed"] is True
    assert result["stop_loss"] != result["entry_price"]
    assert result["take_profit"] != result["entry_price"]
    assert (result["take_profit"] > result["entry_price"] > result["stop_loss"]) == (side == "buy")
    assert result["deal_ticket"] > 0
    assert len(mt5.deals) == 1
    assert _paper_cash(db_path) == 10000.0  # untouched virtual default

    history = mt5_automation.get_history(1, db_path=db_path, postgres=False)
    assert len(history["signals"]) == 1
    assert len(history["executions"]) == 1
    assert history["executions"][0]["status"] == "confirmed"
    assert "EMA" in history["signals"][0]["reason"]

    # Duplicate signal on the same completed candle cannot place another order.
    second = mt5_automation.run_trading_cycle(1, mt5=mt5, db_path=db_path, postgres=False)
    assert second["status"] == "duplicate_signal"
    assert len(mt5.deals) == 1

    stats = trading.performance_stats(mt5, magic=MAGIC, account=trading.read_account(mt5))
    assert stats["closed_trades"] == 0
    assert stats["net_realized_profit"] == 0.0
    assert stats["win_rate_percent"] == 0.0


def test_rejected_and_unconfirmed_orders_record_nothing(tmp_path):
    db_path = tmp_path / "paper.sqlite3"
    mt5 = FakeMT5()
    _configure(mt5, db_path)
    mt5.reject_order = True
    result = mt5_automation.run_trading_cycle(1, mt5=mt5, db_path=db_path, postgres=False)
    assert result["status"] == "blocked"
    assert result["reason"] == "order_rejected"
    assert len(mt5_automation.get_history(1, db_path=db_path, postgres=False)["executions"]) == 0

    mt5.reject_order = False
    mt5.omit_deal = True
    result = mt5_automation.run_trading_cycle(1, mt5=mt5, db_path=db_path, postgres=False)
    assert result["status"] == "blocked"
    assert result["reason"] == "unconfirmed_order"
    assert len(mt5_automation.get_history(1, db_path=db_path, postgres=False)["executions"]) == 0


def test_risk_limits_and_emergency_stop(tmp_path):
    db_path = tmp_path / "paper.sqlite3"
    mt5 = FakeMT5()
    runtime = trading.TradingRuntime(
        peak_equity=100000.0,
        day_key=time.strftime("%Y-%m-%d", time.gmtime()),
        day_start_equity=100000.0,
        day_realized_loss=5000.0,  # exceeds 3% daily loss limit
    )
    _configure(mt5, db_path)
    trading.save_state(
        1,
        trading.TradingSettings(
            **{
                **trading._load_state(1, db_path=db_path, postgres=False)[0].to_dict(),
                "symbol": SYMBOL,
                "magic": MAGIC,
                "expected_login": mt5.login,
                "expected_server": mt5.server,
            }
        ),
        runtime,
        db_path=db_path,
        postgres=False,
    )
    result = mt5_automation.run_trading_cycle(1, mt5=mt5, db_path=db_path, postgres=False)
    assert result["status"] == "blocked"
    assert result["reason"] == "daily_loss_limit"
    assert not mt5.deals

    runtime.day_realized_loss = 0.0
    runtime.peak_equity = 200000.0  # 50% drawdown from peak
    trading.save_state(
        1, trading._load_state(1, db_path=db_path, postgres=False)[0], runtime,
        db_path=db_path, postgres=False,
    )
    result = mt5_automation.run_trading_cycle(1, mt5=mt5, db_path=db_path, postgres=False)
    assert result["reason"] == "max_drawdown"
    assert not mt5.deals

    runtime.peak_equity = 100000.0
    trading.save_state(
        1, trading._load_state(1, db_path=db_path, postgres=False)[0], runtime,
        db_path=db_path, postgres=False,
    )
    mt5.positions = [{"symbol": SYMBOL, "magic": MAGIC, "ticket": 1}]
    result = mt5_automation.run_trading_cycle(1, mt5=mt5, db_path=db_path, postgres=False)
    assert result["reason"] == "duplicate_order"
    mt5.positions = []

    settings = mt5_automation.emergency_stop(1, db_path=db_path, postgres=False)
    assert settings.emergency_stop is True
    result = mt5_automation.run_trading_cycle(1, mt5=mt5, db_path=db_path, postgres=False)
    assert result["reason"] == "emergency_stop"
    assert not mt5.deals


def test_strategy_requires_completed_candles():
    frame = pd.DataFrame(
        [
            {
                "time": 1000 + i * 900, "open": 1.0, "high": 1.2,
                "low": 0.8, "close": 1.0, "tick_volume": 10,
            }
            for i in range(20)
        ]
    )
    with pytest.raises(trading.MT5TradingError):
        mt5_strategy.generate_signal(
            frame, symbol=SYMBOL, timeframe="15m", mode="demo",
            settings=trading.TradingSettings(magic=MAGIC),
        )


def test_api_auth_csrf_and_verified_demo_execution(client, tmp_path, monkeypatch, paper_db):
    _register(client)
    mt5 = FakeMT5()
    monkeypatch.setattr(mt5_automation, "_import_mt5", lambda: mt5)

    # CSRF is enforced on authenticated writes.
    assert client.put("/api/mt5-trading/settings", json={"symbol": SYMBOL}).status_code == 403

    # Unauthenticated access is rejected.
    client.cookies.clear()
    assert client.get("/api/mt5-trading/status").status_code == 401
    login = client.post(
        "/api/auth/login", json={"email": "mt5trader@example.com", "password": PASSWORD}
    )
    assert login.status_code == 200, login.text

    configured = client.put(
        "/api/mt5-trading/settings",
        json={
            "symbol": SYMBOL, "timeframe": "15m", "risk_percent": 1.0,
            "expected_login": mt5.login, "expected_server": mt5.server,
        },
        headers=_csrf(client),
    )
    assert configured.status_code == 200, configured.text
    assert configured.json()["settings"]["mode"] == "demo"
    assert "card_number" not in configured.text

    status = client.get("/api/mt5-trading/status")
    assert status.status_code == 200
    assert status.json()["connection"] == "connected"
    assert status.json()["account"]["trade_mode"] == "demo"
    assert status.json()["symbol"]["symbol"] == SYMBOL

    # Live mode cannot be enabled without explicit authorization.
    blocked = client.put(
        "/api/mt5-trading/settings", json={"mode": "live"}, headers=_csrf(client)
    )
    assert blocked.status_code == 400
    assert blocked.json()["detail"]["code"] == "live_authorization_required"

    cycle = client.post("/api/mt5-trading/cycle", headers=_csrf(client))
    assert cycle.status_code == 200, cycle.text
    assert cycle.json()["status"] == "executed"
    assert cycle.json()["broker_confirmed"] is True
    assert _paper_cash(paper_db) == 10000.0

    history = client.get("/api/mt5-trading/history")
    assert len(history.json()["executions"]) == 1

    # Emergency stop via API halts further cycles.
    stopped = client.post("/api/mt5-trading/emergency-stop", headers=_csrf(client))
    assert stopped.status_code == 200
    halted = client.post("/api/mt5-trading/cycle", headers=_csrf(client))
    assert halted.json()["status"] == "blocked"
    assert halted.json()["reason"] == "emergency_stop"


def test_api_live_authorization_requires_confirmation_and_real_account(
    client, tmp_path, monkeypatch, paper_db
):
    _register(client)
    real = FakeMT5(trade_mode=trading.ACCOUNT_TRADE_MODE_REAL, server="TestBroker-Live")
    monkeypatch.setattr(mt5_automation, "_import_mt5", lambda: real)

    denied = client.post(
        "/api/mt5-trading/authorize-live",
        json={"login": real.login, "server": real.server, "confirmation_text": "maybe"},
        headers=_csrf(client),
    )
    assert denied.status_code == 400
    assert denied.json()["detail"]["code"] == "confirmation_required"

    authorized = client.post(
        "/api/mt5-trading/authorize-live",
        json={
            "login": real.login, "server": real.server,
            "confirmation_text": mt5_automation.LIVE_CONFIRMATION_TEXT,
        },
        headers=_csrf(client),
    )
    assert authorized.status_code == 200, authorized.text
    assert authorized.json()["live_authorized"] is True
    assert authorized.json()["mode"] == "live"
    assert client.get("/api/mt5-trading/status").json()["account"]["trade_mode"] == "live"
    assert _paper_cash(paper_db) == 10000.0


def test_api_honest_unavailable_without_local_terminal(client, monkeypatch):
    _register(client)

    def _missing():
        raise trading.MT5TradingError("package_missing", "MetaTrader5 package is not installed.")

    monkeypatch.setattr(mt5_automation, "_import_mt5", _missing)
    configured = client.put(
        "/api/mt5-trading/settings", json={"symbol": SYMBOL}, headers=_csrf(client)
    )
    assert configured.status_code == 200
    response = client.get("/api/mt5-trading/status")
    assert response.status_code == 200
    assert response.json()["connection"] == "unavailable"
    assert response.json()["account"] is None
    assert response.json()["error_code"] == "package_missing"
    cycle = client.post("/api/mt5-trading/cycle", headers=_csrf(client))
    assert cycle.status_code == 503
    assert cycle.json()["detail"]["code"] == "package_missing"
