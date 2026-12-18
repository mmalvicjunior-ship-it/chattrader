"""Regressions for bot startup schema readiness and error reporting.

The production ``UndefinedTable`` incident had two contributing gaps: the
bot worker could access its tables before schema initialization was known to
be complete, and the run-loop error only reported the exception class name
(so the missing table and failing SQL were invisible on the dashboard).
These tests lock down both behaviours without touching any real database.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace


class _UndefinedTable(Exception):
    """Stand-in for psycopg.errors.UndefinedTable with its real detail text."""

    def __init__(self) -> None:
        super().__init__(
            'relation "bot_state" does not exist\n'
            'LINE 1: SELECT payload FROM bot_state WHERE user_id = ...'
        )


def test_bot_worker_initializes_schema_before_discovery(monkeypatch):
    """The CLI worker completes additive schema init before any scope scan."""
    import run_bot_worker

    calls: list[str] = []

    monkeypatch.setattr(
        run_bot_worker,
        "ensure_schema_initialized",
        lambda: calls.append("ensure_schema"),
    )
    monkeypatch.setattr(
        run_bot_worker,
        "discover_sqlite_scopes",
        lambda: calls.append("discover") or [],
    )
    monkeypatch.setattr(
        run_bot_worker,
        "using_postgres",
        lambda: False,
    )
    monkeypatch.setattr(sys, "argv", ["run_bot_worker.py", "--once"])

    run_bot_worker.main()

    assert calls == ["ensure_schema", "discover"]


def test_supervisor_initializes_schema_before_first_scan(monkeypatch):
    """A programmatic supervisor owns the same startup barrier."""
    from app.services import bot_worker as worker_module

    calls: list[str] = []
    monkeypatch.setattr(
        worker_module,
        "ensure_schema_initialized",
        lambda: calls.append("ensure_schema"),
    )
    monkeypatch.setattr(
        worker_module,
        "discover_sqlite_scopes",
        lambda: calls.append("discover") or [],
    )
    monkeypatch.setattr(worker_module, "using_postgres", lambda: False)

    supervisor = worker_module.BotWorkerSupervisor(scan_seconds=0.05)
    supervisor.run_once()
    supervisor.run_once()

    assert calls.count("ensure_schema") == 1
    assert calls[0] == "ensure_schema"
    assert calls[1] == "discover"


def test_run_loop_records_full_undefined_table_detail(tmp_path, monkeypatch):
    """The dashboard error includes the missing table and failing SQL."""
    from app.services import bot_trading as bot_module
    from app.services.paper_trading import PaperTradingAccount

    service = bot_module.AutomatedPaperTradingService(
        PaperTradingAccount(db_path=tmp_path / "paper.sqlite3"),
        manage_worker_thread=True,
    )
    worker = SimpleNamespace(session=SimpleNamespace(), event=SimpleNamespace(is_set=lambda: False))
    session = worker.session
    session.symbol = "BTCUSD"
    session.interval = "1d"
    session.manual_paused = False
    service._session = session
    service._worker = worker
    service._status = "Running"
    service._worker_id = None

    reasons: list[str] = []
    monkeypatch.setattr(service, "_error_locked", lambda reason, **_kw: reasons.append(reason))
    monkeypatch.setattr(service, "evaluate_once", lambda _worker: (_ for _ in ()).throw(_UndefinedTable()))

    service._run_loop(worker)

    assert len(reasons) == 1
    assert "UndefinedTable" in reasons[0]
    assert 'bot_state' in reasons[0]
    assert 'SELECT payload FROM bot_state' in reasons[0]
    assert "stopped instead of retrying indefinitely" in reasons[0]
