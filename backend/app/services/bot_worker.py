"""Dedicated persistent bot worker supervision.

The API process and this worker process coordinate only through durable
database state (the ``bot_state`` row beside each paper ledger):

* API (``BOT_EXECUTION_MODE=external``): writes durable START/STOP/settings
  intent, never spawns the trading thread, and reads worker progress back
  from the database on every status request.
* Worker (this module): discovers accounts whose durable bot session is
  active, claims the per-account lease atomically (exactly one worker wins),
  and runs the existing :class:`AutomatedPaperTradingService` thread for that
  account only. Before every order the owning worker re-checks the durable
  record (lease, session, status, processed candle), so a STOP persisted by
  the API — or a lease takeover — prevents further fills.
* Browser/API restarts do not touch this process. Worker restarts recover
  the same durable session after lease expiry (or immediately after a
  graceful lease release on shutdown).

Run it with ``backend/run_bot_worker.py``. It must be a long-lived process:
serverless/frozen hosts cannot provide that (see the hosting notes in
``backend/README.md``), and a sleeping host suspends execution honestly
rather than running continuously.
"""

from __future__ import annotations

import os
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

from app.services.bot_trading import (
    ACTIVE_STATUSES,
    POLL_SECONDS,
    AutomatedPaperTradingService,
)
from app.services.database import using_postgres
from app.services.paper_storage import (
    ensure_schema_initialized,
    list_bot_state_scopes,
    load_bot_state_record,
)
from app.services.paper_trading import PaperTradingAccount
from app.services.user_services import resolve_user_data_root

DESIRED_ACTIVE_STATUSES = ACTIVE_STATUSES | {"Stopping"}


def make_worker_id() -> str:
    """Unique durable-lease owner identity for one worker process."""
    host = (os.getenv("HOSTNAME") or "worker").strip() or "worker"
    return f"bot-worker-{host}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


@dataclass(frozen=True)
class BotAccountScope:
    """One paper account the worker may own: a PG scope or a SQLite file."""

    user_id: int
    namespace: str = "paper"
    db_path: Path | None = None

    @property
    def key(self) -> tuple[int, str, str]:
        return (int(self.user_id), str(self.namespace), str(self.db_path or ""))


def _record_is_desired_active(record: dict | None) -> bool:
    if not record or record.get("payload") is None:
        return False
    return record["payload"].get("status") in DESIRED_ACTIVE_STATUSES


def discover_postgres_scopes() -> list[BotAccountScope]:
    """All PostgreSQL scopes whose durable bot session wants to run."""
    scopes: list[BotAccountScope] = []
    for user_id, namespace in list_bot_state_scopes(postgres=True):
        record = load_bot_state_record(
            postgres=True, user_id=user_id, namespace=namespace
        )
        if _record_is_desired_active(record):
            scopes.append(BotAccountScope(user_id=user_id, namespace=namespace))
    return scopes


def discover_sqlite_scopes(root: Path | None = None) -> list[BotAccountScope]:
    """SQLite scopes: per-user files under USER_DATA_ROOT plus the legacy file."""
    scopes: list[BotAccountScope] = []
    root = root or resolve_user_data_root()
    if root.is_dir():
        for directory in sorted(root.glob("user-*")):
            db_path = directory / "paper_trading.sqlite3"
            if not db_path.is_file():
                continue
            try:
                user_id = int(directory.name.split("-", 1)[1])
            except (IndexError, ValueError):
                continue
            record = load_bot_state_record(db_path)
            if _record_is_desired_active(record):
                scopes.append(BotAccountScope(user_id=user_id, db_path=db_path))
    return scopes


def default_account_factory(scope: BotAccountScope) -> PaperTradingAccount:
    if using_postgres():
        return PaperTradingAccount(user_id=scope.user_id, namespace=scope.namespace)
    if scope.db_path is None:
        raise ValueError("SQLite bot scope requires a database path.")
    return PaperTradingAccount(db_path=scope.db_path)


class BotWorkerSupervisor:
    """Owns one leased bot thread per active account scope in this process."""

    def __init__(
        self,
        *,
        worker_id: str | None = None,
        poll_seconds: float = POLL_SECONDS,
        scan_seconds: float = 5.0,
        account_factory=None,
        scopes_provider=None,
    ) -> None:
        self.worker_id = worker_id or make_worker_id()
        self._poll_seconds = max(0.01, float(poll_seconds))
        self._scan_seconds = max(0.05, float(scan_seconds))
        self._account_factory = account_factory or default_account_factory
        self._scopes_provider = scopes_provider or (
            discover_postgres_scopes if using_postgres() else discover_sqlite_scopes
        )
        self._managed: dict[tuple[int, str, str], AutomatedPaperTradingService] = {}
        self._lock = threading.Lock()
        self.stop_event = threading.Event()
        # One startup barrier before any scope is discovered or claimed; the
        # DDL is idempotent, so a long-lived worker heals a schema changed
        # while it slept without dropping or rewriting existing rows.
        self._schema_ready = False

    @property
    def managed_scopes(self) -> set[tuple[int, str, str]]:
        with self._lock:
            return set(self._managed)

    def _drop(self, key: tuple[int, str, str], service: AutomatedPaperTradingService) -> None:
        try:
            service.release_lease()
        except Exception:
            pass
        with self._lock:
            if self._managed.get(key) is service:
                del self._managed[key]

    def _cleanup_finished_locked(self) -> None:
        with self._lock:
            items = list(self._managed.items())
        for key, service in items:
            worker = service._worker  # same package; thread liveness only
            thread_alive = bool(
                worker is not None
                and worker.thread is not None
                and worker.thread.is_alive()
            )
            if not service.lease_owned or not thread_alive:
                # Either we never won the lease, or the owning thread has
                # exited (finished, stopped, lost lease, or errored). Release
                # and let the next scan recover/retry from durable state.
                self._drop(key, service)

    def run_once(self) -> int:
        """One discovery/claim pass. Returns the number of scopes now managed."""
        if self.stop_event.is_set():
            return len(self.managed_scopes)
        if not self._schema_ready:
            # Required tables/columns must exist before the bot reads bot_state
            # or the paper ledger. Fail loudly here rather than letting a
            # query-time UndefinedTable stop an already-running bot loop.
            ensure_schema_initialized()
            self._schema_ready = True
        self._cleanup_finished_locked()
        try:
            scopes = self._scopes_provider()
        except Exception:
            return len(self.managed_scopes)
        for scope in scopes:
            with self._lock:
                if scope.key in self._managed:
                    continue
            account = self._account_factory(scope)
            service = AutomatedPaperTradingService(
                account,
                poll_seconds=self._poll_seconds,
                worker_id=self.worker_id,
                manage_worker_thread=True,
            )
            if not service.lease_owned:
                # Another worker holds this account (or the session finished
                # between discovery and claim). Never trade without the lease.
                continue
            with self._lock:
                self._managed[scope.key] = service
        return len(self.managed_scopes)

    def shutdown(self) -> None:
        """Stop owned threads (preserving durable intent) and release leases."""
        self.stop_event.set()
        with self._lock:
            services = list(self._managed.values())
            self._managed.clear()
        for service in services:
            try:
                service.shutdown()
            except Exception:
                pass
            try:
                service.release_lease()
            except Exception:
                pass

    def run_forever(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.run_once()
            except Exception as error:  # keep the supervised process alive
                print(f"bot-worker[{self.worker_id}]: scan failed: {error}", flush=True)
            self.stop_event.wait(self._scan_seconds)
