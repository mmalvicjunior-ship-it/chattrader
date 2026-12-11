"""Lazily-created, per-user paper-trading services.

With the SQLite default every real account gets its own files under
``USER_DATA_ROOT``. When PostgreSQL is configured the same per-user services are
created without files and scoped by ``(user_id, namespace)`` in the shared
database. The legacy in-process singletons remain reserved for the test bypass
user (id 0) so existing tests and the untouched personal paper database keep
working exactly as before.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path

from app.services.bot_trading import AutomatedPaperTradingService
from app.services.database import database_key, using_postgres
from app.services.demo_simulation import DemoSimulationService
from app.services.paper_trading import PaperTradingAccount

# backend/app/services/user_services.py -> parents[2] is the backend directory.
_BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_USER_DATA_ROOT = _BACKEND_DIR / "data" / "users"


@dataclass
class UserServices:
    user_id: int
    paper_account: PaperTradingAccount
    bot: AutomatedPaperTradingService
    demo_simulation: DemoSimulationService


def resolve_user_data_root() -> Path:
    configured = os.getenv("USER_DATA_ROOT")
    root = Path(configured) if configured else DEFAULT_USER_DATA_ROOT
    root = root.expanduser()
    if not root.is_absolute():
        root = _BACKEND_DIR / root
    return root.resolve()


def initialize_user_data_root() -> Path:
    """Create the configured per-user storage root and verify it is a directory."""
    root = resolve_user_data_root()
    if using_postgres():
        # PostgreSQL keeps every ledger in the shared database; no local files
        # or directories are needed, so deployment never writes to the checkout.
        return root
    root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        raise RuntimeError(f"USER_DATA_ROOT is not a directory: {root}")
    return root


def _user_directory(user_id: int) -> Path:
    return resolve_user_data_root() / f"user-{int(user_id)}"


def _bot_manage_thread() -> bool:
    """API processes spawn bot threads unless a dedicated worker is deployed.

    Set ``BOT_EXECUTION_MODE=external`` on the API (e.g. Vercel) when the
    separate bot worker process owns execution; the API then only writes
    durable START/STOP/settings intent through the shared database.
    """
    return (os.getenv("BOT_EXECUTION_MODE") or "").strip().lower() != "external"


def _build_services(user_id: int) -> UserServices:
    if using_postgres():
        paper = PaperTradingAccount(user_id=user_id, namespace="paper")
        bot = AutomatedPaperTradingService(
            paper, manage_worker_thread=_bot_manage_thread()
        )
        demo = DemoSimulationService(user_id=user_id, namespace="demo")
        return UserServices(
            user_id=int(user_id),
            paper_account=paper,
            bot=bot,
            demo_simulation=demo,
        )

    directory = _user_directory(user_id)
    directory.mkdir(parents=True, exist_ok=True)
    paper = PaperTradingAccount(db_path=directory / "paper_trading.sqlite3")
    bot = AutomatedPaperTradingService(
        paper, manage_worker_thread=_bot_manage_thread()
    )
    demo = DemoSimulationService(
        db_path=directory / "demo_simulation.sqlite3"
    )
    return UserServices(
        user_id=int(user_id),
        paper_account=paper,
        bot=bot,
        demo_simulation=demo,
    )


_cache_lock = threading.RLock()
_cache: dict[tuple[object, int], UserServices] = {}


def get_user_services(user_id: int) -> UserServices:
    """Return cached services for a real user, creating isolated storage once."""
    numeric_id = int(user_id)
    if numeric_id <= 0:
        raise ValueError("The legacy bypass user has no per-user services.")
    prefix: object = (
        database_key()
        if using_postgres()
        else ("sqlite", str(resolve_user_data_root()))
    )
    key = (prefix, numeric_id)
    with _cache_lock:
        services = _cache.get(key)
        if services is None:
            services = _build_services(numeric_id)
            _cache[key] = services
        return services


def clear_user_services() -> None:
    """Test helper: drop cached services so a new USER_DATA_ROOT is honoured."""
    with _cache_lock:
        _cache.clear()


def shutdown_user_services() -> None:
    """Stop per-user workers without resetting or changing their account ledgers."""
    with _cache_lock:
        services = tuple(_cache.values())

    failures: list[tuple[str, Exception]] = []
    for service in services:
        try:
            status = service.bot.shutdown()
            if status.status not in {"Stopped", "Idle"}:
                raise RuntimeError(
                    f"bot worker for user {service.user_id} is still {status.status}"
                )
        except Exception as error:
            failures.append((f"bot for user {service.user_id}", error))
        try:
            service.demo_simulation.shutdown()
        except Exception as error:
            failures.append((f"demo worker for user {service.user_id}", error))

    if failures:
        details = "; ".join(f"{name}: {error}" for name, error in failures)
        raise RuntimeError(f"One or more user workers failed to stop: {details}") from failures[0][1]
