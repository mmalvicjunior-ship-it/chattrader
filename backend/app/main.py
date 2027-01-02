"""FastAPI application entry point.

Run from the backend directory:
    python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.services.auth_storage import (
    configured_cors_origins,
    get_auth_store,
    validate_auth_configuration,
)

# Validate production storage and network policy before API imports construct
# their process-wide SQLite-backed compatibility services.
validate_auth_configuration()

from app.auth import clear_session_cookies, session_cookie_name
from app.api import account_connections as account_connections_api
from app.api import analysis as analysis_api
from app.api import auth as auth_api
from app.api import bot as bot_api
from app.api import chat as chat_api
from app.api import comparison as comparison_api
from app.api import demo as demo_api
from app.api import deriv_trading as deriv_trading_api
from app.api import health as health_api
from app.api import integrations as integrations_api
from app.api import live as live_api
from app.api import market as market_api
from app.api import mt5_agent as mt5_agent_api
from app.api import mt5_trading as mt5_trading_api
from app.api import onboarding as onboarding_api
from app.api import paper as paper_api
from app.api import payment_profiles as payment_profiles_api
from app.api import payments as payments_api
from app.api import withdrawals as withdrawals_api
from app.services.bot_trading import bot as legacy_bot
from app.services.deriv_trading import shutdown_deriv_demo_services
from app.services.database import using_postgres
from app.services.demo_simulation import demo_simulation as legacy_demo_simulation
from app.services.paper_storage import ensure_schema_initialized
from app.services.payment_profiles import get_owner_payment_profile_store
from app.services.provider_connections import get_provider_connection_store
from app.services.user_onboarding import get_user_onboarding_store
from app.services.user_services import (
    initialize_user_data_root,
    shutdown_user_services,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Validate storage, then stop local workers cleanly when the app exits."""
    validate_auth_configuration()
    initialize_user_data_root()
    # Paper/bot tables (including bot_state and its lease columns) must be
    # ready before any per-user bot service is created or started.
    ensure_schema_initialized()
    get_auth_store().initialize()
    # Additive masked-connection registry; existing auth data is preserved.
    get_provider_connection_store().initialize()
    # Additive onboarding choices; existing auth data is preserved.
    get_user_onboarding_store().initialize()
    # Additive owner-only merchant profile; customers and trading data stay separate.
    get_owner_payment_profile_store().initialize()
    try:
        yield
    finally:
        failures: list[tuple[str, Exception]] = []
        shutdown_steps: list[tuple[str, object]] = [
            ("per-user workers", shutdown_user_services),
            ("deriv demo workers", shutdown_deriv_demo_services),
        ]
        # The legacy singletons are SQLite-backed compatibility objects. When
        # PostgreSQL is active they were never used to serve requests, so shut
        # them down only in the SQLite default to avoid touching unrelated DBs.
        if not using_postgres():
            shutdown_steps.extend(
                [
                    (
                        "legacy paper bot",
                        lambda: legacy_bot.shutdown()
                        if legacy_bot.status().status not in {"Stopped", "Idle"}
                        else None,
                    ),
                    ("legacy demo simulation", legacy_demo_simulation.shutdown),
                ]
            )
        for name, shutdown in shutdown_steps:
            try:
                shutdown()
            except Exception as error:
                failures.append((name, error))
        if failures:
            details = "; ".join(f"{name}: {error}" for name, error in failures)
            raise RuntimeError(f"Application shutdown was incomplete: {details}") from failures[0][1]


app = FastAPI(
    title="Python Chart Analysis Bot API",
    version=__version__,
    description=(
        "Educational technical analysis, a local rule-based chart chatbot, and virtual "
        "paper trading with a deterministic automated simulation. Indicators describe "
        "historical data and never guarantee future results."
    ),
    lifespan=lifespan,
)

# Local development origins remain the default. A deployment may add explicit
# frontend origins through CORS_ORIGINS instead of broad wildcard access.
app.add_middleware(
    CORSMiddleware,
    allow_origins=configured_cors_origins(),
    # Cookies are required for browser sessions. Origins stay explicit, so this
    # never becomes a wildcard-with-credentials configuration.
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["Retry-After", "Idempotency-Key"],
)


@app.middleware("http")
async def _auth_response_no_store(request: Request, call_next):
    """Keep authenticated responses out of shared caches.

    Auth and onboarding payloads are per-user; a cacheable ``401`` from
    ``/api/auth/me`` (or a cached success for another user) must never be
    replayed to a different request. The no-store header plus ``Vary:
    Cookie`` prevents that. A genuine ``401`` on an auth endpoint also
    clears the dead session cookies here, because cookie mutations made on
    the dependency-injected response are discarded when the auth
    dependency raises ``HTTPException`` — without this the browser would
    keep resending an already-expired cookie forever.
    """
    response = await call_next(request)
    path = request.url.path
    if (
        path.startswith("/api/auth/")
        or path.startswith("/api/onboarding")
        or path.startswith("/api/payment-profiles")
        or path.startswith("/api/mt5-trading")
        or path.startswith("/api/deriv-trading")
        or path.startswith("/api/mt5-agent")
        or path.startswith("/api/withdrawals")
    ):
        response.headers["Cache-Control"] = "private, no-store"
        vary_parts = [
            part.strip()
            for part in response.headers.get("vary", "").split(",")
            if part.strip()
        ]
        known = {part.lower() for part in vary_parts}
        for needed in ("Origin", "Cookie"):
            if needed.lower() not in known:
                vary_parts.append(needed)
        response.headers["Vary"] = ", ".join(vary_parts)
        if (
            path.startswith("/api/auth/")
            and response.status_code == 401
            and request.cookies.get(session_cookie_name())
        ):
            clear_session_cookies(response)
    return response


app.include_router(health_api.router)
app.include_router(auth_api.router)
app.include_router(onboarding_api.router)
app.include_router(account_connections_api.router)
app.include_router(payments_api.router)
app.include_router(payment_profiles_api.router)
app.include_router(integrations_api.router)
app.include_router(live_api.router)
app.include_router(market_api.router)
app.include_router(comparison_api.router)
app.include_router(analysis_api.router)
app.include_router(chat_api.router)
app.include_router(paper_api.router)
app.include_router(bot_api.router)
app.include_router(demo_api.router)
app.include_router(mt5_trading_api.router)
app.include_router(deriv_trading_api.router)
app.include_router(mt5_agent_api.router)
app.include_router(withdrawals_api.router)


@app.get("/", tags=["meta"])
def index() -> dict[str, str]:
    """Small informational response for browsers that open the API root."""
    return {
        "message": "Python Chart Analysis Bot API",
        "docs": "/docs",
        "health": "/api/health",
        "disclaimer": "Educational analysis only; no guaranteed predictions or real trades.",
    }
