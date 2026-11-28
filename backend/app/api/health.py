"""Liveness endpoint used by the frontend and local checks."""

from fastapi import APIRouter

from app import __version__

router = APIRouter(tags=["health"])


@router.get("/api/health")
def health() -> dict[str, str]:
    """Return a simple health payload; no external services are contacted."""
    return {
        "status": "ok",
        "service": "python-chart-analysis-bot",
        "version": __version__,
    }
