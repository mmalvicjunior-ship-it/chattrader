"""Isolated offline demo simulation.

This mode is deliberately separate from the live paper-trading bot:

* it never calls a market-data provider;
* it never reads or writes the live paper-trading database;
* it uses a deterministic synthetic price path that works offline;
* every account ledger entry is created through the existing
  :class:`PaperTradingAccount`, but against its own demo-only SQLite file.

There is no broker integration. The visible balance, positions, realized and
unrealized P/L are simulated and are explicitly labelled as such.
"""

from __future__ import annotations

import copy
import math
import os
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.models.schemas import (
    DEMO_SIMULATION_DISCLAIMER,
    DEMO_SIMULATION_LABEL,
    DemoSimulationActivity,
    DemoSimulationStatusResponse,
    PaperAccountResponse,
)
from app.services.database import PostgresError, using_postgres
from app.services.paper_storage import resolve_db_path, utc_now
from app.services.paper_trading import STARTING_BALANCE, PaperTradingAccount, PaperTradingError

_BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_DEMO_DB_PATH = _BACKEND_DIR / "data" / "demo_simulation.sqlite3"
DEMO_PROVIDER_NAME = "Chattrader Demo Simulation"
DEMO_SYMBOL = "DEMO-SIM"
DEMO_TICK_SECONDS = 2.0
DEMO_TARGET_NOTIONAL = 100.0
DEMO_HISTORY_LENGTH = 240
DEMO_WARMUP_STEPS = 60
DEMO_SHORT_WINDOW = 5
DEMO_LONG_WINDOW = 20
MAX_DEMO_ACTIVITY = 80


class DemoSimulationError(RuntimeError):
    """Raised when a demo lifecycle request conflicts with the current mode."""


def _demo_db_path(db_path: str | os.PathLike[str] | None = None) -> Path:
    configured = os.getenv("DEMO_SIMULATION_DB_PATH")
    candidate = (
        Path(db_path)
        if db_path is not None
        else Path(configured)
        if configured
        else DEFAULT_DEMO_DB_PATH
    )
    resolved = resolve_db_path(candidate)
    live = resolve_db_path(None)
    if resolved == live:
        raise DemoSimulationError(
            "Demo Simulation Mode refuses to use the live paper-trading database. "
            "Set DEMO_SIMULATION_DB_PATH to a separate file."
        )
    return resolved


class DemoSimulationService:
    """Deterministic, offline, separately-accounted demo simulator."""

    def __init__(
        self,
        *,
        db_path: str | os.PathLike[str] | None = None,
        account: PaperTradingAccount | None = None,
        user_id: int | None = None,
        namespace: str = "demo",
        tick_seconds: float = DEMO_TICK_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        utc_now_fn: Callable[[], str] = utc_now,
        start_thread: bool = True,
    ) -> None:
        if using_postgres() and account is None:
            # PostgreSQL stores the demo ledger in the same database under a
            # distinct namespace, so the SQLite file guard does not apply.
            self._account = PaperTradingAccount(
                starting_balance=STARTING_BALANCE,
                user_id=user_id,
                namespace=namespace,
            )
            self.db_path = None
        else:
            path = _demo_db_path(db_path)
            self._account = account or PaperTradingAccount(
                db_path=path, starting_balance=STARTING_BALANCE
            )
            self.db_path = path if account is None else account.db_path
        self._tick_seconds = max(0.1, float(tick_seconds))
        self._clock = clock
        self._utc_now = utc_now_fn
        self._start_thread = bool(start_thread)
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop_event: threading.Event | None = None
        self._status = "Stopped"
        self._session_id: str | None = None
        self._session_number = 0
        self._started_at: str | None = None
        self._paused_at: str | None = None
        self._paused_reason: str | None = None
        self._last_tick_at: str | None = None
        self._step = 0
        self._price: float | None = None
        self._previous_price: float | None = None
        self._history: deque[float] = deque(maxlen=DEMO_HISTORY_LENGTH)
        self._strategy_signal = "HOLD"
        self._signal_reason = "Demo simulation is stopped."
        self._activity: list[dict[str, Any]] = []
        self._next_activity_id = 1

    # ------------------------------------------------------------------
    # Lifecycle controls
    # ------------------------------------------------------------------
    def start(self) -> DemoSimulationStatusResponse:
        with self._lifecycle_lock:
            with self._lock:
                if self._status in {"Running", "Paused"}:
                    raise DemoSimulationError(
                        "Demo Simulation is already active. Pause or reset it before starting."
                    )
                if self._thread is not None and self._thread.is_alive():
                    raise DemoSimulationError(
                        "The previous demo worker is still stopping. Try again shortly."
                    )
                self._session_number += 1
                self._session_id = f"demo-session-{self._session_number}"
                self._status = "Running"
                self._started_at = self._utc_now()
                self._paused_at = None
                self._paused_reason = None
                self._last_tick_at = None
                self._activity = []
                self._next_activity_id = 1
                self._reset_price_path_locked()
                self._strategy_signal = "HOLD"
                self._signal_reason = (
                    "Synthetic demo started. The strategy is warming up before a "
                    "possible simulated crossover trade."
                )
                self._log_locked(
                    "start",
                    "Demo Simulation started with a separate simulated account and "
                    "deterministic offline prices. No market provider was contacted.",
                )
                self._ensure_thread_locked()
                return self.status()

    def pause(self) -> DemoSimulationStatusResponse:
        with self._lifecycle_lock:
            with self._lock:
                if self._status != "Running":
                    raise DemoSimulationError(
                        "Demo Simulation can only be paused while it is running."
                    )
                self._status = "Paused"
                self._paused_at = self._utc_now()
                self._paused_reason = "Paused by the user."
                self._strategy_signal = "HOLD"
                self._signal_reason = "Demo Simulation is paused; no simulated orders will be placed."
                self._log_locked("pause", "Demo Simulation paused. Existing simulated positions remain marked.")
                return self.status()

    def resume(self) -> DemoSimulationStatusResponse:
        with self._lifecycle_lock:
            with self._lock:
                if self._status != "Paused":
                    raise DemoSimulationError(
                        "Demo Simulation can only be resumed while it is paused."
                    )
                self._status = "Running"
                self._paused_at = None
                self._paused_reason = None
                self._last_tick_at = self._utc_now()
                self._signal_reason = "Demo Simulation resumed."
                self._log_locked("resume", "Demo Simulation resumed with deterministic synthetic prices.")
                self._ensure_thread_locked()
                return self.status()

    def reset(self) -> DemoSimulationStatusResponse:
        with self._lifecycle_lock:
            self._stop_worker_locked()
            with self._lock:
                self._account.reset()
                self._status = "Stopped"
                self._session_id = None
                self._started_at = None
                self._paused_at = None
                self._paused_reason = None
                self._last_tick_at = None
                self._step = 0
                self._price = None
                self._previous_price = None
                self._history.clear()
                self._strategy_signal = "HOLD"
                self._signal_reason = "Demo Simulation was reset. Start Demo to run a new synthetic path."
                self._activity = []
                self._next_activity_id = 1
                self._log_locked(
                    "reset",
                    "Demo Simulation account reset to its starting balance. Only the "
                    "isolated demo account was cleared; the live paper account was untouched.",
                )
                return self.status()

    def shutdown(self) -> DemoSimulationStatusResponse:
        """Stop the worker for process shutdown without resetting the demo account."""
        with self._lifecycle_lock:
            thread = self._thread
            self._stop_worker_locked()
            if thread is not None and thread.is_alive():
                raise RuntimeError("Demo Simulation worker did not stop during shutdown.")
            with self._lock:
                if self._status == "Running":
                    self._status = "Paused"
                    self._paused_at = self._utc_now()
                    self._paused_reason = "Application shutdown; resume is manual."
                    self._strategy_signal = "HOLD"
                    self._signal_reason = (
                        "Demo Simulation was paused for application shutdown; "
                        "it will not resume automatically."
                    )
                    self._log_locked(
                        "pause",
                        "Demo Simulation paused for application shutdown. "
                        "Its separate account and trade history were preserved.",
                    )
                return self.status()

    # ------------------------------------------------------------------
    # Status and deterministic ticking
    # ------------------------------------------------------------------
    def status(self) -> DemoSimulationStatusResponse:
        with self._lock:
            snapshot = self._marked_account_locked()
            activity = [DemoSimulationActivity(**item) for item in self._activity[-30:]]
            return DemoSimulationStatusResponse(
                status=self._status,  # type: ignore[arg-type]
                simulation_label=DEMO_SIMULATION_LABEL,
                disclaimer=DEMO_SIMULATION_DISCLAIMER,
                symbol=DEMO_SYMBOL,
                session_id=self._session_id,
                strategy_signal=self._strategy_signal,  # type: ignore[arg-type]
                signal_reason=self._signal_reason,
                current_price=self._price,
                previous_price=self._previous_price,
                price_change=(
                    None
                    if self._price is None or self._previous_price is None
                    else round(self._price - self._previous_price, 6)
                ),
                price_change_percent=(
                    None
                    if not self._previous_price
                    else round(
                        (self._price - self._previous_price) / self._previous_price * 100.0,
                        4,
                    )
                ),
                step=self._step,
                prices=[round(value, 6) for value in list(self._history)[-60:]],
                started_at=self._started_at,
                paused_at=self._paused_at,
                paused_reason=self._paused_reason,
                last_tick_at=self._last_tick_at,
                last_updated_at=self._last_tick_at or self._started_at,
                starting_balance=float(snapshot["starting_balance"]),
                account=PaperAccountResponse(**snapshot),
                cash=float(snapshot["cash"]),
                total_equity=float(snapshot["total_equity"]),
                realized_pnl=float(snapshot["total_realized_pnl"]),
                unrealized_pnl=float(snapshot["total_unrealized_pnl"] or 0.0),
                total_pnl=float(snapshot["total_pnl"] or 0.0),
                open_position_count=int(snapshot["open_position_count"]),
                closed_trade_count=int(snapshot["closed_trade_count"]),
                activity=activity,
            )

    def advance_once(self) -> DemoSimulationStatusResponse:
        """Advance exactly one deterministic synthetic tick (used by tests too)."""
        with self._lock:
            if self._status != "Running":
                raise DemoSimulationError("Demo Simulation must be running to advance a tick.")
            self._advance_locked()
            return self.status()

    def _advance_locked(self) -> None:
        self._next_price_locked()
        self._last_tick_at = self._utc_now()
        snapshot = self._account.snapshot()
        positions = list(snapshot.get("positions") or [])
        open_quantity = sum(float(item["quantity"]) for item in positions)
        average = (
            sum(float(item["quantity"]) * float(item["average_entry_price"]) for item in positions)
            / open_quantity
            if open_quantity > 0
            else None
        )

        short, long, prev_short, prev_long = self._averages_locked()
        self._strategy_signal = "HOLD"
        if short is None or long is None or prev_short is None or prev_long is None:
            self._signal_reason = "Synthetic history is warming up; no trade is possible yet."
            return

        if open_quantity <= 0:
            crossed_up = prev_short <= prev_long and short > long
            if crossed_up:
                self._simulated_buy_locked()
            else:
                self._signal_reason = (
                    "No open demo position. Waiting for the synthetic short average "
                    f"({short:,.4f}) to cross above the long average ({long:,.4f})."
                )
            return

        crossed_down = prev_short >= prev_long and short < long
        if crossed_down:
            self._simulated_sell_locked(open_quantity, average)
            return
        self._signal_reason = (
            "An open demo position is being marked to the synthetic price. Waiting for "
            f"the short average ({short:,.4f}) to cross below the long average ({long:,.4f})."
        )

    def _averages_locked(self) -> tuple[float | None, float | None, float | None, float | None]:
        values = list(self._history)
        if len(values) < DEMO_LONG_WINDOW + 1:
            return None, None, None, None
        short = sum(values[-DEMO_SHORT_WINDOW:]) / DEMO_SHORT_WINDOW
        long = sum(values[-DEMO_LONG_WINDOW:]) / DEMO_LONG_WINDOW
        prior = values[:-1]
        prev_short = sum(prior[-DEMO_SHORT_WINDOW:]) / DEMO_SHORT_WINDOW
        prev_long = sum(prior[-DEMO_LONG_WINDOW:]) / DEMO_LONG_WINDOW
        return short, long, prev_short, prev_long

    def _simulated_buy_locked(self) -> None:
        price = self._price
        if price is None or price <= 0:
            self._signal_reason = "The synthetic price is unavailable; no demo order was placed."
            return
        snapshot = self._account.snapshot()
        if float(snapshot["cash"]) < DEMO_TARGET_NOTIONAL:
            self._signal_reason = "The demo account has insufficient simulated cash for a new position."
            return
        quantity = round(DEMO_TARGET_NOTIONAL / price, 6)
        if quantity <= 0:
            self._signal_reason = "The synthetic notional produced an invalid demo quantity."
            return
        try:
            self._account.buy(DEMO_SYMBOL, quantity, price)
        except (PaperTradingError, sqlite3.Error, PostgresError, OSError, RuntimeError) as error:
            self._signal_reason = f"Simulated demo buy was rejected: {error}"
            self._log_locked("info", self._signal_reason)
            return
        self._strategy_signal = "BUY"
        self._signal_reason = (
            f"Simulated buy: short average crossed above long average at synthetic price "
            f"${price:,.4f}. {quantity:,.6f} units were recorded in the isolated demo account."
        )
        self._log_locked(
            "entry",
            f"Demo simulated buy {quantity:,.6f} {DEMO_SYMBOL} at ${price:,.4f}.",
        )

    def _simulated_sell_locked(self, quantity: float, average: float | None) -> None:
        price = self._price
        if price is None or price <= 0 or quantity <= 0:
            self._signal_reason = "The synthetic price or demo quantity was invalid; no sell was placed."
            return
        try:
            self._account.sell(DEMO_SYMBOL, quantity, price)
        except (PaperTradingError, sqlite3.Error, PostgresError, OSError, RuntimeError) as error:
            self._signal_reason = f"Simulated demo sell was rejected: {error}"
            self._log_locked("info", self._signal_reason)
            return
        realized = (price - float(average)) * quantity if average is not None else 0.0
        self._strategy_signal = "SELL"
        self._signal_reason = (
            f"Simulated sell: short average crossed below long average at synthetic price "
            f"${price:,.4f}. Realized demo P/L on this exit was {realized:+,.2f}."
        )
        self._log_locked(
            "exit",
            f"Demo simulated sell {quantity:,.6f} {DEMO_SYMBOL} at ${price:,.4f}; "
            f"realized demo P/L {realized:+,.2f}.",
        )

    # ------------------------------------------------------------------
    # Deterministic synthetic price path and account marking
    # ------------------------------------------------------------------
    def _reset_price_path_locked(self) -> None:
        self._step = 0
        self._price = 100.0
        self._previous_price = None
        self._history.clear()
        self._history.append(self._price)
        for _ in range(DEMO_WARMUP_STEPS):
            self._next_price_locked()

    def _next_price_locked(self) -> None:
        self._step += 1
        previous = self._price if self._price is not None else 100.0
        # Deterministic oscillations with alternating regimes. The same step
        # always produces the same synthetic price, independent of the network
        # and independent of wall-clock timing.
        wave = (
            0.0060 * math.sin(self._step / 7.0)
            + 0.0030 * math.sin(self._step / 19.0 + 1.1)
            + 0.0015 * math.cos(self._step / 3.1)
        )
        regime = 0.0018 if (self._step // 140) % 2 == 0 else -0.0018
        next_price = max(1.0, previous * math.exp(wave + regime))
        self._previous_price = previous
        self._price = next_price
        self._history.append(next_price)

    def _marked_account_locked(self) -> dict[str, Any]:
        snapshot = copy.deepcopy(self._account.snapshot())
        positions = snapshot.get("positions") or []
        price = self._price
        total_unrealized = 0.0
        holdings = 0.0
        for item in positions:
            quantity = float(item["quantity"])
            average = float(item["average_entry_price"])
            mark = float(price) if price is not None and price > 0 else float(item["last_price"])
            item["current_price"] = round(mark, 6)
            item["current_price_source"] = "demo_simulated"
            item["valuation_provider"] = DEMO_PROVIDER_NAME
            item["valuation_status"] = "simulated"
            item["valuation_timestamp"] = self._last_tick_at or self._utc_now()
            item["valuation_age_seconds"] = 0.0
            item["price_note"] = (
                "Deterministic offline synthetic price. This is not real market data."
            )
            item["market_value"] = round(quantity * mark, 6)
            item["unrealized_pnl"] = round(quantity * (mark - average), 6)
            total_unrealized += quantity * (mark - average)
            holdings += quantity * mark

        cash = float(snapshot["cash"])
        total_equity = cash + holdings
        total_realized = float(snapshot["total_realized_pnl"])
        snapshot["available_balance"] = cash
        snapshot["total_equity"] = round(total_equity, 6)
        snapshot["total_unrealized_pnl"] = round(total_unrealized, 6)
        snapshot["total_pnl"] = round(total_realized + total_unrealized, 6)
        snapshot["open_position_count"] = len(positions)
        snapshot["valuation_source"] = "demo_simulated"
        snapshot["valuation_provider"] = DEMO_PROVIDER_NAME
        snapshot["valuation_status"] = "simulated"
        snapshot["valuation_timestamp"] = self._last_tick_at or self._utc_now()
        snapshot["valuation_age_seconds"] = 0.0
        snapshot["valuation_note"] = (
            "All open demo positions are marked with the deterministic offline synthetic "
            "price. No live market data is used in this mode."
        )
        snapshot["valuation_available"] = True
        snapshot["unavailable_position_count"] = 0
        snapshot["last_price_source"] = "demo"
        snapshot["updated_at"] = self._last_tick_at or snapshot.get("updated_at")
        performance = snapshot.get("performance")
        if isinstance(performance, dict):
            performance["unrealized_pnl"] = round(total_unrealized, 6)
            curve = performance.get("equity_curve") or []
            if curve and curve[-1].get("label") == "current":
                curve[-1]["equity"] = round(total_equity, 6)
                curve[-1]["unrealized_pnl"] = round(total_unrealized, 6)
        snapshot["risk_notes"] = [
            "Demo Simulation only: synthetic prices and virtual funds. No real order is sent.",
            "This mode is isolated from live paper trading and never uses a provider or broker.",
            f"{DEMO_SIMULATION_LABEL}.",
        ]
        snapshot["disclaimer"] = DEMO_SIMULATION_DISCLAIMER
        return snapshot

    # ------------------------------------------------------------------
    # Worker and activity helpers
    # ------------------------------------------------------------------
    def _ensure_thread_locked(self) -> None:
        if not self._start_thread:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        stop_event = threading.Event()
        self._stop_event = stop_event
        self._thread = threading.Thread(
            target=self._run_loop,
            args=(stop_event,),
            name="chattrader-demo-simulation",
            daemon=True,
        )
        self._thread.start()

    def _run_loop(self, stop_event: threading.Event) -> None:
        while not stop_event.wait(self._tick_seconds):
            with self._lock:
                if stop_event.is_set():
                    return
                if self._status != "Running":
                    continue
                try:
                    self._advance_locked()
                except (sqlite3.Error, PostgresError, OSError, RuntimeError):
                    self._strategy_signal = "HOLD"
                    self._signal_reason = (
                        "The demo account was temporarily unavailable; no simulated "
                        "order was placed on this tick."
                    )

    def _stop_worker_locked(self) -> None:
        thread = self._thread
        stop_event = self._stop_event
        self._thread = None
        self._stop_event = None
        if stop_event is not None:
            stop_event.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def _log_locked(self, activity_type: str, message: str) -> None:
        self._activity.append(
            {
                "id": self._next_activity_id,
                "time": self._utc_now(),
                "type": activity_type,
                "message": message,
            }
        )
        self._next_activity_id += 1
        if len(self._activity) > MAX_DEMO_ACTIVITY:
            del self._activity[: len(self._activity) - MAX_DEMO_ACTIVITY]


# One process-local demo simulator. Creating it does not start it and does not
# touch the live paper-trading account.
demo_simulation = DemoSimulationService()
