"""Additive owner payment profile and customer payment summary endpoints.

The owner routes are gated by the configured owner account and never return a
full phone number, credential, balance or another user's data. Customer routes
return only the signed-in account's own identity and payment-ledger rows.
Every route uses the existing session/bearer authentication dependency, so
browser writes inherit the existing CSRF protection.
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException

from app.auth import AuthUser, get_current_user
from app.integrations.payments import payment_profile_options
from app.models.schemas import (
    CustomerPaymentProfileResponse,
    OwnerPaymentProfileRequest,
    OwnerPaymentProfileResponse,
)
from app.services.payment_profiles import (
    get_owner_payment_profile_store,
    is_owner,
)
from app.services.payment_transactions import list_payment_transactions

router = APIRouter(prefix="/api/payment-profiles", tags=["payment-profiles"])

_CUSTOMER_NOTE = (
    "Only your own account and payment history are shown. Owner payment and "
    "merchant settings are never included."
)
_OWNER_NOTE = (
    "Owner-only. The saved EcoCash number is stored as phone digits and shown "
    "masked. No PIN, OTP, password, card detail or provider credential is stored."
)


def _storage_error(error: Exception) -> HTTPException:
    """Return a generic 503 without leaking paths, SQL or stored values."""
    return HTTPException(
        status_code=503,
        detail={
            "code": "payment_profile_unavailable",
            "message": "Payment profile storage is unavailable. No data was changed.",
        },
    )


def _require_owner(user: AuthUser) -> None:
    if not is_owner(user):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "owner_access_required",
                "message": "Payment and merchant settings are available only to the authorised owner account.",
            },
        )


@router.get("/me", response_model=CustomerPaymentProfileResponse)
def get_customer_payment_profile(
    user: AuthUser = Depends(get_current_user),
) -> CustomerPaymentProfileResponse:
    """Return this customer's own profile, options and payment history only."""
    try:
        transactions = list_payment_transactions(user_id=user.id, limit=50)
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error(error) from error
    return CustomerPaymentProfileResponse(
        account={"id": user.id, "email": user.email},
        payment_options=payment_profile_options(),
        payment_history=transactions,
        history_count=len(transactions),
        note=_CUSTOMER_NOTE,
    )


@router.get("/owner", response_model=OwnerPaymentProfileResponse)
def get_owner_payment_profile(
    user: AuthUser = Depends(get_current_user),
) -> OwnerPaymentProfileResponse:
    """Return the owner's masked merchant profile and payment readiness."""
    _require_owner(user)
    try:
        profile = get_owner_payment_profile_store().get_for_user(user.id)
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error(error) from error
    return OwnerPaymentProfileResponse(
        ecocash_number_masked=profile["ecocash_number_masked"],
        has_ecocash_number=profile["has_ecocash_number"],
        payment_options=payment_profile_options(),
        created_at=profile["created_at"],
        updated_at=profile["updated_at"],
        note=_OWNER_NOTE,
    )


@router.post("/owner", response_model=OwnerPaymentProfileResponse)
def save_owner_payment_profile(
    payload: OwnerPaymentProfileRequest,
    user: AuthUser = Depends(get_current_user),
) -> OwnerPaymentProfileResponse:
    """Save or clear the owner's EcoCash number. Never accepts credentials."""
    _require_owner(user)
    try:
        profile = get_owner_payment_profile_store().save_for_user(
            user.id, payload.ecocash_phone_number
        )
    except ValueError as error:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_ecocash_number",
                "message": str(error),
            },
        ) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error(error) from error
    return OwnerPaymentProfileResponse(
        ecocash_number_masked=profile["ecocash_number_masked"],
        has_ecocash_number=profile["has_ecocash_number"],
        payment_options=payment_profile_options(),
        created_at=profile["created_at"],
        updated_at=profile["updated_at"],
        note=_OWNER_NOTE,
    )
