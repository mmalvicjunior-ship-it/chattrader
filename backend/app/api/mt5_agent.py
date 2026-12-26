"""Machine-to-machine endpoints for the local Windows MT5 execution agent.

The agent initiates outbound HTTPS requests to the hosted backend using a
shared secret in ``X-MT5-Agent-Token``. There are no browser cookies here, so
cookie CSRF protection does not apply; every result is additionally HMAC-signed.
Browser access to ``/api/mt5-agent/status`` remains cookie- and CSRF-protected.
"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Header, HTTPException

from app.auth import AuthUser, get_current_user
from app.services import mt5_agent
from app.services.paper_storage import utc_now

router = APIRouter(tags=["mt5-agent"])

TOKEN_HEADER = "X-MT5-Agent-Token"
SIGNATURE_HEADER = "X-MT5-Agent-Signature"
_ALLOWED_RESULT_FIELDS = {
    "job_id", "status", "result", "error_code", "error_message", "signature",
}


def _agent_error(error: mt5_agent.MT5AgentError) -> HTTPException:
    return HTTPException(
        status_code=error.status_code,
        detail={"code": error.code, "message": error.message},
    )


def _authenticate(token: str | None) -> None:
    try:
        mt5_agent.verify_token(token)
    except mt5_agent.MT5AgentError as error:
        raise _agent_error(error) from error


@router.post("/api/mt5-agent/poll")
def poll_agent_job(
    x_mt5_agent_token: str | None = Header(default=None, alias=TOKEN_HEADER),
) -> dict:
    """Claim the next pending job for this operator-controlled local agent."""
    _authenticate(x_mt5_agent_token)
    try:
        mt5_agent.record_heartbeat()
        job = mt5_agent.claim_next_job()
    except mt5_agent.MT5AgentError as error:
        raise _agent_error(error) from error
    return {"job": job, "server_time": utc_now()}


@router.post("/api/mt5-agent/result")
def submit_agent_result(
    payload: dict = Body(...),
    x_mt5_agent_token: str | None = Header(default=None, alias=TOKEN_HEADER),
    x_mt5_agent_signature: str | None = Header(default=None, alias=SIGNATURE_HEADER),
) -> dict:
    """Accept one signed broker observation from the local agent."""
    _authenticate(x_mt5_agent_token)
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=422,
            detail={"code": "validation_failed", "message": "Request body must be a JSON object."},
        )
    unknown = sorted(str(key) for key in payload if str(key) not in _ALLOWED_RESULT_FIELDS)
    if unknown:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "validation_failed",
                "message": f"Unsupported field(s): {', '.join(unknown)}.",
            },
        )
    signature = str(payload.get("signature") or x_mt5_agent_signature or "").strip()
    signed_payload = {
        "job_id": str(payload.get("job_id") or ""),
        "status": str(payload.get("status") or ""),
        "result": payload.get("result"),
        "error_code": str(payload.get("error_code") or ""),
        "error_message": str(payload.get("error_message") or ""),
    }
    try:
        mt5_agent.verify_result_signature(signed_payload, signature)
        accepted = mt5_agent.complete_job(
            signed_payload["job_id"],
            status=signed_payload["status"],
            result=signed_payload["result"],
            error_code=signed_payload["error_code"],
            error_message=signed_payload["error_message"],
        )
        mt5_agent.record_heartbeat(
            completed=signed_payload["status"] == "ok",
            last_error=(
                signed_payload["error_message"][:400] or signed_payload["error_code"]
                if signed_payload["status"] == "error" else None
            ),
        )
    except mt5_agent.MT5AgentError as error:
        raise _agent_error(error) from error
    if not accepted:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "job_not_claimable",
                "message": "Job is unknown, expired or already completed.",
            },
        )
    return {"accepted": True}


@router.get("/api/mt5-agent/status")
def get_agent_status(user: AuthUser = Depends(get_current_user)) -> dict:
    """Honest local-agent connection status for the signed-in user."""
    return {"agent": mt5_agent.agent_status(user.id)}
