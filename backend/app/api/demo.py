"""Isolated Demo Simulation Mode endpoints.

These routes control a deterministic, offline synthetic-price simulation. They
never read or write the live paper-trading account and never contact a market
data provider. Every response carries an explicit simulated-data label.
"""

import sqlite3

from fastapi import APIRouter, Depends, HTTPException

from app.auth import AuthUser, get_current_user
from app.models.schemas import DemoSimulationStatusResponse
from app.services.demo_simulation import DemoSimulationError, demo_simulation
from app.services.user_services import get_user_services

router = APIRouter(tags=["demo-simulation"])


def _demo_for(user: AuthUser):
    """Return the legacy singleton for tests, or the signed-in user's demo."""
    if user.id <= 0:
        return demo_simulation
    return get_user_services(user.id).demo_simulation


def _storage_error() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="Demo Simulation storage is temporarily unavailable.",
    )


def _state_error(error: Exception) -> HTTPException:
    return HTTPException(status_code=409, detail=str(error))


@router.get("/api/demo/status", response_model=DemoSimulationStatusResponse)
def get_demo_status(
    user: AuthUser = Depends(get_current_user),
) -> DemoSimulationStatusResponse:
    """Return the isolated demo state and its simulated account snapshot."""
    service = _demo_for(user)
    try:
        return service.status()
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/demo/start", response_model=DemoSimulationStatusResponse)
def start_demo(
    user: AuthUser = Depends(get_current_user),
) -> DemoSimulationStatusResponse:
    """Start the deterministic offline demo simulation."""
    service = _demo_for(user)
    try:
        return service.start()
    except DemoSimulationError as error:
        raise _state_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/demo/pause", response_model=DemoSimulationStatusResponse)
def pause_demo(
    user: AuthUser = Depends(get_current_user),
) -> DemoSimulationStatusResponse:
    """Pause the demo simulation without changing its isolated account."""
    service = _demo_for(user)
    try:
        return service.pause()
    except DemoSimulationError as error:
        raise _state_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/demo/resume", response_model=DemoSimulationStatusResponse)
def resume_demo(
    user: AuthUser = Depends(get_current_user),
) -> DemoSimulationStatusResponse:
    """Resume a paused demo simulation."""
    service = _demo_for(user)
    try:
        return service.resume()
    except DemoSimulationError as error:
        raise _state_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error


@router.post("/api/demo/reset", response_model=DemoSimulationStatusResponse)
def reset_demo(
    user: AuthUser = Depends(get_current_user),
) -> DemoSimulationStatusResponse:
    """Reset only the isolated demo account and stop its worker."""
    service = _demo_for(user)
    try:
        return service.reset()
    except DemoSimulationError as error:
        raise _state_error(error) from error
    except (sqlite3.Error, OSError, RuntimeError) as error:
        raise _storage_error() from error
