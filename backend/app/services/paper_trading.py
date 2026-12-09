"""Persistent virtual paper-trading account.

No broker integration exists. Every fill is simulated locally using either an
explicit price supplied by the caller or the latest close from the free data layer.
All account state survives application restarts. SQLite is the default backend;
PostgreSQL is used only when ``DATABASE_URL`` is configured.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from app.data import get_latest_close, get_latest_market_mark, normalize_symbol
from app.services.database import (
    LOCK_ERRORS,
    PostgresIntegrityError,
    using_postgres,
)
from app.services.paper_storage import (
    connect,
    ensure_account_row,
    resolve_db_path,
    utc_now,
)

STARTING_BALANCE = 10_000.0
MAX_QUANTITY = 1_000_000
MAX_MARK_AGE_SECONDS = 300.0

RISK_NOTES = [
    "Virtual funds only: no real money is at risk and no order reaches a market.",
    "A common educational guideline is to risk only a small fraction of capital on one idea.",
    "Compare entry price, exit price, and fees in real accounts; this simulation ignores fees and slippage.",
    "A winning trade does not prove a strategy is reliable; review a large sample before drawing conclusions.",
]

_PAPER_DISCLAIMER = (
    "Paper trading uses virtual funds only. Orders are simulated locally and are "
    "never sent to a broker or exchange. Results do not predict real outcomes."
)

PriceLookup = Callable[[str], tuple[float, str]]


def _finite_number(value: Any) -> float | None:
    """Return a finite float or None; NaN and infinity must never reach the DB."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _parse_utc_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _build_performance(
    trades: list[dict[str, Any]],
    positions: list[dict[str, Any]],
    state: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Derive an honest ledger from persisted fills.

    No artificial trades or success figures are generated. The final equity point
    uses the valuation already calculated for the current open positions, so the
    curve agrees with the account snapshot it accompanies.
    """
    cash = float(state["starting_balance"])
    realized = 0.0
    holdings: dict[str, dict[str, float]] = {}
    curve: list[dict[str, Any]] = []
    realized_history: list[dict[str, Any]] = []
    decorated: list[dict[str, Any]] = []

    if trades:
        curve.append(
            {
                "time": str(trades[0]["time"]),
                "label": "start",
                "equity": round(float(state["starting_balance"]), 6),
                "realized_pnl": 0.0,
                "unrealized_pnl": 0.0,
            }
        )

    for trade in trades:
        symbol = str(trade["symbol"])
        quantity = float(trade["quantity"])
        price = float(trade["price"])
        entry_price = price
        exit_price: float | None = None

        if trade["side"] == "buy":
            held = holdings.get(symbol) or {
                "quantity": 0.0,
                "average": 0.0,
                "last_price": price,
            }
            total_quantity = held["quantity"] + quantity
            held["average"] = (
                held["quantity"] * held["average"] + quantity * price
            ) / total_quantity
            held["quantity"] = total_quantity
            held["last_price"] = price
            holdings[symbol] = held
            cash -= quantity * price
        else:
            held = holdings.get(symbol)
            entry_price = float(held["average"]) if held else price
            exit_price = price
            trade_realized = _finite_number(trade.get("realized_pnl"))
            if trade_realized is None:
                trade_realized = (price - entry_price) * quantity
            realized += trade_realized
            cash += quantity * price
            if held is not None:
                remaining = held["quantity"] - quantity
                held["last_price"] = price
                if remaining <= 1e-9:
                    holdings.pop(symbol, None)
                else:
                    held["quantity"] = remaining
            realized_history.append(
                {
                    "time": str(trade["time"]),
                    "symbol": symbol,
                    "entry_price": round(entry_price, 6),
                    "exit_price": round(exit_price, 6),
                    "trade_realized_pnl": round(trade_realized, 6),
                    "cumulative_realized_pnl": round(realized, 6),
                }
            )

        unrealized = sum(
            item["quantity"] * (item["last_price"] - item["average"])
            for item in holdings.values()
        )
        equity = cash + sum(
            item["quantity"] * item["last_price"] for item in holdings.values()
        )
        decorated.append(
            {
                **trade,
                "entry_price": round(entry_price, 6),
                "exit_price": None if exit_price is None else round(exit_price, 6),
                "cash_after": round(cash, 6),
                "equity_after": round(equity, 6),
            }
        )
        curve.append(
            {
                "time": str(trade["time"]),
                "label": "trade",
                "equity": round(equity, 6),
                "realized_pnl": round(realized, 6),
                "unrealized_pnl": round(unrealized, 6),
            }
        )

    current_marks_complete = all(
        _finite_number(item.get("market_value")) is not None
        and _finite_number(item.get("unrealized_pnl")) is not None
        for item in positions
    )
    if positions and current_marks_complete:
        current_unrealized = sum(
            float(item["unrealized_pnl"]) for item in positions
        )
        current_equity = float(state["cash"]) + sum(
            float(item["market_value"]) for item in positions
        )
        curve.append(
            {
                "time": str(state["updated_at"]),
                "label": "current",
                "equity": round(current_equity, 6),
                "realized_pnl": round(realized, 6),
                "unrealized_pnl": round(current_unrealized, 6),
            }
        )

    closed_pnls = [
        float(trade["realized_pnl"])
        for trade in trades
        if trade["side"] == "sell" and _finite_number(trade.get("realized_pnl")) is not None
    ]
    wins = [value for value in closed_pnls if value > 0]
    losses = [value for value in closed_pnls if value < 0]
    breakeven = [value for value in closed_pnls if value == 0]
    analytics = {
        "equity_curve": curve,
        "realized_pnl_history": realized_history,
        "unrealized_pnl": (
            round(sum(float(item["unrealized_pnl"]) for item in positions), 6)
            if current_marks_complete
            else None
        ),
        "closed_trade_count": len(closed_pnls),
        "winning_trade_count": len(wins),
        "losing_trade_count": len(losses),
        "breakeven_trade_count": len(breakeven),
        "win_rate": round(100 * len(wins) / len(closed_pnls), 2) if closed_pnls else None,
        "largest_gain": round(max(wins), 6) if wins else None,
        "largest_loss": round(min(losses), 6) if losses else None,
        "has_history": bool(trades),
        "has_closed_trades": bool(closed_pnls),
        "note": (
            "Figures are derived from recorded simulated fills and the current "
            "valuation shown with this snapshot. No artificial results are added."
        ),
    }
    return decorated, curve, realized_history, analytics


class PaperTradingError(ValueError):
    """Raised when a simulated order violates account rules."""


class IdempotencyConflictError(PaperTradingError):
    """Raised when an idempotency key is reused for another transaction."""


class PaperTradingAccount:
    """Thread-safe virtual cash, positions, and trade history.

    SQLite keeps the historical single-account file layout and remains the
    default. When PostgreSQL is enabled the same account is scoped by
    ``(user_id, namespace)`` inside one shared database, so each user's ledger is
    physically separate from every other user's ledger.
    """

    # Remote TLS PostgreSQL endpoints (e.g. Neon) need enough retry budget for
    # multi-worker contention where each serialized transaction takes >100ms.
    _LOCK_ATTEMPTS = 16
    _LOCK_BACKOFF_SECONDS = 0.05

    def __init__(
        self,
        db_path: str | Path | None = None,
        starting_balance: float = STARTING_BALANCE,
        *,
        user_id: int | None = None,
        namespace: str = "paper",
    ) -> None:
        self._pg = using_postgres()
        self.user_id = int(user_id) if (self._pg and user_id is not None) else 0
        self.namespace = str(namespace) if self._pg else "paper"
        # PostgreSQL ignores the file path; SQLite keeps the exact old layout.
        self.db_path = None if self._pg else resolve_db_path(db_path)
        # Used only when the database is first created. Persisted values always win
        # on later runs, so a restart never resets the virtual balance.
        self._default_starting_balance = float(starting_balance)
        self._lock = threading.Lock()

    @contextmanager
    def _connection(self) -> Iterator[Any]:
        with connect(self.db_path, postgres=self._pg) as connection:
            ensure_account_row(
                connection,
                self._default_starting_balance,
                postgres=self._pg,
                user_id=self.user_id,
                namespace=self.namespace,
            )
            yield connection

    def _retry_on_lock(self, operation: Callable[[], Any]) -> Any:
        """Run a transaction with bounded retries for PostgreSQL row locks.

        SQLite serialises writers through its own file locking, so this only
        applies to PostgreSQL. ``FOR UPDATE NOWAIT`` fails fast rather than
        blocking forever; each retry opens a fresh transaction, which is
        required because a failed lock aborts the previous one.
        """
        if not self._pg:
            return operation()
        for attempt in range(self._LOCK_ATTEMPTS):
            try:
                return operation()
            except LOCK_ERRORS:  # type: ignore[misc]
                if attempt == self._LOCK_ATTEMPTS - 1:
                    raise
                time.sleep(self._LOCK_BACKOFF_SECONDS * (attempt + 1))
        raise RuntimeError("unreachable lock retry state")  # pragma: no cover

    @staticmethod
    def _validate_quantity(quantity: float) -> float:
        amount = _finite_number(quantity)
        if amount is None:
            raise PaperTradingError("Quantity must be a positive number.")
        if amount <= 0 or amount > MAX_QUANTITY:
            raise PaperTradingError(f"Quantity must be between 0 and {MAX_QUANTITY}.")
        return amount

    @staticmethod
    def _resolve_price(symbol: str, price: float | None) -> tuple[float, str | None]:
        if price is not None:
            fill_price = _finite_number(price)
            if fill_price is None or fill_price <= 0:
                raise PaperTradingError("Price must be positive.")
            return fill_price, None
        resolved, source = get_latest_close(symbol)
        finite_resolved = _finite_number(resolved)
        if finite_resolved is None or finite_resolved <= 0:
            raise PaperTradingError("The latest price was unavailable or invalid.")
        return finite_resolved, source

    def _read_state(
        self, connection: Any, *, for_update: bool = False
    ) -> dict[str, Any]:
        if self._pg:
            sql = "SELECT * FROM accounts WHERE user_id = ? AND namespace = ?"
            if for_update:
                sql += " FOR UPDATE NOWAIT"
            row = connection.execute(
                sql, (self.user_id, self.namespace)
            ).fetchone()
        else:
            row = connection.execute(
                "SELECT * FROM account_state WHERE id = 1"
            ).fetchone()
        if row is None:  # pragma: no cover - ensure_account_row prevents this
            raise PaperTradingError("Virtual account state is missing.")
        return dict(row)

    def _read_positions(self, connection: Any) -> list[dict[str, Any]]:
        if self._pg:
            rows = connection.execute(
                "SELECT symbol, quantity, average_entry_price, last_price, updated_at "
                "FROM positions WHERE user_id = ? AND namespace = ? ORDER BY symbol",
                (self.user_id, self.namespace),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT symbol, quantity, average_entry_price, last_price, updated_at "
                "FROM positions ORDER BY symbol"
            ).fetchall()
        return [dict(row) for row in rows]

    def _read_trades(self, connection: Any) -> list[dict[str, Any]]:
        if self._pg:
            rows = connection.execute(
                "SELECT id, symbol, side, quantity, price, realized_pnl, created_at "
                "FROM trades WHERE user_id = ? AND namespace = ? ORDER BY id",
                (self.user_id, self.namespace),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT id, symbol, side, quantity, price, realized_pnl, created_at "
                "FROM trades ORDER BY id"
            ).fetchall()
        return [
            {
                "id": row["id"],
                "symbol": row["symbol"],
                "side": row["side"],
                "quantity": row["quantity"],
                "price": row["price"],
                "time": row["created_at"],
                "realized_pnl": row["realized_pnl"],
            }
            for row in rows
        ]

    def _insert_trade(
        self,
        connection: Any,
        trade_id: int,
        symbol: str,
        side: str,
        quantity: float,
        price: float,
        realized_pnl: float | None,
        created_at: str,
    ) -> None:
        """Insert one trade row. Kept separate so failure injection can test rollback."""
        if self._pg:
            connection.execute(
                "INSERT INTO trades "
                "(user_id, namespace, id, symbol, side, quantity, price, "
                " realized_pnl, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    self.user_id,
                    self.namespace,
                    trade_id,
                    symbol,
                    side,
                    quantity,
                    price,
                    realized_pnl,
                    created_at,
                ),
            )
            return
        connection.execute(
            "INSERT INTO trades "
            "(id, symbol, side, quantity, price, realized_pnl, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (trade_id, symbol, side, quantity, price, realized_pnl, created_at),
        )

    def _record_buy(
        self, connection: Any, ticker: str, amount: float, price: float | None
    ) -> int:
        fill_price, source = self._resolve_price(ticker, price)
        state = self._read_state(connection, for_update=self._pg)
        cost = amount * fill_price
        if cost > state["cash"]:
            raise PaperTradingError(
                f"Insufficient virtual cash: need {cost:.2f}, have {state['cash']:.2f}."
            )

        if self._pg:
            existing = connection.execute(
                "SELECT quantity, average_entry_price FROM positions "
                "WHERE user_id = ? AND namespace = ? AND symbol = ?",
                (self.user_id, self.namespace, ticker),
            ).fetchone()
        else:
            existing = connection.execute(
                "SELECT quantity, average_entry_price FROM positions WHERE symbol = ?",
                (ticker,),
            ).fetchone()
        now = utc_now()
        if existing is not None:
            total_quantity = existing["quantity"] + amount
            average = (
                existing["quantity"] * existing["average_entry_price"] + cost
            ) / total_quantity
            if self._pg:
                connection.execute(
                    "UPDATE positions SET quantity = ?, average_entry_price = ?, "
                    "last_price = ?, updated_at = ? "
                    "WHERE user_id = ? AND namespace = ? AND symbol = ?",
                    (
                        total_quantity,
                        average,
                        fill_price,
                        now,
                        self.user_id,
                        self.namespace,
                        ticker,
                    ),
                )
            else:
                connection.execute(
                    "UPDATE positions SET quantity = ?, average_entry_price = ?, "
                    "last_price = ?, updated_at = ? WHERE symbol = ?",
                    (total_quantity, average, fill_price, now, ticker),
                )
        else:
            if self._pg:
                connection.execute(
                    "INSERT INTO positions "
                    "(user_id, namespace, symbol, quantity, average_entry_price, "
                    " last_price, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        self.user_id,
                        self.namespace,
                        ticker,
                        amount,
                        fill_price,
                        fill_price,
                        now,
                    ),
                )
            else:
                connection.execute(
                    "INSERT INTO positions "
                    "(symbol, quantity, average_entry_price, last_price, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (ticker, amount, fill_price, fill_price, now),
                )

        if self._pg:
            connection.execute(
                "UPDATE accounts SET cash = ?, "
                "last_price_source = COALESCE(?, last_price_source), updated_at = ? "
                "WHERE user_id = ? AND namespace = ?",
                (state["cash"] - cost, source, now, self.user_id, self.namespace),
            )
        else:
            connection.execute(
                "UPDATE account_state SET cash = ?, "
                "last_price_source = COALESCE(?, last_price_source), updated_at = ? "
                "WHERE id = 1",
                (state["cash"] - cost, source, now),
            )
        trade_id = state["next_trade_id"]
        self._insert_trade(
            connection, trade_id, ticker, "buy", amount, fill_price, None, now
        )
        if self._pg:
            connection.execute(
                "UPDATE accounts SET next_trade_id = ? "
                "WHERE user_id = ? AND namespace = ?",
                (trade_id + 1, self.user_id, self.namespace),
            )
        else:
            connection.execute(
                "UPDATE account_state SET next_trade_id = ? WHERE id = 1",
                (trade_id + 1,),
            )
        return int(trade_id)

    def _record_sell(
        self, connection: Any, ticker: str, amount: float, price: float | None
    ) -> int:
        state = self._read_state(connection, for_update=self._pg)
        if self._pg:
            position = connection.execute(
                "SELECT quantity, average_entry_price FROM positions "
                "WHERE user_id = ? AND namespace = ? AND symbol = ?",
                (self.user_id, self.namespace, ticker),
            ).fetchone()
        else:
            position = connection.execute(
                "SELECT quantity, average_entry_price FROM positions WHERE symbol = ?",
                (ticker,),
            ).fetchone()
        if position is None:
            raise PaperTradingError(f"No virtual position in {ticker} to sell.")
        if amount > position["quantity"]:
            raise PaperTradingError(
                f"Cannot sell {amount} {ticker}; virtual position holds {position['quantity']}."
            )

        fill_price, source = self._resolve_price(ticker, price)
        realized = (fill_price - position["average_entry_price"]) * amount
        remaining = position["quantity"] - amount
        now = utc_now()
        if remaining <= 1e-9:
            if self._pg:
                connection.execute(
                    "DELETE FROM positions "
                    "WHERE user_id = ? AND namespace = ? AND symbol = ?",
                    (self.user_id, self.namespace, ticker),
                )
            else:
                connection.execute(
                    "DELETE FROM positions WHERE symbol = ?", (ticker,)
                )
        else:
            if self._pg:
                connection.execute(
                    "UPDATE positions SET quantity = ?, last_price = ?, "
                    "updated_at = ? "
                    "WHERE user_id = ? AND namespace = ? AND symbol = ?",
                    (
                        remaining,
                        fill_price,
                        now,
                        self.user_id,
                        self.namespace,
                        ticker,
                    ),
                )
            else:
                connection.execute(
                    "UPDATE positions SET quantity = ?, last_price = ?, "
                    "updated_at = ? WHERE symbol = ?",
                    (remaining, fill_price, now, ticker),
                )

        if self._pg:
            connection.execute(
                "UPDATE accounts SET cash = ?, realized_pnl = realized_pnl + ?, "
                "last_price_source = COALESCE(?, last_price_source), updated_at = ? "
                "WHERE user_id = ? AND namespace = ?",
                (
                    state["cash"] + amount * fill_price,
                    realized,
                    source,
                    now,
                    self.user_id,
                    self.namespace,
                ),
            )
        else:
            connection.execute(
                "UPDATE account_state SET cash = ?, realized_pnl = realized_pnl + ?, "
                "last_price_source = COALESCE(?, last_price_source), updated_at = ? "
                "WHERE id = 1",
                (state["cash"] + amount * fill_price, realized, source, now),
            )
        trade_id = state["next_trade_id"]
        self._insert_trade(
            connection, trade_id, ticker, "sell", amount, fill_price, realized, now
        )
        if self._pg:
            connection.execute(
                "UPDATE accounts SET next_trade_id = ? "
                "WHERE user_id = ? AND namespace = ?",
                (trade_id + 1, self.user_id, self.namespace),
            )
        else:
            connection.execute(
                "UPDATE account_state SET next_trade_id = ? WHERE id = 1",
                (trade_id + 1,),
            )
        return int(trade_id)

    def _record_fill(
        self, side: str, ticker: str, amount: float, price: float | None
    ) -> int:
        def run() -> int:
            with self._connection() as connection:
                with connection:
                    if side == "buy":
                        return self._record_buy(connection, ticker, amount, price)
                    return self._record_sell(connection, ticker, amount, price)

        return self._retry_on_lock(run)

    def buy(self, symbol: str, quantity: float, price: float | None = None) -> None:
        """Simulate a buy using available virtual cash."""
        ticker = normalize_symbol(symbol)
        amount = self._validate_quantity(quantity)
        with self._lock:
            self._record_fill("buy", ticker, amount, price)

    def sell(self, symbol: str, quantity: float, price: float | None = None) -> None:
        """Simulate a sell and realise profit/loss against the average entry price."""
        ticker = normalize_symbol(symbol)
        amount = self._validate_quantity(quantity)
        with self._lock:
            self._record_fill("sell", ticker, amount, price)

    def _select_request(
        self, connection: Any, key: str, epoch: int
    ) -> Any:
        if self._pg:
            return connection.execute(
                "SELECT payload_hash, response_json FROM paper_requests "
                "WHERE user_id = ? AND namespace = ? AND idempotency_key = ? "
                "AND account_epoch = ?",
                (self.user_id, self.namespace, key, epoch),
            ).fetchone()
        return connection.execute(
            "SELECT payload_hash, response_json FROM paper_requests "
            "WHERE idempotency_key = ? AND account_epoch = ?",
            (key, epoch),
        ).fetchone()

    def _insert_request(
        self,
        connection: Any,
        key: str,
        epoch: int,
        payload_hash: str,
        response: dict[str, Any],
        trade_id: int,
    ) -> None:
        response_json = json.dumps(
            response, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        if self._pg:
            connection.execute(
                "INSERT INTO paper_requests "
                "(user_id, namespace, idempotency_key, account_epoch, payload_hash, "
                " response_json, trade_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    self.user_id,
                    self.namespace,
                    key,
                    epoch,
                    payload_hash,
                    response_json,
                    trade_id,
                    utc_now(),
                ),
            )
            return
        connection.execute(
            "INSERT INTO paper_requests "
            "(idempotency_key, account_epoch, payload_hash, response_json, "
            "trade_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (key, epoch, payload_hash, response_json, trade_id, utc_now()),
        )

    def _replay_request_after_conflict(
        self, connection: Any, key: str, epoch: int, payload_hash: str
    ) -> dict[str, Any] | None:
        """Resolve a unique-key race without double-applying a fill.

        SQLite leaves the transaction usable after a constraint failure, so the
        committed winner can be read on the same connection. PostgreSQL aborts
        the transaction, so the failed statement is rolled back and the winner is
        read through a fresh connection.
        """
        if self._pg:
            connection.rollback()
            with self._connection() as fresh:
                raced = self._select_request(fresh, key, epoch)
            if raced is None:
                return None
            if raced["payload_hash"] != payload_hash:
                raise IdempotencyConflictError(
                    "This idempotency key was already used for a different transaction."
                )
            return json.loads(raced["response_json"])

        raced = self._select_request(connection, key, epoch)
        if raced is None:
            return None
        if raced["payload_hash"] != payload_hash:
            raise IdempotencyConflictError(
                "This idempotency key was already used for a different transaction."
            )
        # Discard this speculative fill; replay the committed one.
        connection.rollback()
        return json.loads(raced["response_json"])

    def _execute_trade_transaction(
        self,
        key: str | None,
        payload_hash: str,
        side: str,
        ticker: str,
        amount: float,
        price: float | None,
    ) -> dict[str, Any]:
        with self._connection() as connection:
            if not self._pg:
                connection.execute("BEGIN IMMEDIATE")
            with connection:
                # Lock the account row first so concurrent fills for the same
                # user serialise and cannot both spend the same cash.
                state = self._read_state(connection, for_update=self._pg)
                epoch = int(state.get("account_epoch", 1))
                if key:
                    previous = self._select_request(connection, key, epoch)
                    if previous is not None:
                        if previous["payload_hash"] != payload_hash:
                            raise IdempotencyConflictError(
                                "This idempotency key was already used for a different transaction."
                            )
                        return json.loads(previous["response_json"])

                if side == "buy":
                    trade_id = self._record_buy(connection, ticker, amount, price)
                else:
                    trade_id = self._record_sell(connection, ticker, amount, price)
                response = self._snapshot_from_connection(connection)

                if key:
                    try:
                        self._insert_request(
                            connection, key, epoch, payload_hash, response, trade_id
                        )
                    except (sqlite3.IntegrityError, *PostgresIntegrityError):
                        replayed = self._replay_request_after_conflict(
                            connection, key, epoch, payload_hash
                        )
                        if replayed is None:
                            raise
                        return replayed
                return response

    def execute_trade(
        self,
        side: str,
        symbol: str,
        quantity: float,
        price: float | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Record one simulated fill and atomically persist its retry response."""
        if side not in {"buy", "sell"}:
            raise PaperTradingError("Side must be buy or sell.")
        ticker = normalize_symbol(symbol)
        amount = self._validate_quantity(quantity)
        key = idempotency_key.strip() if idempotency_key else None
        if key == "":
            key = None
        if key and len(key) > 200:
            raise PaperTradingError("Idempotency key must be at most 200 characters.")

        normalized_price = None if price is None else _finite_number(price)
        payload = json.dumps(
            {
                "side": side,
                "symbol": ticker,
                "quantity": amount,
                "price": normalized_price,
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        payload_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()

        with self._lock:
            return self._retry_on_lock(
                lambda: self._execute_trade_transaction(
                    key, payload_hash, side, ticker, amount, price
                )
            )

    def _reset_transaction(self) -> None:
        with self._connection() as connection:
            with connection:
                state = self._read_state(connection, for_update=self._pg)
                now = utc_now()
                if self._pg:
                    connection.execute(
                        "DELETE FROM positions WHERE user_id = ? AND namespace = ?",
                        (self.user_id, self.namespace),
                    )
                    connection.execute(
                        "DELETE FROM trades WHERE user_id = ? AND namespace = ?",
                        (self.user_id, self.namespace),
                    )
                    connection.execute(
                        "UPDATE accounts SET cash = ?, realized_pnl = 0, "
                        "last_price_source = 'demo', next_trade_id = 1, "
                        "account_epoch = account_epoch + 1, updated_at = ? "
                        "WHERE user_id = ? AND namespace = ?",
                        (
                            state["starting_balance"],
                            now,
                            self.user_id,
                            self.namespace,
                        ),
                    )
                    return
                connection.execute("DELETE FROM positions")
                connection.execute("DELETE FROM trades")
                connection.execute(
                    "UPDATE account_state SET cash = ?, realized_pnl = 0, "
                    "last_price_source = 'demo', next_trade_id = 1, "
                    "account_epoch = account_epoch + 1, updated_at = ? "
                    "WHERE id = 1",
                    (state["starting_balance"], now),
                )

    def reset(self) -> None:
        """Restore the persisted starting balance and clear all history atomically."""
        with self._lock:
            self._retry_on_lock(self._reset_transaction)

    def _snapshot_from_connection(
        self,
        connection: Any,
        *,
        mark_prices: bool = False,
        price_lookup: PriceLookup | None = None,
    ) -> dict[str, Any]:
        state = self._read_state(connection)
        raw_trades = self._read_trades(connection)
        opened_at: dict[str, str] = {}
        for trade in raw_trades:
            if trade["side"] == "buy" and trade["symbol"] not in opened_at:
                opened_at[trade["symbol"]] = str(trade["time"])

        lookup = price_lookup or get_latest_market_mark
        positions: list[dict[str, Any]] = []
        valuation_sources: set[str] = set()
        valuation_providers: set[str] = set()
        valid_timestamps: list[datetime] = []
        valuation_ages: list[float] = []
        unavailable_position_count = 0
        now = datetime.now(timezone.utc)

        for row in self._read_positions(connection):
            quantity = float(row["quantity"])
            average = float(row["average_entry_price"])
            fill_price = float(row["last_price"])
            current_price: float | None = fill_price
            current_price_source = "last_fill"
            valuation_provider: str | None = None
            valuation_timestamp = None
            valuation_age: float | None = None
            valuation_status = "last_fill"
            price_note = "Last recorded fill; it is not a current market price."

            if mark_prices:
                current_price = None
                current_price_source = "unavailable"
                valuation_status = "unavailable"
                price_note = "A fresh public market price is not available."
                try:
                    mark = lookup(row["symbol"])
                    raw_price, raw_source = mark
                    finite_price = _finite_number(raw_price)
                    source = str(raw_source or "").strip().lower()
                    timestamp = _parse_utc_timestamp(
                        getattr(mark, "price_timestamp_iso", None)
                    )
                    if source != "live" or timestamp is None:
                        price_note = "The market response has no verified public price timestamp."
                    else:
                        valuation_timestamp = timestamp.isoformat().replace("+00:00", "Z")
                        valuation_provider = getattr(mark, "provider", None)
                        valuation_age = (now - timestamp).total_seconds()
                        if valuation_age < -30:
                            price_note = "The market price timestamp is unexpectedly in the future."
                            valuation_status = "unavailable"
                        elif valuation_age > MAX_MARK_AGE_SECONDS:
                            current_price_source = "stale"
                            price_note = (
                                f"The last public price is stale ({valuation_age:.0f}s old)."
                            )
                            valuation_status = "stale"
                        elif finite_price is None or finite_price <= 0:
                            price_note = "The public market price is invalid."
                        else:
                            current_price = finite_price
                            current_price_source = source
                            valuation_age = max(0.0, valuation_age)
                            valuation_status = "fresh"
                            price_note = None
                            valuation_sources.add(source)
                        if valuation_age >= -30:
                            valid_timestamps.append(timestamp)
                            valuation_ages.append(max(0.0, valuation_age))
                        if valuation_provider:
                            valuation_providers.add(str(valuation_provider))
                except Exception:
                    price_note = "The current public market price is unavailable."

            if current_price is None:
                market_value = None
                unrealized = None
                unavailable_position_count += 1
            else:
                current_price = round(current_price, 6)
                market_value = round(quantity * current_price, 6)
                unrealized = round(quantity * (current_price - average), 6)

            positions.append(
                {
                    "symbol": row["symbol"],
                    "direction": "long",
                    "status": "open",
                    "quantity": round(quantity, 6),
                    "average_entry_price": round(average, 6),
                    "last_price": round(fill_price, 6),
                    "current_price": current_price,
                    "current_price_source": current_price_source,
                    "valuation_provider": valuation_provider,
                    "valuation_status": valuation_status,
                    "valuation_timestamp": valuation_timestamp,
                    "valuation_age_seconds": valuation_age,
                    "market_value": market_value,
                    "unrealized_pnl": unrealized,
                    "opened_at": opened_at.get(row["symbol"]),
                    "updated_at": str(row["updated_at"]),
                    "price_note": price_note,
                }
            )

        all_positions_priced = unavailable_position_count == 0
        if not positions:
            valuation_status = "not_required"
            valuation_note = "No open positions need a market-price valuation."
            valuation_available = True
        elif not mark_prices:
            valuation_status = "last_fill"
            valuation_note = "Showing recorded fills only; these are not current market prices."
            valuation_available = False
        elif all_positions_priced:
            valuation_status = "fresh"
            valuation_note = "All open positions use fresh public market prices."
            valuation_available = True
        else:
            valuation_status = (
                "stale" if any(item["valuation_status"] == "stale" for item in positions)
                else "unavailable"
            )
            valuation_note = (
                "Current equity and unrealized P/L are unavailable until every open position "
                "has a fresh public market price."
            )
            valuation_available = False

        if len(valuation_sources) == 1:
            valuation_source = next(iter(valuation_sources))
        elif len(valuation_sources) > 1:
            valuation_source = "mixed"
        else:
            valuation_source = "last_fill"
        valuation_provider = (
            next(iter(valuation_providers))
            if len(valuation_providers) == 1
            else "mixed" if valuation_providers else None
        )
        valuation_timestamp = (
            min(valid_timestamps).isoformat().replace("+00:00", "Z")
            if valid_timestamps
            else None
        )
        valuation_age = max(valuation_ages) if valuation_ages else None

        trades, _curve, _realized_history, analytics = _build_performance(
            raw_trades, positions, state
        )
        realized = round(float(state["realized_pnl"]), 6)
        cash = round(float(state["cash"]), 6)
        if mark_prices and not all_positions_priced:
            total_equity = None
            total_unrealized = None
            total_pnl = None
        else:
            holdings_value = sum(
                float(item["market_value"]) for item in positions
                if item["market_value"] is not None
            )
            total_equity = round(cash + holdings_value, 6)
            total_unrealized = round(
                sum(float(item["unrealized_pnl"]) for item in positions), 6
            )
            total_pnl = round(realized + total_unrealized, 6)

        return {
            "starting_balance": round(float(state["starting_balance"]), 6),
            "cash": cash,
            "available_balance": cash,
            "positions": positions,
            "trades": trades,
            "total_equity": total_equity,
            "total_realized_pnl": realized,
            "total_unrealized_pnl": total_unrealized,
            "total_pnl": total_pnl,
            "open_position_count": len(positions),
            "closed_trade_count": analytics["closed_trade_count"],
            "account_epoch": int(state.get("account_epoch", 1)),
            "valuation_source": valuation_source,
            "valuation_provider": valuation_provider,
            "valuation_status": valuation_status,
            "valuation_timestamp": valuation_timestamp,
            "valuation_age_seconds": valuation_age,
            "valuation_note": valuation_note,
            "valuation_available": valuation_available,
            "unavailable_position_count": unavailable_position_count,
            "performance": analytics,
            "last_price_source": state["last_price_source"],
            "updated_at": str(state["updated_at"]),
            "risk_notes": list(RISK_NOTES),
            "disclaimer": _PAPER_DISCLAIMER,
        }

    def snapshot(
        self,
        *,
        mark_prices: bool = False,
        price_lookup: PriceLookup | None = None,
    ) -> dict[str, Any]:
        """Return an account snapshot; live marks are read-only and freshness checked."""
        with self._lock:
            with self._connection() as connection:
                return self._snapshot_from_connection(
                    connection, mark_prices=mark_prices, price_lookup=price_lookup
                )


# One in-process account for the educational application. Initialization is lazy,
# so importing the API module does not touch the user's database.
paper_account = PaperTradingAccount()
