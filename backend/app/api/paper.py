"""Paper-trading endpoints (virtual funds only)."""

import sqlite3

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response

from app.auth import AuthUser, get_current_user
from app.data import MarketDataError
from app.models.schemas import PaperAccountResponse, PaperTradeRequest
from app.services.paper_trading import (
    IdempotencyConflictError,
    PaperTradingError,
    paper_account,
)
from app.services.user_services import get_user_services

router = APIRouter(tags=["paper-trading"])


def _account_for(user: AuthUser):
    """Return the legacy singleton for tests, or the signed-in user's account."""
    if user.id <= 0:
        return paper_account
    return get_user_services(user.id).paper_account


def handle_error(error: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(error))


def handle_storage_error() -> HTTPException:
    # Never expose paths, SQL, or other storage internals to the browser.
    return HTTPException(
        status_code=503, detail="Paper-trading storage is temporarily unavailable."
    )


def handle_idempotency_conflict(error: IdempotencyConflictError) -> HTTPException:
    return HTTPException(status_code=409, detail=str(error))


@router.get("/api/paper/account", response_model=PaperAccountResponse)
def get_account(
    mark_prices: bool = Query(
        default=False,
        description="Overlay current market prices for valuation only; never persisted.",
    ),
    user: AuthUser = Depends(get_current_user),
) -> PaperAccountResponse:
    """Return the current virtual account snapshot from persistent storage."""
    account = _account_for(user)
    try:
        # Keep the default call signature unchanged for existing integrations and
        # error-path tests; only pass the new option when it is actually requested.
        snapshot = (
            account.snapshot(mark_prices=True)
            if mark_prices
            else account.snapshot()
        )
        return PaperAccountResponse(**snapshot)
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise handle_storage_error() from error


@router.post("/api/paper/trade", response_model=PaperAccountResponse)
def place_trade(
    request: PaperTradeRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthUser = Depends(get_current_user),
) -> PaperAccountResponse:
    """Simulate a buy or sell; never forwards anything to a broker."""
    account = _account_for(user)
    body_key = (request.idempotency_key or "").strip() or None
    header_key = (idempotency_key or "").strip() or None
    if body_key and header_key and body_key != header_key:
        raise HTTPException(
            status_code=400,
            detail="Idempotency key in the request body and header must match.",
        )
    key = body_key or header_key
    if key:
        response.headers["Idempotency-Key"] = key

    try:
        snapshot = account.execute_trade(
            request.side,
            request.symbol,
            request.quantity,
            request.price,
            key,
        )
        return PaperAccountResponse(**snapshot)
    except IdempotencyConflictError as error:
        raise handle_idempotency_conflict(error) from error
    except (PaperTradingError, MarketDataError) as error:
        raise handle_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise handle_storage_error() from error


@router.post("/api/paper/reset", response_model=PaperAccountResponse)
def reset_account(
    user: AuthUser = Depends(get_current_user),
) -> PaperAccountResponse:
    """Reset virtual cash, positions, and trade history atomically."""
    account = _account_for(user)
    try:
        account.reset()
        return PaperAccountResponse(**account.snapshot())
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise handle_storage_error() from error
