"""FastAPI application entry point.

Run from the backend directory:
    python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
"""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api import analysis as analysis_api
from app.api import bot as bot_api
from app.api import chat as chat_api
from app.api import health as health_api
from app.api import integrations as integrations_api
from app.api import live as live_api
from app.api import market as market_api
from app.api import paper as paper_api

app = FastAPI(
    title="Python Chart Analysis Bot API",
    version=__version__,
    description=(
        "Educational technical analysis, a local rule-based chart chatbot, and virtual "
        "paper trading with a deterministic automated simulation. Indicators describe "
        "historical data and never guarantee future results."
    ),
)

# The local frontend is a separate origin during development.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:5173",
        "http://localhost:5173",
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

app.include_router(health_api.router)
app.include_router(integrations_api.router)
app.include_router(live_api.router)
app.include_router(market_api.router)
app.include_router(analysis_api.router)
app.include_router(chat_api.router)
app.include_router(paper_api.router)
app.include_router(bot_api.router)


@app.get("/", tags=["meta"])
def index() -> dict[str, str]:
    """Small informational response for browsers that open the API root."""
    return {
        "message": "Python Chart Analysis Bot API",
        "docs": "/docs",
        "health": "/api/health",
        "disclaimer": "Educational analysis only; no guaranteed predictions or real trades.",
    }
