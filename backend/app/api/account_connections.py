"""Authenticated existing-account connection endpoints.

Every connection belongs to the signed-in user and is recognized read-only:

* ``metatrader-5`` - the account already logged in inside a locally running
  terminal is recognized; no MT5 password is ever requested.
* ``deriv`` - a trade-scoped Deriv API token (plus optional ``app_id`` for
  PATs) is verified once against Deriv's REST accounts API for DEMO accounts
  only, then discarded. It is never stored, logged or returned, and no
  balance is ever exposed. Automated demo trading uses the separate encrypted
  ``/api/deriv-trading`` endpoints.
* ``kraken`` - a user-supplied read/query-only credential is verified once in
  memory and then discarded.
* ``metatrader-4`` / ``yahoo-finance`` (and planned providers) - account
  connection is genuinely unsupported, so no connect action is offered.

Trading stays paper/simulated only regardless of which account is recognized.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException

from app.auth import AuthUser, get_current_user
from app.integrations.account_connections import (
    AccountConnectionError,
    list_account_capabilities,
    verify_provider_account,
)
from app.models.schemas import (
    ProviderAccountConnection,
    ProviderAccountConnectionsResponse,
    ProviderAccountConnectResponse,
)
from app.services.provider_connections import (
    account_key_hash,
    get_provider_connection_store,
)

router = APIRouter(tags=["account-connections"])


def _public_connection(row: dict[str, Any]) -> ProviderAccountConnection:
    """Strip ownership/hash internals; only masked recognition is exposed."""
    return ProviderAccountConnection(
        id=int(row["id"]),
        provider_id=str(row["provider_id"]),
        masked_identifier=str(row["masked_identifier"]),
        display_name=str(row["display_name"]),
        account_type=str(row.get("account_type") or "unknown"),
        currency=row.get("currency"),
        is_active=bool(row.get("is_active")),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
        last_verified_at=row.get("last_verified_at"),
    )


def _list_response(user_id: int) -> ProviderAccountConnectionsResponse:
    store = get_provider_connection_store()
    return ProviderAccountConnectionsResponse(
        connections=[_public_connection(row) for row in store.list_for_user(user_id)],
        capabilities=list_account_capabilities(),
    )


def _error_response(error: AccountConnectionError) -> HTTPException:
    return HTTPException(
        status_code=error.status_code,
        detail={"message": error.message, "state": error.state},
    )


@router.get(
    "/api/account-connections", response_model=ProviderAccountConnectionsResponse
)
def list_connections(
    user: AuthUser = Depends(get_current_user),
) -> ProviderAccountConnectionsResponse:
    """List the caller's masked connections plus per-provider support."""
    return _list_response(user.id)


@router.post(
    "/api/account-connections/{provider_id}/connect",
    response_model=ProviderAccountConnectResponse,
)
def connect_provider_account(
    provider_id: str,
    payload: dict[str, Any] = Body(default_factory=dict),
    user: AuthUser = Depends(get_current_user),
) -> ProviderAccountConnectResponse:
    """Verify an existing account once and store only its masked identity.

    The request body may carry ``api_token`` and optional ``app_id`` (Deriv)
    or ``api_key`` + ``api_secret`` (Kraken); MT5 needs no secret because the
    user logs in inside the local terminal. Secrets are used in memory for
    this single verification and are discarded — never persisted or echoed
    in errors.
    """
    safe_payload: dict[str, Any] = {}
    if isinstance(payload, dict):
        for field in ("api_token", "app_id", "api_key", "api_secret"):
            value = payload.get(field)
            if isinstance(value, str):
                safe_payload[field] = value
    try:
        verified = verify_provider_account(provider_id, safe_payload)
    except AccountConnectionError as error:
        raise _error_response(error) from error

    store = get_provider_connection_store()
    row = store.upsert(
        user.id,
        provider_id=provider_id,
        key_hash=account_key_hash(provider_id, verified.raw_identifier),
        masked_identifier=verified.masked_identifier,
        display_name=verified.display_name,
        account_type=verified.account_type,
        currency=verified.currency,
    )
    return ProviderAccountConnectResponse(
        connection=_public_connection(row),
        detail=verified.detail,
        symbols=list(verified.symbols),
    )


@router.post("/api/account-connections/{connection_id}/disconnect")
def disconnect_provider_account(
    connection_id: int,
    user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Remove one of the caller's own connections (404 for anyone else's)."""
    store = get_provider_connection_store()
    if not store.disconnect(user.id, connection_id):
        raise HTTPException(
            status_code=404,
            detail={
                "message": "Account connection not found.",
                "state": "not_found",
            },
        )
    return {
        "disconnected": True,
        "connection_id": connection_id,
        "connections": [_public_connection(r).model_dump() for r in store.list_for_user(user.id)],
    }


@router.post("/api/account-connections/{connection_id}/activate")
def activate_provider_account(
    connection_id: int,
    user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Make one of the caller's own connections the active one per provider."""
    store = get_provider_connection_store()
    row = store.activate(user.id, connection_id)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={
                "message": "Account connection not found.",
                "state": "not_found",
            },
        )
    return {
        "connection": _public_connection(row).model_dump(),
        "connections": [_public_connection(r).model_dump() for r in store.list_for_user(user.id)],
    }
