"""Payment endpoints: capabilities, shared ledger, provider callbacks.

EcoCash and credit/debit-card readiness live here in sandbox/unavailable
mode only, through one shared owner-scoped ledger:

* ``GET /api/payments/capabilities`` — session-gated, read-only readiness for
  both providers (EcoCash and the card gateway).
* ``POST /api/payments/transactions`` — create a ledger transaction through
  the selected provider (``payment_method``: ``ecocash`` or ``card``). Only
  sandbox (mock) providers can create rows today; the default ``unavailable``
  mode and the recognised-but-inert ``live`` mode both fail closed with a
  typed 503. Card creation models starting an authorised gateway's hosted
  checkout — requests may carry only ``payment_method``/``provider_id``,
  ``kind``, ``amount_cents``, ``currency`` and an optional idempotent
  ``client_reference``; any other field (card numbers, CVVs, EcoCash PINs or
  anything credential-shaped) is rejected, and references/statuses are always
  server-generated.
* ``GET /api/payments/transactions`` / ``GET .../{reference}`` — the signed-in
  user's own ledger history across both methods (owner-scoped; other users'
  rows look absent), optionally filtered by ``payment_method``.
* ``POST .../{reference}/initiate`` and ``.../check-status`` — opt-in sandbox
  provider operations. Initiation returns only the public hosted-checkout URL;
  the signed poll URL stays server-side. Status polls are authenticated with
  the provider's own signature and amount/reference checks; timeouts,
  failures and malformed replies are typed errors, never invented successes.
* ``POST .../{reference}/cancel`` and ``POST .../{reference}/mock-confirm``
  (sandbox only) — enforced state transitions on the caller's own rows.
* ``POST .../{reference}/refund-request`` and ``.../mock-confirm-refund``
  (sandbox cards only) — refund status tracked separately from payment status.
* ``POST /api/payments/callbacks/ecocash``, ``.../callbacks/card`` and
  ``.../callbacks/paynow`` — unauthenticated provider webhooks. JSON callbacks
  require HMAC-SHA256 verification over ``timestamp + "." + raw_body`` with a
  freshness window; Paynow-style form status updates require the documented
  SHA-512 hash over the decoded values. Without configured provider secrets
  they fail closed (503) and change nothing. Browser messages are never trusted.

No endpoint here reads or writes a paper-trading account: simulated balances
are virtual-only and can never be funded from, or paid out to, a payment
provider. Cookie-authenticated writes are CSRF-protected by ``get_current_user``;
the callback is the sole exception and relies on its signature instead.
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request

from app.auth import AuthUser, get_current_user
from app.integrations.payments import paynow_readiness, payments_capabilities_response
from app.services.payment_profiles import is_owner, resolve_owner_user_id
from app.services.payment_transactions import (
    PaymentError,
    apply_paynow_status_update,
    apply_provider_callback,
    cancel_payment_transaction,
    check_sandbox_transaction_status,
    confirm_sandbox_refund,
    confirm_sandbox_transaction,
    create_payment_transaction,
    get_payment_transaction,
    initiate_sandbox_transaction,
    list_payment_transactions,
    owner_payment_dashboard,
    request_payment_refund,
    set_payment_settlement_status,
)
router = APIRouter(tags=["payments"])

_ALLOWED_CREATE_FIELDS = {
    "kind", "amount_cents", "currency", "client_reference",
    "payment_method", "provider_id", "selected_method",
}
_ALLOWED_CONFIRM_FIELDS = {"outcome"}


def _raise_payment_error(error: PaymentError) -> HTTPException:
    # Safe, typed failures only: a stable machine code plus a plain message.
    # No storage paths, SQL, provider values or secrets ever reach clients.
    return HTTPException(
        status_code=error.status_code,
        detail={"code": error.code, "message": error.message},
    )


def _storage_error() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            "code": "storage_unavailable",
            "message": "Payment storage is temporarily unavailable.",
        },
    )


def _reject_unknown_fields(payload: object, allowed: set[str]) -> dict:
    if payload is None:
        return {}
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


@router.get("/api/payments/capabilities")
def get_payment_capabilities(
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Report payment-provider readiness for the signed-in user's UI.

    EcoCash and the card gateway each report ``coming_soon`` (or
    ``sandbox``/``unavailable`` from their operator-configured modes) with
    deposits/withdrawals disabled and live processing always off;
    paper-trading funds are virtual-only and never withdrawable.
    """
    return payments_capabilities_response()


@router.get("/api/payments/owner-dashboard")
def get_owner_payment_dashboard(
    limit: int = Query(default=200, ge=1, le=500),
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Owner-only totals, method breakdown, verification and settlement status."""
    if not is_owner(user):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "owner_access_required",
                "message": "Payment settlement data is available only to the authorised owner account.",
            },
        )
    payload = owner_payment_dashboard(limit=limit)
    payload["paynow_readiness"] = paynow_readiness()
    return payload


@router.post("/api/payments/owner-dashboard/settlement")
def post_owner_settlement_status(
    payload: dict = Body(...),
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Record Paynow settlement status on a provider-verified transaction."""
    if not is_owner(user):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "owner_access_required",
                "message": "Only the authorised owner account can record settlement.",
            },
        )
    body = _reject_unknown_fields(payload, {"reference", "settlement_status"})
    try:
        return set_payment_settlement_status(
            reference=str(body.get("reference") or ""),
            settlement_status=body.get("settlement_status"),
        )
    except PaymentError as error:
        raise _raise_payment_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/payments/transactions", status_code=201)
def create_transaction_endpoint(
    payload: dict = Body(default_factory=dict),
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Create a pending payment-ledger transaction (sandbox provider only)."""
    body = _reject_unknown_fields(payload, _ALLOWED_CREATE_FIELDS)
    try:
        return create_payment_transaction(
            user_id=user.id,
            kind=body.get("kind"),
            amount_cents=body.get("amount_cents"),
            currency=body.get("currency", ""),
            client_reference=body.get("client_reference"),
            provider_id=body.get("provider_id"),
            payment_method=body.get("payment_method"),
            # Server-derived merchant association and identity: customers
            # cannot choose the owner profile, email or another user's records.
            merchant_owner_user_id=resolve_owner_user_id(),
            selected_method=body.get("selected_method"),
            customer_email=user.email,
        )
    except PaymentError as error:
        raise _raise_payment_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.get("/api/payments/transactions")
def list_transactions_endpoint(
    limit: int = Query(default=50, ge=1, le=200),
    payment_method: str | None = Query(default=None),
    provider_id: str | None = Query(default=None),
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """List the signed-in user's own payment transactions, newest first."""
    try:
        transactions = list_payment_transactions(
            user_id=user.id, limit=limit,
            provider_id=provider_id, payment_method=payment_method,
        )
    except PaymentError as error:
        raise _raise_payment_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error
    return {"transactions": transactions, "count": len(transactions)}


@router.get("/api/payments/transactions/{reference}")
def get_transaction_endpoint(
    reference: str,
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Return one of the signed-in user's transactions (404 otherwise)."""
    try:
        transaction = get_payment_transaction(user_id=user.id, reference=reference)
    except PaymentError as error:
        raise _raise_payment_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error
    if transaction is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "transaction_not_found",
                "message": "Payment transaction not found.",
            },
        )
    return transaction


@router.post("/api/payments/transactions/{reference}/initiate")
def initiate_transaction_endpoint(
    reference: str,
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Start the caller's sandbox checkout; never exposes the poll URL."""
    try:
        return initiate_sandbox_transaction(user_id=user.id, reference=reference)
    except PaymentError as error:
        raise _raise_payment_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/payments/transactions/{reference}/check-status")
def check_transaction_status_endpoint(
    reference: str,
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Refresh one sandbox transaction from its authenticated provider."""
    try:
        return check_sandbox_transaction_status(user_id=user.id, reference=reference)
    except PaymentError as error:
        raise _raise_payment_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/payments/transactions/{reference}/cancel")
def cancel_transaction_endpoint(
    reference: str,
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Cancel the caller's pending transaction (idempotent once cancelled)."""
    try:
        return cancel_payment_transaction(user_id=user.id, reference=reference)
    except PaymentError as error:
        raise _raise_payment_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/payments/transactions/{reference}/mock-confirm")
def mock_confirm_transaction_endpoint(
    reference: str,
    payload: dict = Body(default_factory=dict),
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Apply a mock sandbox outcome (successful/failed). Sandbox only.

    This is a development/testing affordance for the mock provider; it never
    moves any balance and is rejected whenever sandbox mode is disabled.
    """
    body = _reject_unknown_fields(payload, _ALLOWED_CONFIRM_FIELDS)
    try:
        return confirm_sandbox_transaction(
            user_id=user.id, reference=reference, outcome=body.get("outcome")
        )
    except PaymentError as error:
        raise _raise_payment_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/payments/transactions/{reference}/refund-request")
def refund_request_endpoint(
    reference: str,
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Request a refund on the caller's successful card payment (tracked)."""
    try:
        return request_payment_refund(user_id=user.id, reference=reference)
    except PaymentError as error:
        raise _raise_payment_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/payments/transactions/{reference}/mock-confirm-refund")
def mock_confirm_refund_endpoint(
    reference: str,
    payload: dict = Body(default_factory=dict),
    user: AuthUser = Depends(get_current_user),
) -> dict:
    """Apply a mock gateway refund outcome (sandbox card payments only)."""
    body = _reject_unknown_fields(payload, _ALLOWED_CONFIRM_FIELDS)
    try:
        return confirm_sandbox_refund(
            user_id=user.id, reference=reference, outcome=body.get("outcome")
        )
    except PaymentError as error:
        raise _raise_payment_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


async def _handle_provider_callback(request: Request, provider_id: str) -> dict:
    raw_body = await request.body()
    try:
        transaction = apply_provider_callback(
            raw_body,
            request.headers.get("x-payment-timestamp"),
            request.headers.get("x-payment-signature"),
            provider_id=provider_id,
        )
    except PaymentError as error:
        raise _raise_payment_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error
    return {"status": "processed", "transaction": transaction}


@router.post("/api/payments/callbacks/ecocash")
async def ecocash_callback_endpoint(request: Request) -> dict:
    """EcoCash callback webhook — signature-verified, fail-closed.

    Deliberately unauthenticated and CSRF-exempt: trust comes solely from the
    HMAC-SHA256 signature over ``timestamp + "." + raw_body`` (headers
    ``X-Payment-Timestamp`` / ``X-Payment-Signature``). Without a configured
    callback secret the endpoint returns 503 and changes nothing. Replayed
    provider event ids are idempotent; conflicting terminal states are 409.
    """
    return await _handle_provider_callback(request, "ecocash")


@router.post("/api/payments/callbacks/card")
async def card_callback_endpoint(request: Request) -> dict:
    """Card-gateway callback webhook — signature-verified, fail-closed.

    Same trust model as EcoCash, scoped to the card provider: only a
    correctly signed gateway confirmation (success/decline/cancel) can move
    a card transaction out of ``pending`` — a browser return message cannot.
    """
    return await _handle_provider_callback(request, "card_gateway")


@router.post("/api/payments/callbacks/paynow")
async def paynow_status_update_endpoint(request: Request) -> dict:
    """Paynow-style signed form status update — fail-closed and idempotent.

    Trust comes solely from the SHA-512 hash over the decoded form values,
    verified with the operator's server-side integration key. The reference
    prefix scopes the update to EcoCash or the card gateway; neither the key
    nor the signed poll URL is ever returned in the response.
    """
    raw_body = await request.body()
    try:
        transaction = apply_paynow_status_update(raw_body)
    except PaymentError as error:
        raise _raise_payment_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error
    return {"status": "processed", "transaction": transaction}
