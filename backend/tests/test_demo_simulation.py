"""Tests for the isolated, offline Demo Simulation Mode.

Every test uses temporary SQLite files. The live paper-trading database is never
read, written, or reset, and no market provider is contacted.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api import demo as demo_api
from app.main import app
from app.models.schemas import DEMO_SIMULATION_LABEL
from app.services.demo_simulation import DemoSimulationError, DemoSimulationService
from app.services.paper_trading import PaperTradingAccount

client = TestClient(app)


@pytest.fixture
def demo(tmp_path: Path) -> DemoSimulationService:
    service = DemoSimulationService(
        db_path=tmp_path / "demo.sqlite3",
        start_thread=False,
        tick_seconds=0.05,
    )
    yield service
    try:
        service.reset()
    except Exception:
        pass


def test_demo_refuses_to_use_the_live_paper_database(tmp_path, monkeypatch):
    live_path = tmp_path / "paper_trading.sqlite3"
    monkeypatch.setenv("PAPER_TRADING_DB_PATH", str(live_path))
    with pytest.raises(DemoSimulationError, match="live paper-trading database"):
        DemoSimulationService(db_path=live_path, start_thread=False)


def test_shutdown_pauses_demo_without_resetting_its_account(tmp_path):
    service = DemoSimulationService(
        db_path=tmp_path / "shutdown-demo.sqlite3",
        start_thread=True,
        tick_seconds=60,
    )
    started = service.start()
    before = service._account.snapshot()

    stopped = service.shutdown()

    assert stopped.status == "Paused"
    assert stopped.step == started.step
    after = service._account.snapshot()
    assert after["cash"] == before["cash"]
    assert after["account_epoch"] == before["account_epoch"]
    assert after["positions"] == before["positions"]
    assert after["trades"] == before["trades"]


def test_demo_lifecycle_is_deterministic_and_reset_only_clears_demo(demo, tmp_path):
    first = demo.start()
    assert first.status == "Running"
    assert first.simulation_label == DEMO_SIMULATION_LABEL
    assert "NOT REAL MARKET DATA" in first.simulation_label
    assert first.step == 60
    assert first.starting_balance == 10_000.0

    step_one = demo.advance_once()
    step_two = demo.advance_once()
    assert step_two.step == step_one.step + 1
    assert step_two.current_price == pytest.approx(step_two.prices[-1])

    other = DemoSimulationService(
        db_path=tmp_path / "deterministic.sqlite3",
        start_thread=False,
        tick_seconds=0.05,
    )
    other.start()
    other_step_one = other.advance_once()
    other_step_two = other.advance_once()
    assert other_step_one.current_price == pytest.approx(step_one.current_price)
    assert other_step_two.current_price == pytest.approx(step_two.current_price)

    paused = demo.pause()
    assert paused.status == "Paused"
    assert paused.strategy_signal == "HOLD"
    with pytest.raises(DemoSimulationError):
        demo.advance_once()
    assert demo.resume().status == "Running"

    reset = demo.reset()
    assert reset.status == "Stopped"
    assert reset.cash == 10_000.0
    assert reset.total_equity == 10_000.0
    assert reset.realized_pnl == 0.0
    assert reset.unrealized_pnl == 0.0
    assert reset.total_pnl == 0.0
    assert reset.open_position_count == 0
    assert reset.closed_trade_count == 0
    assert reset.account.trades == []


def test_demo_produces_positive_and_negative_pnl_without_touching_live_account(demo, tmp_path):
    live = PaperTradingAccount(db_path=tmp_path / "live.sqlite3")
    live.buy("AAPL", 2.0, price=100.0)
    before = live.snapshot()

    demo.start()
    realized: list[float] = []
    for _ in range(1200):
        status = demo.advance_once()
        if status.strategy_signal == "SELL":
            realized.append(float(status.account.trades[-1].realized_pnl))

    assert len(realized) >= 2
    assert any(value > 0 for value in realized)
    assert any(value < 0 for value in realized)
    assert demo.db_path != live.db_path

    after = live.snapshot()
    assert after["cash"] == before["cash"]
    assert after["account_epoch"] == before["account_epoch"]
    assert after["positions"] == before["positions"]
    assert after["trades"] == before["trades"]

    demo.reset()
    still_after = live.snapshot()
    assert still_after["cash"] == before["cash"]
    assert still_after["positions"] == before["positions"]
    assert still_after["trades"] == before["trades"]


def test_demo_api_controls_only_the_isolated_demo_service(tmp_path, monkeypatch):
    service = DemoSimulationService(
        db_path=tmp_path / "demo_api.sqlite3",
        start_thread=False,
        tick_seconds=0.05,
    )
    monkeypatch.setattr(demo_api, "demo_simulation", service)

    status = client.get("/api/demo/status")
    assert status.status_code == 200
    body = status.json()
    assert body["status"] == "Stopped"
    assert body["simulation_label"] == DEMO_SIMULATION_LABEL
    assert body["cash"] == 10_000.0

    assert client.post("/api/demo/start").json()["status"] == "Running"
    assert client.post("/api/demo/pause").json()["status"] == "Paused"
    assert client.post("/api/demo/resume").json()["status"] == "Running"
    reset = client.post("/api/demo/reset").json()
    assert reset["status"] == "Stopped"
    assert reset["cash"] == 10_000.0
    assert reset["open_position_count"] == 0
