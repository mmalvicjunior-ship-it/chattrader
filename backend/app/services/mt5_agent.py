"""Authenticated job queue for the operator-controlled local Windows MT5 agent.

The hosted Render backend cannot reach a MetaTrader 5 terminal on the operator's
machine. Instead of faking connectivity or fills, the backend dispatches small
jobs to a local agent that initiates outbound authenticated HTTPS requests:

* The user triggers an authenticated, CSRF-protected MT5 endpoint.
* When ``MT5_AGENT_TOKEN`` is configured, the backend enqueues a job for that
  user and waits for the agent to claim and answer it.
* The local agent reads the real terminal through MetaQuotes' official
  ``MetaTrader5`` package and returns broker-observed data (or an honest error).
* The backend validates the broker identity and deal confirmation before
  recording any signal or execution, and never touches paper balances.

The shared secret is never logged, stored in the database or returned to the
browser. Without ``MT5_AGENT_TOKEN`` every agent operation fails closed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from app.services.mt5_trading import MT5TradingError
from app.services.paper_storage import connect, utc_now

JOB_KINDS = frozenset({"inspect", "account", "cycle", "reconnect", "preview", "execute_order", "reconcile"})
HEARTBEAT_FRESH_SECONDS = 120.0
# Longest wait_for_job timeout is 90 seconds; a job older than that cannot have
# a waiting request and must never be executed against stale settings.
JOB_MAX_AGE_SECONDS = 90.0
CLAIM_MAX_AGE_SECONDS = 90.0
# execute_order jobs may legitimately outlive the caller HTTP timeout; a late
# claimed result must still be accepted, and the claim window must cover the
# full broker round-trip (send, reconcile, report).
ORDER_PENDING_MAX_AGE_SECONDS = 90.0
ORDER_CLAIM_MAX_AGE_SECONDS = 600.0
MIN_TOKEN_LENGTH = 24
MAX_RESULT_BYTES = 256_000


class MT5AgentError(ValueError):
    """Credential-free agent authorization or protocol failure."""

    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def agent_token() -> str:
    token = str(os.getenv("MT5_AGENT_TOKEN") or "").strip()
    return token if len(token) >= MIN_TOKEN_LENGTH else ""


def configured() -> bool:
    return bool(agent_token())


def agent_id() -> str:
    """Stable non-secret identifier derived from the configured shared secret."""
    return hashlib.sha256(agent_token().encode("utf-8")).hexdigest()[:24]


def _signature(payload: dict[str, Any], token: str) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hmac.new(token.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()


def signature_for(payload: dict[str, Any]) -> str:
    """Return the HMAC the local agent must attach to a completed job result."""
    token = agent_token()
    if not token:
        raise MT5AgentError("agent_not_configured", "MT5 agent is not configured.", 503)
    return _signature(payload, token)


def verify_token(presented: str | None) -> None:
    expected = agent_token()
    if not expected:
        raise MT5AgentError("agent_not_configured", "MT5 agent is not configured.", 503)
    if not presented or not hmac.compare_digest(str(presented).strip(), expected):
        raise MT5AgentError("agent_unauthorized", "Local MT5 agent authentication failed.", 401)


def verify_result_signature(payload: dict[str, Any], presented: str | None) -> None:
    expected = agent_token()
    if not expected:
        raise MT5AgentError("agent_not_configured", "MT5 agent is not configured.", 503)
    if not presented or not hmac.compare_digest(str(presented).strip(), _signature(payload, expected)):
        raise MT5AgentError("agent_unauthorized", "Local MT5 agent result signature is invalid.", 401)


def record_heartbeat(*, last_error: str | None = None, completed: bool = False) -> None:
    with connect() as connection:
        with connection:
            if completed:
                connection.execute(
                    "INSERT INTO mt5_agent_heartbeats "
                    "(agent_id, last_seen_at, jobs_completed, last_error) "
                    "VALUES (?, ?, 1, ?) "
                    "ON CONFLICT(agent_id) DO UPDATE SET "
                    "last_seen_at = excluded.last_seen_at, "
                    "jobs_completed = mt5_agent_heartbeats.jobs_completed + 1, "
                    "last_error = excluded.last_error",
                    (agent_id(), utc_now(), last_error),
                )
            else:
                connection.execute(
                    "INSERT INTO mt5_agent_heartbeats "
                    "(agent_id, last_seen_at, jobs_completed, last_error) "
                    "VALUES (?, ?, 0, ?) "
                    "ON CONFLICT(agent_id) DO UPDATE SET "
                    "last_seen_at = excluded.last_seen_at, "
                    "last_error = excluded.last_error",
                    (agent_id(), utc_now(), last_error),
                )


def create_job(
    user_id: int,
    kind: str,
    payload: dict[str, Any],
    *,
    db_path: Any = None,
    postgres: bool | None = None,
) -> str:
    if kind not in JOB_KINDS:
        raise MT5AgentError("invalid_job", "Unsupported MT5 agent job kind.", 400)
    if not isinstance(payload, dict):
        raise MT5AgentError("invalid_job", "Job payload must be an object.", 400)
    job_id = "MT5J-" + uuid.uuid4().hex[:24]
    with connect(db_path, postgres=postgres) as connection:
        with connection:
            connection.execute(
                "INSERT INTO mt5_agent_jobs "
                "(job_id, user_id, kind, payload, status, created_at) "
                "VALUES (?, ?, ?, ?, 'pending', ?)",
                (job_id, int(user_id), kind, json.dumps(payload, sort_keys=True), utc_now()),
            )
    return job_id


def expire_stale_jobs(*, db_path: Any = None, postgres: bool | None = None) -> int:
    """Expire pending/claimed jobs abandoned by a disconnected request or crashed agent."""
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    pending_cutoff = (now - timedelta(seconds=JOB_MAX_AGE_SECONDS)).isoformat()
    claim_cutoff = (now - timedelta(seconds=CLAIM_MAX_AGE_SECONDS)).isoformat()
    order_pending_cutoff = (now - timedelta(seconds=ORDER_PENDING_MAX_AGE_SECONDS)).isoformat()
    order_claimed_cutoff = (now - timedelta(seconds=ORDER_CLAIM_MAX_AGE_SECONDS)).isoformat()
    with connect(db_path, postgres=postgres) as connection:
        with connection:
            updated = connection.execute(
                "UPDATE mt5_agent_jobs SET status = 'expired', error_code = 'agent_timeout', "
                "error_message = 'The local agent did not answer before the job expired.', "
                "completed_at = ? WHERE "
                "(status = 'pending' AND created_at < ? AND kind <> 'execute_order') OR "
                "(status = 'pending' AND created_at < ? AND kind = 'execute_order') OR "
                "(status = 'claimed' AND claimed_at < ? AND kind = 'execute_order') OR "
                "(status = 'claimed' AND claimed_at < ? AND kind <> 'execute_order')",
                (now_iso, pending_cutoff, order_pending_cutoff,
                 order_claimed_cutoff, claim_cutoff),
            )
            return int(getattr(updated, "rowcount", 0))


def claim_next_job(*, db_path: Any = None, postgres: bool | None = None) -> dict[str, Any] | None:
    """Atomically claim the oldest fresh pending job for the authenticated local agent."""
    expire_stale_jobs(db_path=db_path, postgres=postgres)
    with connect(db_path, postgres=postgres) as connection:
        with connection:
            row = connection.execute(
                "SELECT job_id, user_id, kind, payload, created_at FROM mt5_agent_jobs "
                "WHERE status = 'pending' ORDER BY created_at ASC, job_id ASC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            claimed = connection.execute(
                "UPDATE mt5_agent_jobs SET status = 'claimed', claimed_at = ? "
                "WHERE job_id = ? AND status = 'pending'",
                (utc_now(), row["job_id"]),
            )
            if not getattr(claimed, "rowcount", 1):
                return None
            payload = row["payload"]
            return {
                "job_id": row["job_id"],
                "user_id": int(row["user_id"]),
                "kind": row["kind"],
                "payload": json.loads(payload) if isinstance(payload, str) else dict(payload or {}),
                "created_at": row["created_at"],
            }


def complete_job(
    job_id: str,
    *,
    status: str,
    result: dict[str, Any] | None = None,
    error_code: str = "",
    error_message: str = "",
    db_path: Any = None,
    postgres: bool | None = None,
) -> bool:
    if status not in {"ok", "error"}:
        raise MT5AgentError("invalid_result", "Result status must be ok or error.", 422)
    serialized = ""
    if status == "ok":
        if result is None or not isinstance(result, dict):
            raise MT5AgentError("invalid_result", "A successful job must include a JSON result.", 422)
        try:
            serialized = json.dumps(result, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise MT5AgentError("invalid_result", "Job result is not valid JSON.", 422) from error
        if len(serialized.encode("utf-8")) > MAX_RESULT_BYTES:
            raise MT5AgentError("invalid_result", "Job result exceeds the size limit.", 413)
    expire_stale_jobs(db_path=db_path, postgres=postgres)
    with connect(db_path, postgres=postgres) as connection:
        with connection:
            updated = connection.execute(
                "UPDATE mt5_agent_jobs SET status = ?, result = ?, error_code = ?, "
                "error_message = ?, completed_at = ? "
                "WHERE job_id = ? AND status = 'claimed'",
                (
                    "completed" if status == "ok" else "failed",
                    serialized or None,
                    str(error_code or "")[:80] if status == "error" else None,
                    str(error_message or "")[:400] if status == "error" else None,
                    utc_now(),
                    str(job_id or ""),
                ),
            )
            return bool(getattr(updated, "rowcount", 0))


def expire_job(job_id: str, *, db_path: Any = None, postgres: bool | None = None) -> None:
    with connect(db_path, postgres=postgres) as connection:
        with connection:
            connection.execute(
                "UPDATE mt5_agent_jobs SET status = 'expired', error_code = 'agent_timeout', "
                "error_message = 'The local agent did not answer before the request timed out.', "
                "completed_at = ? WHERE job_id = ? AND status IN ('pending', 'claimed')",
                (utc_now(), job_id),
            )


def wait_for_job(
    user_id: int,
    kind: str,
    payload: dict[str, Any],
    *,
    timeout_seconds: float = 45.0,
    poll_interval: float = 0.15,
    db_path: Any = None,
    postgres: bool | None = None,
    expire_on_timeout: bool | None = None,
) -> dict[str, Any]:
    """Dispatch one job and return the agent's broker-observed answer."""
    job_id = create_job(user_id, kind, payload, db_path=db_path, postgres=postgres)
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    while True:
        with connect(db_path, postgres=postgres) as connection:
            row = connection.execute(
                "SELECT status, result, error_code, error_message FROM mt5_agent_jobs "
                "WHERE job_id = ? AND user_id = ?",
                (job_id, int(user_id)),
            ).fetchone()
        if row is not None:
            status = row["status"]
            if status == "completed":
                raw = row["result"]
                return json.loads(raw) if isinstance(raw, str) else dict(raw or {})
            if status in {"failed", "expired"}:
                code = str(row["error_code"] or "agent_failed")
                message = str(row["error_message"] or "The local MT5 agent could not complete the request.")
                raise MT5TradingError(code, message)
        # Timeout handling:
        if time.monotonic() >= deadline:
            last_status = row["status"] if row is not None else "pending"
            if expire_on_timeout is False:
                if last_status == "claimed":
                    raise MT5TradingError(
                        "agent_timeout",
                        "Agent did not complete execution before timeout.",
                        details={"job_id": job_id, "stage": "claimed"}
                    )
                # pending (or any non-claimed) -> expire and treat as unavailable
                expire_job(job_id, db_path=db_path, postgres=postgres)
                raise MT5TradingError(
                    "agent_unavailable",
                    "No local MT5 execution agent responded. Start the Windows agent and "
                    "confirm it uses the same token as the hosting environment.",
                    details={"job_id": job_id, "stage": "pending"}
                )
            # default / True: expire everything and raise unavailable
            expire_job(job_id, db_path=db_path, postgres=postgres)
            raise MT5TradingError(
                "agent_unavailable",
                "No local MT5 execution agent responded. Start the Windows agent and "
                "confirm it uses the same token as the hosting environment.",
            )
        time.sleep(poll_interval)


def agent_status(
    user_id: int, *, db_path: Any = None, postgres: bool | None = None
) -> dict[str, Any]:
    """Operator-facing honest status; never exposes the shared secret."""
    configured_now = configured()
    result: dict[str, Any] = {
        "configured": configured_now,
        "connected": False,
        "last_seen_at": None,
        "jobs_completed": 0,
        "last_error": None,
        "pending_jobs": 0,
        "instructions": (
            "Run the local Windows MT5 agent on the same PC as the logged-in "
            "MetaTrader 5 terminal, with MT5_AGENT_TOKEN matching the hosting environment."
        ),
    }
    if not configured_now:
        return result
    expire_stale_jobs(db_path=db_path, postgres=postgres)
    with connect(db_path, postgres=postgres) as connection:
        row = connection.execute(
            "SELECT last_seen_at, jobs_completed, last_error FROM mt5_agent_heartbeats "
            "WHERE agent_id = ?",
            (agent_id(),),
        ).fetchone()
        pending = connection.execute(
            "SELECT COUNT(*) AS count FROM mt5_agent_jobs WHERE user_id = ? AND status = 'pending'",
            (int(user_id),),
        ).fetchone()
    if row is not None:
        result["last_seen_at"] = row["last_seen_at"]
        result["jobs_completed"] = int(row["jobs_completed"] or 0)
        result["last_error"] = row["last_error"]
        try:
            seen = datetime.fromisoformat(str(row["last_seen_at"]).replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - seen).total_seconds()
            result["connected"] = 0 <= age <= HEARTBEAT_FRESH_SECONDS
        except ValueError:
            result["connected"] = False
    result["pending_jobs"] = int(pending["count"] or 0) if pending else 0
    return result
