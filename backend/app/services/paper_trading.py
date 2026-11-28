"""Persistent virtual paper-trading account.

No broker integration exists. Every fill is simulated locally using either an
explicit price supplied by the caller or the latest close from the free data layer.
All account state is stored in SQLite and survives application restarts.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from app.data import get_latest_close, normalize_symbol
from app.services.paper_storage import (
    connect,
    ensure_account_row,
    resolve_db_path,
    utc_now,
)

STARTING_BALANCE = 10_000.0
MAX_QUANTITY = 1_000_000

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


class PaperTradingError(ValueError):
    """Raised when a simulated order violates account rules."""


class PaperTradingAccount:
    """Thread-safe virtual cash, positions, and trade history backed by SQLite."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        starting_balance: float = STARTING_BALANCE,
    ) -> None:
        self.db_path = resolve_db_path(db_path)
        # Used only when the database is first created. Persisted values always win
        # on later runs, so a restart never resets the virtual balance.
        self._default_starting_balance = float(starting_balance)
        self._lock = threading.Lock()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with connect(self.db_path) as connection:
            ensure_account_row(connection, self._default_starting_balance)
            yield connection

    @staticmethod
    def _validate_quantity(quantity: float) -> float:
        try:
            amount = float(quantity)
        except (TypeError, ValueError) as error:
            raise PaperTradingError("Quantity must be a positive number.") from error
        if amount <= 0 or amount > MAX_QUANTITY:
            raise PaperTradingError(f"Quantity must be between 0 and {MAX_QUANTITY}.")
        return amount

    @staticmethod
    def _resolve_price(symbol: str, price: float | None) -> tuple[float, str | None]:
        if price is not None:
            fill_price = float(price)
            if fill_price <= 0:
                raise PaperTradingError("Price must be positive.")
            return fill_price, None
        resolved, source = get_latest_close(symbol)
        if resolved <= 0:
            raise PaperTradingError("The latest price was unavailable or invalid.")
        return float(resolved), source

    @staticmethod
    def _read_state(connection: sqlite3.Connection) -> dict[str, Any]:
        row = connection.execute("SELECT * FROM account_state WHERE id = 1").fetchone()
        if row is None:  # pragma: no cover - ensure_account_row prevents this
            raise PaperTradingError("Virtual account state is missing.")
        return dict(row)

    @staticmethod
    def _read_positions(connection: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = connection.execute(
            "SELECT symbol, quantity, average_entry_price, last_price "
            "FROM positions ORDER BY symbol"
        ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _read_trades(connection: sqlite3.Connection) -> list[dict[str, Any]]:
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

    @staticmethod
    def _insert_trade(
        connection: sqlite3.Connection,
        trade_id: int,
        symbol: str,
        side: str,
        quantity: float,
        price: float,
        realized_pnl: float | None,
        created_at: str,
    ) -> None:
        """Insert one trade row. Kept separate so failure injection can test rollback."""
        connection.execute(
            "INSERT INTO trades "
            "(id, symbol, side, quantity, price, realized_pnl, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (trade_id, symbol, side, quantity, price, realized_pnl, created_at),
        )

    def buy(self, symbol: str, quantity: float, price: float | None = None) -> None:
        """Simulate a buy using available virtual cash."""
        ticker = normalize_symbol(symbol)
        amount = self._validate_quantity(quantity)

        with self._lock:
            with self._connection() as connection:
                # A single transaction: cash, position, realised total and trade row
                # either all commit or all roll back.
                with connection:
                    fill_price, source = self._resolve_price(ticker, price)
                    state = self._read_state(connection)
                    cost = amount * fill_price
                    if cost > state["cash"]:
                        raise PaperTradingError(
                            f"Insufficient virtual cash: need {cost:.2f}, "
                            f"have {state['cash']:.2f}."
                        )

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
                        connection.execute(
                            "UPDATE positions SET quantity = ?, average_entry_price = ?, "
                            "last_price = ?, updated_at = ? WHERE symbol = ?",
                            (total_quantity, average, fill_price, now, ticker),
                        )
                    else:
                        connection.execute(
                            "INSERT INTO positions "
                            "(symbol, quantity, average_entry_price, last_price, updated_at) "
                            "VALUES (?, ?, ?, ?, ?)",
                            (ticker, amount, fill_price, fill_price, now),
                        )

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
                    connection.execute(
                        "UPDATE account_state SET next_trade_id = ? WHERE id = 1",
                        (trade_id + 1,),
                    )

    def sell(self, symbol: str, quantity: float, price: float | None = None) -> None:
        """Simulate a sell and realise profit/loss against the average entry price."""
        ticker = normalize_symbol(symbol)
        amount = self._validate_quantity(quantity)

        with self._lock:
            with self._connection() as connection:
                with connection:
                    state = self._read_state(connection)
                    position = connection.execute(
                        "SELECT quantity, average_entry_price FROM positions WHERE symbol = ?",
                        (ticker,),
                    ).fetchone()
                    if position is None:
                        raise PaperTradingError(f"No virtual position in {ticker} to sell.")
                    if amount > position["quantity"]:
                        raise PaperTradingError(
                            f"Cannot sell {amount} {ticker}; "
                            f"virtual position holds {position['quantity']}."
                        )

                    fill_price, source = self._resolve_price(ticker, price)
                    realized = (fill_price - position["average_entry_price"]) * amount
                    remaining = position["quantity"] - amount
                    now = utc_now()

                    if remaining <= 1e-9:
                        connection.execute(
                            "DELETE FROM positions WHERE symbol = ?", (ticker,)
                        )
                    else:
                        connection.execute(
                            "UPDATE positions SET quantity = ?, last_price = ?, "
                            "updated_at = ? WHERE symbol = ?",
                            (remaining, fill_price, now, ticker),
                        )

                    connection.execute(
                        "UPDATE account_state SET cash = ?, realized_pnl = realized_pnl + ?, "
                        "last_price_source = COALESCE(?, last_price_source), updated_at = ? "
                        "WHERE id = 1",
                        (state["cash"] + amount * fill_price, realized, source, now),
                    )
                    trade_id = state["next_trade_id"]
                    self._insert_trade(
                        connection,
                        trade_id,
                        ticker,
                        "sell",
                        amount,
                        fill_price,
                        realized,
                        now,
                    )
                    connection.execute(
                        "UPDATE account_state SET next_trade_id = ? WHERE id = 1",
                        (trade_id + 1,),
                    )

    def reset(self) -> None:
        """Restore the persisted starting balance and clear all history atomically."""
        with self._lock:
            with self._connection() as connection:
                with connection:
                    state = self._read_state(connection)
                    connection.execute("DELETE FROM positions")
                    connection.execute("DELETE FROM trades")
                    connection.execute(
                        "UPDATE account_state SET cash = ?, realized_pnl = 0, "
                        "last_price_source = 'demo', next_trade_id = 1, "
                        "account_epoch = account_epoch + 1, updated_at = ? "
                        "WHERE id = 1",
                        (state["starting_balance"], utc_now()),
                    )

    def snapshot(self) -> dict[str, Any]:
        """Return an API-ready view of the persisted virtual account."""
        with self._lock:
            with self._connection() as connection:
                state = self._read_state(connection)
                positions = []
                holdings_value = 0.0
                for row in self._read_positions(connection):
                    quantity = row["quantity"]
                    last_price = row["last_price"]
                    average = row["average_entry_price"]
                    market_value = quantity * last_price
                    holdings_value += market_value
                    positions.append(
                        {
                            "symbol": row["symbol"],
                            "quantity": round(quantity, 6),
                            "average_entry_price": round(average, 6),
                            "last_price": round(last_price, 6),
                            "unrealized_pnl": round(market_value - quantity * average, 6),
                        }
                    )
                return {
                    "starting_balance": round(state["starting_balance"], 6),
                    "cash": round(state["cash"], 6),
                    "positions": positions,
                    "trades": self._read_trades(connection),
                    "total_equity": round(state["cash"] + holdings_value, 6),
                    "total_realized_pnl": round(state["realized_pnl"], 6),
                    "last_price_source": state["last_price_source"],
                    "account_epoch": int(state.get("account_epoch", 1)),
                    "updated_at": str(state["updated_at"]),
                    "risk_notes": list(RISK_NOTES),
                    "disclaimer": _PAPER_DISCLAIMER,
                }


# One in-process account for the educational application. Initialization is lazy,
# so importing the API module does not touch the user's database.
paper_account = PaperTradingAccount()
