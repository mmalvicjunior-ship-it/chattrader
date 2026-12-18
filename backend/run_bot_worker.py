"""Dedicated persistent paper-bot worker process.

Run from the backend directory, separately from the API server:

    python run_bot_worker.py                      # discover all active accounts
    python run_bot_worker.py --user-id 23         # one PostgreSQL/SQLite account
    python run_bot_worker.py --db-path path.sqlite3 --once

The worker coordinates with the API only through durable ``bot_state``
(exactly one lease owner per account). It is intentionally a long-lived
foreground process: run it under your process supervisor of choice (systemd,
Docker `--restart`, PM2, a VM, ...). It is NOT a serverless function; a host
that freezes/sleeps the process suspends trading until it wakes.
"""

from __future__ import annotations

import argparse
import signal
from pathlib import Path

from app.services.bot_worker import (
    BotAccountScope,
    BotWorkerSupervisor,
    discover_postgres_scopes,
    discover_sqlite_scopes,
)
from app.services.database import using_postgres, validate_database_url
from app.services.paper_storage import ensure_schema_initialized, load_bot_state_record
from app.services.user_services import resolve_user_data_root


def _single_scope(user_id: int | None, db_path: str | None) -> BotAccountScope | None:
    if db_path:
        return BotAccountScope(user_id=0, db_path=Path(db_path))
    if user_id is None:
        return None
    if using_postgres():
        return BotAccountScope(user_id=int(user_id), namespace="paper")
    path = resolve_user_data_root() / f"user-{int(user_id)}" / "paper_trading.sqlite3"
    return BotAccountScope(user_id=int(user_id), db_path=path)


def main() -> None:
    parser = argparse.ArgumentParser(description="Chattrader persistent paper-bot worker")
    parser.add_argument("--user-id", type=int, default=None, help="Only this account")
    parser.add_argument("--db-path", default=None, help="Only this SQLite paper DB file")
    parser.add_argument("--scan-seconds", type=float, default=5.0)
    parser.add_argument("--poll-seconds", type=float, default=5.0)
    parser.add_argument("--once", action="store_true", help="One discovery pass, then exit")
    args = parser.parse_args()

    if using_postgres():
        validate_database_url()

    # Complete all additive schema initialization before the worker ever
    # discovers scopes, claims a bot_state lease, or reads/writes a ledger.
    # A missing bot_state (or a pre-v5 one missing its lease columns) used to
    # surface as an UndefinedTable error inside the bot's run loop.
    ensure_schema_initialized()

    scope = _single_scope(args.user_id, args.db_path)
    if scope is not None:

        def provider() -> list[BotAccountScope]:
            record = load_bot_state_record(
                scope.db_path,
                postgres=using_postgres(),
                user_id=scope.user_id,
                namespace=scope.namespace,
            )
            payload = (record or {}).get("payload") or {}
            if payload.get("status") in {"Starting", "Running", "Paused", "Stopping"}:
                return [scope]
            return []

    elif using_postgres():
        provider = discover_postgres_scopes
    else:
        provider = discover_sqlite_scopes

    supervisor = BotWorkerSupervisor(
        poll_seconds=args.poll_seconds,
        scan_seconds=args.scan_seconds,
        scopes_provider=provider,
    )

    def _handle_signal(_signum, _frame) -> None:
        supervisor.stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    print(f"bot-worker[{supervisor.worker_id}] starting", flush=True)
    try:
        if args.once:
            managed = supervisor.run_once()
            print(f"bot-worker[{supervisor.worker_id}] managing {managed} scope(s)", flush=True)
        else:
            supervisor.run_forever()
    finally:
        supervisor.shutdown()
        print(f"bot-worker[{supervisor.worker_id}] stopped", flush=True)


if __name__ == "__main__":
    main()
