"""Explicit, one-way migration of a SQLite paper account into PostgreSQL.

Nothing here runs automatically. A caller must pass an explicit source file, an
explicit target DSN, a user id, and a namespace. The copy happens inside one
PostgreSQL transaction and is verified before commit, so a failure leaves the
target untouched. The source SQLite file is opened read-only.

This module deliberately does not migrate any auth tables or sessions. Accounts
are created through the application, and copying live session tokens between
backends is not part of the trading-data migration.
"""

from __future__ import annotations

import math
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.services.database import connect_postgres_with_retries, schema_create_lock_name
from app.services.paper_storage import SCHEMA_VERSION, _PG_SCHEMA_SQL

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class MigrationError(RuntimeError):
    """Raised when a migration cannot be completed safely."""


@dataclass(frozen=True)
class MigrationReport:
    """Deterministic summary of a completed and verified copy."""

    target_schema: str | None
    user_id: int
    namespace: str
    starting_balance: float
    cash: float
    realized_pnl: float
    positions: int
    trades: int
    requests: int
    schema_version: str


@dataclass(frozen=True)
class _Snapshot:
    account: dict[str, Any]
    positions: list[dict[str, Any]]
    trades: list[dict[str, Any]]
    requests: list[dict[str, Any]]
    schema_version: str | None


def _validate_identifier(schema: str | None) -> None:
    if schema is not None and not _IDENTIFIER.fullmatch(schema):
        raise MigrationError("The target schema must be a plain SQL identifier.")


def _connect(dsn: str, schema: str | None) -> Any:
    try:
        import psycopg
    except ImportError as error:  # pragma: no cover - optional dependency
        raise MigrationError(
            "psycopg is required for PostgreSQL migration. Install "
            "backend/requirements-postgres.txt."
        ) from error
    if not (dsn or "").strip():
        raise MigrationError("A target PostgreSQL DSN is required.")
    _validate_identifier(schema)
    # Bounded retry only covers connection establishment; a connection that
    # failed never opened a transaction, and the copy itself stays inside one
    # transaction that is never retried after an (uncertain) commit.
    connection = connect_postgres_with_retries(dsn)
    if schema:
        with connection.cursor() as cursor:
            # Same cross-process serialization as connect_postgres(): a
            # transaction-scoped advisory lock prevents concurrent
            # CREATE SCHEMA catalog races during simultaneous startups.
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                (schema_create_lock_name(schema),),
            )
            cursor.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            cursor.execute(f'SET search_path TO "{schema}"')
        connection.commit()
    return connection


def _read_sqlite_snapshot(source_db: str | Path) -> _Snapshot:
    path = Path(source_db)
    if not path.is_file():
        raise MigrationError(f"Source SQLite database does not exist: {path}")
    # Read-only URI mode guarantees the source file is never modified.
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        account_row = connection.execute(
            "SELECT * FROM account_state WHERE id = 1"
        ).fetchone()
        if account_row is None:
            raise MigrationError("Source database has no account_state row.")
        account = dict(account_row)
        positions = [
            dict(row)
            for row in connection.execute(
                "SELECT symbol, quantity, average_entry_price, last_price, updated_at "
                "FROM positions ORDER BY symbol"
            ).fetchall()
        ]
        trades = [
            dict(row)
            for row in connection.execute(
                "SELECT id, symbol, side, quantity, price, realized_pnl, created_at "
                "FROM trades ORDER BY id"
            ).fetchall()
        ]
        try:
            requests = [
                dict(row)
                for row in connection.execute(
                    "SELECT idempotency_key, account_epoch, payload_hash, "
                    "response_json, trade_id, created_at "
                    "FROM paper_requests ORDER BY account_epoch, idempotency_key"
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            # Version-2 databases predate the idempotency table.
            requests = []
        version_row = connection.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        schema_version = str(version_row[0]) if version_row else None
    finally:
        connection.close()
    return _Snapshot(
        account=account,
        positions=positions,
        trades=trades,
        requests=requests,
        schema_version=schema_version,
    )


def _ensure_schema(cursor: Any) -> None:
    for statement in _PG_SCHEMA_SQL:
        cursor.execute(statement)


def _delete_scope(cursor: Any, user_id: int, namespace: str) -> None:
    params = (int(user_id), namespace)
    cursor.execute(
        "DELETE FROM paper_requests WHERE user_id = %s AND namespace = %s", params
    )
    cursor.execute("DELETE FROM trades WHERE user_id = %s AND namespace = %s", params)
    cursor.execute(
        "DELETE FROM positions WHERE user_id = %s AND namespace = %s", params
    )
    cursor.execute("DELETE FROM accounts WHERE user_id = %s AND namespace = %s", params)


def _copy_scope(
    cursor: Any, snapshot: _Snapshot, user_id: int, namespace: str
) -> None:
    account = snapshot.account
    cursor.execute(
        "INSERT INTO accounts "
        "(user_id, namespace, starting_balance, cash, realized_pnl, "
        " last_price_source, next_trade_id, account_epoch, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            int(user_id),
            namespace,
            float(account["starting_balance"]),
            float(account["cash"]),
            float(account["realized_pnl"]),
            str(account["last_price_source"]),
            int(account["next_trade_id"]),
            int(account.get("account_epoch", 1)),
            str(account["updated_at"]),
        ),
    )
    for row in snapshot.positions:
        cursor.execute(
            "INSERT INTO positions "
            "(user_id, namespace, symbol, quantity, average_entry_price, "
            " last_price, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                int(user_id),
                namespace,
                str(row["symbol"]),
                float(row["quantity"]),
                float(row["average_entry_price"]),
                float(row["last_price"]),
                str(row["updated_at"]),
            ),
        )
    for row in snapshot.trades:
        cursor.execute(
            "INSERT INTO trades "
            "(user_id, namespace, id, symbol, side, quantity, price, "
            " realized_pnl, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                int(user_id),
                namespace,
                int(row["id"]),
                str(row["symbol"]),
                str(row["side"]),
                float(row["quantity"]),
                float(row["price"]),
                None if row["realized_pnl"] is None else float(row["realized_pnl"]),
                str(row["created_at"]),
            ),
        )
    for row in snapshot.requests:
        cursor.execute(
            "INSERT INTO paper_requests "
            "(user_id, namespace, idempotency_key, account_epoch, payload_hash, "
            " response_json, trade_id, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                int(user_id),
                namespace,
                str(row["idempotency_key"]),
                int(row["account_epoch"]),
                str(row["payload_hash"]),
                str(row["response_json"]),
                None if row["trade_id"] is None else int(row["trade_id"]),
                str(row["created_at"]),
            ),
        )
    cursor.execute(
        "INSERT INTO schema_meta (key, value) VALUES ('schema_version', %s) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (str(SCHEMA_VERSION),),
    )
    if snapshot.schema_version is not None:
        cursor.execute(
            "INSERT INTO schema_meta (key, value) VALUES ('source_schema_version', %s) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (str(snapshot.schema_version),),
        )


def _close_enough(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is None and right is None
    if isinstance(left, float) or isinstance(right, float):
        try:
            return math.isclose(
                float(left), float(right), rel_tol=0.0, abs_tol=1e-9
            )
        except (TypeError, ValueError):
            return False
    return left == right


def _verify(
    cursor: Any, snapshot: _Snapshot, user_id: int, namespace: str
) -> MigrationReport:
    params = (int(user_id), namespace)
    account = cursor.execute(
        "SELECT * FROM accounts WHERE user_id = %s AND namespace = %s", params
    ).fetchone()
    if account is None:
        raise MigrationError("Verification failed: account row was not copied.")
    for field in (
        "starting_balance",
        "cash",
        "realized_pnl",
        "last_price_source",
        "next_trade_id",
        "account_epoch",
        "updated_at",
    ):
        if not _close_enough(snapshot.account.get(field), account.get(field)):
            raise MigrationError(
                f"Verification failed: account field {field!r} differs."
            )

    positions = cursor.execute(
        "SELECT symbol, quantity, average_entry_price, last_price, updated_at "
        "FROM positions WHERE user_id = %s AND namespace = %s ORDER BY symbol",
        params,
    ).fetchall()
    if len(positions) != len(snapshot.positions):
        raise MigrationError("Verification failed: position count differs.")
    for source, target in zip(snapshot.positions, positions):
        for field in (
            "symbol",
            "quantity",
            "average_entry_price",
            "last_price",
            "updated_at",
        ):
            if not _close_enough(source.get(field), target.get(field)):
                raise MigrationError(
                    f"Verification failed: position field {field!r} differs."
                )

    trades = cursor.execute(
        "SELECT id, symbol, side, quantity, price, realized_pnl, created_at "
        "FROM trades WHERE user_id = %s AND namespace = %s ORDER BY id",
        params,
    ).fetchall()
    if len(trades) != len(snapshot.trades):
        raise MigrationError("Verification failed: trade count differs.")
    for source, target in zip(snapshot.trades, trades):
        for field in (
            "id",
            "symbol",
            "side",
            "quantity",
            "price",
            "realized_pnl",
            "created_at",
        ):
            if not _close_enough(source.get(field), target.get(field)):
                raise MigrationError(
                    f"Verification failed: trade field {field!r} differs."
                )

    requests = cursor.execute(
        "SELECT idempotency_key, account_epoch, payload_hash, response_json, "
        "trade_id, created_at FROM paper_requests "
        "WHERE user_id = %s AND namespace = %s "
        "ORDER BY account_epoch, idempotency_key",
        params,
    ).fetchall()
    if len(requests) != len(snapshot.requests):
        raise MigrationError("Verification failed: idempotency count differs.")
    for source, target in zip(snapshot.requests, requests):
        for field in (
            "idempotency_key",
            "account_epoch",
            "payload_hash",
            "response_json",
            "trade_id",
            "created_at",
        ):
            if not _close_enough(source.get(field), target.get(field)):
                raise MigrationError(
                    f"Verification failed: idempotency field {field!r} differs."
                )

    return MigrationReport(
        target_schema=None,
        user_id=int(user_id),
        namespace=namespace,
        starting_balance=float(account["starting_balance"]),
        cash=float(account["cash"]),
        realized_pnl=float(account["realized_pnl"]),
        positions=len(positions),
        trades=len(trades),
        requests=len(requests),
        schema_version=str(SCHEMA_VERSION),
    )


def migrate_paper_account(
    source_db: str | Path,
    *,
    user_id: int,
    dsn: str,
    namespace: str = "paper",
    schema: str | None = None,
    replace: bool = False,
) -> MigrationReport:
    """Copy one SQLite paper account into a PostgreSQL ``(user, namespace)`` scope.

    ``replace`` must be explicit because it deletes any existing target rows for
    that scope. The copy and verification share one transaction, so a failure
    rolls the whole scope back to its previous state.
    """
    snapshot = _read_sqlite_snapshot(source_db)
    connection = _connect(dsn, schema)
    try:
        with connection:
            cursor = connection.cursor()
            _ensure_schema(cursor)
            existing = cursor.execute(
                "SELECT 1 FROM accounts WHERE user_id = %s AND namespace = %s",
                (int(user_id), namespace),
            ).fetchone()
            if existing is not None:
                if not replace:
                    raise MigrationError(
                        "The target scope already has an account; pass replace=True "
                        "to overwrite it explicitly."
                    )
                _delete_scope(cursor, user_id, namespace)
            _copy_scope(cursor, snapshot, user_id, namespace)
            report = _verify(cursor, snapshot, user_id, namespace)
        return MigrationReport(
            target_schema=schema,
            user_id=report.user_id,
            namespace=report.namespace,
            starting_balance=report.starting_balance,
            cash=report.cash,
            realized_pnl=report.realized_pnl,
            positions=report.positions,
            trades=report.trades,
            requests=report.requests,
            schema_version=report.schema_version,
        )
    finally:
        connection.close()


def verify_paper_account(
    source_db: str | Path,
    *,
    user_id: int,
    dsn: str,
    namespace: str = "paper",
    schema: str | None = None,
) -> MigrationReport:
    """Re-verify an existing PostgreSQL scope against the source SQLite file."""
    snapshot = _read_sqlite_snapshot(source_db)
    connection = _connect(dsn, schema)
    try:
        with connection:
            cursor = connection.cursor()
            report = _verify(cursor, snapshot, user_id, namespace)
        return MigrationReport(
            target_schema=schema,
            user_id=report.user_id,
            namespace=report.namespace,
            starting_balance=report.starting_balance,
            cash=report.cash,
            realized_pnl=report.realized_pnl,
            positions=report.positions,
            trades=report.trades,
            requests=report.requests,
            schema_version=report.schema_version,
        )
    finally:
        connection.close()


def rollback_paper_scope(
    *,
    user_id: int,
    dsn: str,
    namespace: str = "paper",
    schema: str | None = None,
) -> None:
    """Delete every row for one migrated scope without touching other users."""
    connection = _connect(dsn, schema)
    try:
        with connection:
            _delete_scope(connection.cursor(), user_id, namespace)
    finally:
        connection.close()


def drop_schema(*, dsn: str, schema: str) -> None:
    """Drop an entire throwaway schema. Intended only for test cleanup."""
    _validate_identifier(schema)
    connection = _connect(dsn, None)
    try:
        with connection:
            connection.cursor().execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    finally:
        connection.close()
