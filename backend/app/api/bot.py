"""Automated paper-trading endpoints (virtual funds only)."""

import sqlite3

from fastapi import APIRouter, HTTPException

from app.data import MarketDataError
from app.models.schemas import (
    BotHistoryResponse,
    BotSettingsRequest,
    BotStartRequest,
    BotStatusResponse,
)
from app.services.bot_trading import (
    BotStateError,
    BotValidationError,
    bot,
)
from app.services.paper_trading import PaperTradingError

router = APIRouter(tags=["automated-paper-trading"])


def _storage_error() -> HTTPException:
    return HTTPException(
        status_code=503, detail="Paper-trading storage is temporarily unavailable."
    )


def _request_error(error: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(error))


@router.get("/api/bot/status", response_model=BotStatusResponse)
def get_status() -> BotStatusResponse:
    """Return bot state, marked session P/L, activity, and the virtual account."""
    try:
        return bot.status()
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/bot/start", response_model=BotStatusResponse)
def start_bot(request: BotStartRequest) -> BotStatusResponse:
    """Start the single deterministic paper-trading session."""
    try:
        return bot.start(
            symbol=request.symbol,
            interval=request.interval,
            range_=request.range,
            max_session_loss=request.max_session_loss,
            stop_policy=request.stop_policy,
        )
    except BotStateError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (BotValidationError, MarketDataError, PaperTradingError, ValueError) as error:
        raise _request_error(error) from error
    except (sqlite3.Error, OSError) as error:
        raise _storage_error() from error


@router.post("/api/bot/stop", response_model=BotStatusResponse)
def stop_bot() -> BotStatusResponse:
    """Stop the bot; idempotent and always safe to call."""
    try:
        return bot.stop()
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.get("/api/bot/session", response_model=BotStatusResponse)
def get_session() -> BotStatusResponse:
    """Return the current or most recent session summary."""
    try:
        return bot.session()
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.get("/api/bot/history", response_model=BotHistoryResponse)
def get_history() -> BotHistoryResponse:
    """Return completed bot sessions and recent activity for this process."""
    try:
        return bot.history()
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/bot/settings", response_model=BotStatusResponse)
def update_settings(request: BotSettingsRequest) -> BotStatusResponse:
    """Change risk settings while the bot is stopped."""
    try:
        return bot.update_settings(
            max_session_loss=request.max_session_loss,
            stop_policy=request.stop_policy,
        )
    except BotStateError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (BotValidationError, ValueError) as error:
        raise _request_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error
