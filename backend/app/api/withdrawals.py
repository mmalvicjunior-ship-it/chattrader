"""Authenticated withdrawal requests, verified balances, audit and webhooks.

No endpoint here accepts a PIN, OTP, card number, CVV or banking password, and
no endpoint claims a payout has been sent without a signed provider webhook.
"""

from __future__ import annotations

import json
import os
import sqlite3

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request

from app.auth import AuthUser, get_current_user
from app.services.payment_profiles import is_owner
from app.services.withdrawals import (
    WithdrawalError,
    create_withdrawal_request,
    get_verified_destinations,
    list_withdrawal_requests,
    transition_withdrawal,
    withdrawable_balance,
    withdrawal_audit_history,
    withdrawal_capabilities,
    sync_verified_destinations,
    verify_webhook_signature,
)

router = APIRouter(tags=["withdrawals"])
_ALLOWED_CREATE = {"method", "amount_cents", "currency", "client_request_id"}
_ALLOWED_OWNER_STATUS = {"status", "note"}
_OWNER_TRANSITIONS = {"pending", "approved", "rejected"}


def _raise_error(error: WithdrawalError) -> HTTPException:
    return HTTPException(
        status_code=error.status_code,
        detail={"code": error.code, "message": error.message},
    )


def _storage_error() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            "code": "withdrawal_storage_unavailable",
            "message": "Withdrawal storage is temporarily unavailable.",
        },
    )


def _reject_unknown_fields(payload: object, allowed: set[str]) -> dict:
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=422,
            detail={"code": "validation_failed", "message": "Request body must be a JSON object."},
        )
    unknown = sorted(str(key) for key in payload if str(key) not in allowed)
    if unknown:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "validation_failed",
                "message": f"Unsupported field(s): {', '.join(unknown)}.",
            },
        )
    return payload


@router.get("/api/withdrawals/capabilities")
def get_withdrawal_capabilities(
    user: AuthUser = Depends(get_current_user),
) -> dict:
    return withdrawal_capabilities()


@router.get("/api/withdrawals/balance")
def get_withdrawable_balance(
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Verified broker settled balance vs withdrawable funds (no paper funds)."""
    sync_verified_destinations(user.id, user.email)
    payload = withdrawable_balance(user.id)
    payload["destinations"] = get_verified_destinations(user.id)
    return payload


@router.get("/api/withdrawals/requests")
def get_withdrawal_requests(
    limit: int = Query(default=50, ge=1, le=500),
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Return only the signed-in user's withdrawal requests (owner sees all)."""
    requests = (
        list_withdrawal_requests(limit=limit)
        if is_owner(user)
        else list_withdrawal_requests(user_id=user.id, limit=limit)
    )
    return {"requests": requests, "count": len(requests)}


@router.post("/api/withdrawals/requests", status_code=201)
def post_withdrawal_request(
    payload: dict = Body(...),
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Create a duplicate-protected withdrawal request; no payout is sent."""
    body = _reject_unknown_fields(payload, _ALLOWED_CREATE)
    try:
        return create_withdrawal_request(
            user.id,
            user.email,
            method=body.get("method"),
            amount_cents=body.get("amount_cents"),
            currency=body.get("currency", ""),
            client_request_id=body.get("client_request_id"),
        )
    except WithdrawalError as error:
        raise _raise_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.get("/api/withdrawals/requests/{request_id}/audit")
def get_withdrawal_audit(
    request_id: str,
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Audit history for the user's own request, or any request for the owner."""
    events = withdrawal_audit_history(
        request_id, user_id=None if is_owner(user) else user.id
    )
    if not events:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "withdrawal_not_found",
                "message": "Withdrawal request not found.",
            },
        )
    return {"request_id": request_id, "events": events}


@router.post("/api/withdrawals/owner/{request_id}/status")
def post_owner_withdrawal_status(
    request_id: str,
    payload: dict = Body(...),
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Owner review transitions; processing/completion require provider webhook."""
    if not is_owner(user):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "owner_access_required",
                "message": "Withdrawal review is available only to the authorised owner account.",
            },
        )
    body = _reject_unknown_fields(payload, _ALLOWED_OWNER_STATUS)
    target = str(body.get("status") or "").strip().lower()
    if target not in _OWNER_TRANSITIONS:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "validation_failed",
                "message": "Owners may only move requests to pending, approved or rejected.",
            },
        )
    try:
        return transition_withdrawal(
            request_id, target, actor="owner",
            note=str(body.get("note") or f"Owner set status to {target}.")[:300],
        )
    except WithdrawalError as error:
        raise _raise_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/withdrawals/callbacks/provider")
async def post_withdrawal_webhook(
    request: Request,
    x_chattrader_timestamp: str | None = Header(default=None),
    x_chattrader_signature: str | None = Header(default=None),
) -> dict:
    """Signed payout-provider status update; browser messages are never trusted."""
    secret = (os.getenv("WITHDRAWAL_WEBHOOK_SECRET") or "").strip()
    if not secret:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "webhook_not_configured",
                "message": "Withdrawal provider callbacks are not configured.",
            },
        )
    raw = await request.body()
    if not verify_webhook_signature(raw, x_chattrader_timestamp, x_chattrader_signature, secret):
        raise HTTPException(
            status_code=401,
            detail={
                "code": "invalid_webhook_signature",
                "message": "Provider callback signature verification failed.",
            },
        )
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise _raise_error(WithdrawalError(422, "validation_failed", "Malformed callback.")) from error
    if not isinstance(payload, dict):
        raise _raise_error(WithdrawalError(422, "validation_failed", "Malformed callback."))
    target = str(payload.get("status") or "").strip().lower()
    if target not in {"processing", "completed", "failed"}:
        raise _raise_error(WithdrawalError(422, "validation_failed", "Unsupported callback status."))
    allowed = set(payload) & {
        "request_id", "status", "amount_cents", "provider_reference", "event_id"
    }
    if len(allowed) != len(payload):
        raise _raise_error(WithdrawalError(422, "validation_failed", "Unsupported callback field(s)."))
    try:
        return transition_withdrawal(
            str(payload.get("request_id") or ""),
            target,
            actor="provider_webhook",
            note="Signed provider payout status update.",
            provider_reference=str(payload.get("provider_reference") or "")[:128] or None,
            provider_event_id=str(payload.get("event_id") or "")[:128] or None,
            amount_cents=payload.get("amount_cents"),
        )
    except WithdrawalError as error:
        raise _raise_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error
