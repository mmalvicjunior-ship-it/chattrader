"""Automated paper-trading endpoints (virtual funds only)."""

import sqlite3

from fastapi import APIRouter, Depends, HTTPException

from app.auth import AuthUser, get_current_user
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
from app.services.user_services import get_user_services

router = APIRouter(tags=["automated-paper-trading"])


def _bot_for(user: AuthUser):
    """Return the legacy singleton for tests, or the signed-in user's bot."""
    if user.id <= 0:
        return bot
    return get_user_services(user.id).bot


def _storage_error() -> HTTPException:
    return HTTPException(
        status_code=503, detail="Paper-trading storage is temporarily unavailable."
    )


def _request_error(error: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(error))


@router.get("/api/bot/status", response_model=BotStatusResponse)
def get_status(
    user: AuthUser = Depends(get_current_user),
) -> BotStatusResponse:
    """Return bot state, marked session P/L, activity, and the virtual account."""
    active_bot = _bot_for(user)
    try:
        return active_bot.status()
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/bot/start", response_model=BotStatusResponse)
def start_bot(
    request: BotStartRequest,
    user: AuthUser = Depends(get_current_user),
) -> BotStatusResponse:
    """Start the single deterministic paper-trading session."""
    active_bot = _bot_for(user)
    try:
        return active_bot.start(
            symbol=request.symbol,
            interval=request.interval,
            range_=request.range,
            provider=request.provider,
            max_session_loss=request.max_session_loss,
            stop_policy=request.stop_policy,
        )
    except BotStateError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (BotValidationError, MarketDataError, PaperTradingError, ValueError) as error:
        raise _request_error(error) from error
    except (sqlite3.Error, OSError) as error:
        raise _storage_error() from error


@router.post("/api/bot/pause", response_model=BotStatusResponse)
def pause_bot(
    user: AuthUser = Depends(get_current_user),
) -> BotStatusResponse:
    """Manually pause the active session; evaluation stops until resume/stop."""
    active_bot = _bot_for(user)
    try:
        return active_bot.pause()
    except BotStateError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/bot/resume", response_model=BotStatusResponse)
def resume_bot(
    user: AuthUser = Depends(get_current_user),
) -> BotStatusResponse:
    """Resume a manually paused session (same session; no duplicate trades)."""
    active_bot = _bot_for(user)
    try:
        return active_bot.resume()
    except BotStateError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/bot/stop", response_model=BotStatusResponse)
def stop_bot(
    user: AuthUser = Depends(get_current_user),
) -> BotStatusResponse:
    """Stop the bot; idempotent and always safe to call."""
    active_bot = _bot_for(user)
    try:
        return active_bot.stop()
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.get("/api/bot/session", response_model=BotStatusResponse)
def get_session(
    user: AuthUser = Depends(get_current_user),
) -> BotStatusResponse:
    """Return the current or most recent session summary."""
    active_bot = _bot_for(user)
    try:
        return active_bot.session()
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.get("/api/bot/history", response_model=BotHistoryResponse)
def get_history(
    user: AuthUser = Depends(get_current_user),
) -> BotHistoryResponse:
    """Return completed bot sessions and recent activity for this process."""
    active_bot = _bot_for(user)
    try:
        return active_bot.history()
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/bot/settings", response_model=BotStatusResponse)
def update_settings(
    request: BotSettingsRequest,
    user: AuthUser = Depends(get_current_user),
) -> BotStatusResponse:
    """Change risk settings while the bot is stopped."""
    active_bot = _bot_for(user)
    try:
        return active_bot.update_settings(
            max_session_loss=request.max_session_loss,
            stop_policy=request.stop_policy,
        )
    except BotStateError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (BotValidationError, ValueError) as error:
        raise _request_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error
