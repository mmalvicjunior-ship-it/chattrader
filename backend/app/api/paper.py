"""Paper-trading endpoints (virtual funds only)."""

import sqlite3

from fastapi import APIRouter, HTTPException

from app.data import MarketDataError
from app.models.schemas import PaperAccountResponse, PaperTradeRequest
from app.services.paper_trading import PaperTradingError, paper_account

router = APIRouter(tags=["paper-trading"])


def handle_error(error: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(error))


def handle_storage_error() -> HTTPException:
    # Never expose paths, SQL, or other storage internals to the browser.
    return HTTPException(
        status_code=503, detail="Paper-trading storage is temporarily unavailable."
    )


@router.get("/api/paper/account", response_model=PaperAccountResponse)
def get_account() -> PaperAccountResponse:
    """Return the current virtual account snapshot from persistent storage."""
    try:
        return PaperAccountResponse(**paper_account.snapshot())
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise handle_storage_error() from error


@router.post("/api/paper/trade", response_model=PaperAccountResponse)
def place_trade(request: PaperTradeRequest) -> PaperAccountResponse:
    """Simulate a buy or sell; never forwards anything to a broker."""
    try:
        if request.side == "buy":
            paper_account.buy(request.symbol, request.quantity, request.price)
        else:
            paper_account.sell(request.symbol, request.quantity, request.price)
    except (PaperTradingError, MarketDataError) as error:
        raise handle_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise handle_storage_error() from error

    try:
        return PaperAccountResponse(**paper_account.snapshot())
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise handle_storage_error() from error


@router.post("/api/paper/reset", response_model=PaperAccountResponse)
def reset_account() -> PaperAccountResponse:
    """Reset virtual cash, positions, and trade history atomically."""
    try:
        paper_account.reset()
        return PaperAccountResponse(**paper_account.snapshot())
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise handle_storage_error() from error
