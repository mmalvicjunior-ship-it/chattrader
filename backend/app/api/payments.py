"""Authenticated payment-capability endpoints (read-only, informational).

There is deliberately no deposit, withdrawal or transfer endpoint here, and
this router accepts no request body at all: EcoCash is registered as coming
soon with deposits and withdrawals disabled, and no payment credential of
any kind is collected. See ``app.integrations.payments`` for the registry
that a future, separately authorised integration must extend.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from app.auth import AuthUser, get_current_user
from app.integrations.payments import payments_capabilities_response

router = APIRouter(tags=["payments"])


@router.get("/api/payments/capabilities")
def get_payment_capabilities(
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Report payment-provider readiness for the signed-in user's UI.

    EcoCash reports ``coming_soon`` with deposits and withdrawals disabled;
    paper-trading funds are virtual-only and never withdrawable.
    """
    return payments_capabilities_response()
