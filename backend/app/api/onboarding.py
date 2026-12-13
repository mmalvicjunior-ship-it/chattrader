"""Connect Your Market Platform onboarding endpoints.

Authenticated and per-user. The flow never collects a broker password or any
other credential:

* ``GET /api/onboarding`` returns the caller's saved choice plus an honest
  state per supported platform (connected / not connected / requires
  configuration / not supported yet, and whether market data is available).
  A GET makes no provider request; it reports the provider registry's
  in-memory snapshots, which only turn ``connected`` after a real request.
* ``POST /api/onboarding/select`` persists the chosen platform.
* ``POST /api/onboarding/connect`` runs that platform's real read-only
  ``test_connection()`` probe. Onboarding is marked completed only when the
  probe snapshot actually reports ``connected`` — a failed or unavailable
  check keeps the selection but never claims a connection. MetaTrader 4/5
  therefore stay unconnected until a genuine local terminal/bridge answers,
  and Yahoo Finance is verified as a historical-data source only.
* ``POST /api/onboarding/skip`` records "skip for now" (a completed setup is
  never downgraded).
* ``POST /api/onboarding/disconnect`` clears the verified connection back
  to ``pending`` while preserving the platform selection, so the user can
  reconnect the same platform or choose another.

Choices persist in the additive ``user_onboarding`` table, so they survive
normal sign-outs and sign-ins. Trading stays paper/simulated regardless of
which platform is verified here; optional read-only account recognition
(MT5 local terminal, Deriv token, Kraken key) remains on the Connections
page and is never part of onboarding credentials.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from app.auth import AuthUser, get_current_user
from app.integrations.account_connections import list_account_capabilities
from app.integrations.provider_registry import get_provider
from app.models.schemas import (
    OnboardingConnectResponse,
    OnboardingPlatformStatus,
    OnboardingProviderRequest,
    OnboardingStatusResponse,
    ProviderCapabilities,
)
from app.services.user_onboarding import get_user_onboarding_store

router = APIRouter(tags=["onboarding"])

ONBOARDING_PROVIDER_IDS = (
    "deriv",
    "kraken",
    "metatrader-4",
    "metatrader-5",
    "yahoo-finance",
)

_LOCAL_TERMINAL_IDS = frozenset({"metatrader-4", "metatrader-5"})

_PROVIDER_NOTES = {
    "deriv": "Public market data needs no Deriv login, token or password.",
    "kraken": "Public market data needs no Kraken login, API key or password.",
    "metatrader-4": (
        "Market-data verification only: the read-only MT4 bridge EA publishes "
        "no account identity, so no MT4 account is recognized or claimed here."
    ),
    "metatrader-5": (
        "Market-data verification uses your local terminal. Optional masked "
        "account recognition stays in Connections, and no MT5 password is "
        "ever requested."
    ),
    "yahoo-finance": (
        "Historical market data only — delayed snapshots, never live prices. "
        "No Yahoo account exists or is connected."
    ),
}


def _account_supported_by_provider() -> dict[str, bool]:
    return {
        str(item["provider_id"]): bool(item.get("account_connection_supported"))
        for item in list_account_capabilities()
    }


def _capabilities(snapshot: dict[str, Any]) -> ProviderCapabilities:
    raw = dict(snapshot.get("capabilities") or {})
    return ProviderCapabilities(
        **{
            field: bool(raw.get(field, False))
            for field in ProviderCapabilities.model_fields
        }
    )


def _validate_onboarding_provider(provider_id: str) -> Any:
    """Return the registered provider, or a safe onboarding-specific error."""
    try:
        provider = get_provider(provider_id)
    except KeyError as error:
        raise HTTPException(
            status_code=404,
            detail={
                "message": f"Unknown provider: {provider_id}",
                "state": "unknown_provider",
            },
        ) from error
    if provider_id not in ONBOARDING_PROVIDER_IDS or not provider.descriptor.implemented:
        raise HTTPException(
            status_code=400,
            detail={
                "message": (
                    f"{provider.descriptor.name} cannot be connected in "
                    "onboarding yet. Chattrader will not pretend to connect a "
                    "platform it cannot genuinely verify."
                ),
                "state": "not_supported_yet",
            },
        )
    return provider


def _platform_status(
    provider_id: str,
    row: dict[str, Any] | None,
    snapshot: dict[str, Any] | None = None,
    account_supported: dict[str, bool] | None = None,
) -> OnboardingPlatformStatus:
    provider = get_provider(provider_id)
    descriptor = provider.descriptor
    current = snapshot if snapshot is not None else provider.status_snapshot()
    provider_status = str(current.get("status") or "not_tested")

    completed = bool(row) and str(row.get("status")) == "completed"
    connected_provider = str(row.get("connected_provider_id") or "") if row else ""
    verified_for_provider = completed and connected_provider == provider_id

    # A provider verified earlier for this account stays verified after a
    # backend restart even when this process has not re-checked it yet
    # (``not_tested`` snapshot). For hosted/public providers there is no
    # per-user connection to lose, so market data stays "available" unless
    # this process has actually seen a fresh failure (``unavailable``).
    # Local MetaTrader terminals are stricter: they must genuinely answer in
    # this process before their data can be called available again.
    market_data_state = (
        "available"
        if provider_status in {"connected", "stale"}
        or (
            verified_for_provider
            and provider_id not in _LOCAL_TERMINAL_IDS
            and provider_status != "unavailable"
        )
        else "unavailable"
    )

    if not descriptor.implemented or provider_status == "planned":
        state = "not_supported_yet"
    elif verified_for_provider:
        state = "connected"
    elif provider_id in _LOCAL_TERMINAL_IDS and provider_status not in {
        "connected",
        "stale",
    }:
        # A local terminal/bridge must genuinely answer before MetaTrader
        # can be anything more than "requires configuration".
        state = "requires_configuration"
    else:
        state = "not_connected"

    detail = str(current.get("detail") or "")
    if verified_for_provider and provider_status == "not_tested":
        # Cold snapshot after a restart: the saved verification is real, but
        # this process has not re-checked freshness yet. Say both plainly so
        # "Connected" is never read as a fresh check that did not happen.
        connected_at = str(row.get("connected_at") or "") if row else ""
        when = f" (verified {connected_at})" if connected_at else ""
        detail = (
            f"Your saved verified connection remains active{when}. This server "
            "process has not re-checked it yet; opening Trading Workspace makes "
            f"a fresh read-only request and reports data freshness there. {detail}"
        ).strip()
    elif verified_for_provider and provider_status == "unavailable":
        detail = (
            f"{detail} Your earlier verified selection remains saved, but "
            "market data is currently unavailable until a fresh successful "
            "request succeeds."
        ).strip()
    note = _PROVIDER_NOTES.get(provider_id, "")
    if note and note not in detail:
        detail = f"{detail} {note}".strip()

    supported = account_supported if account_supported is not None else {}
    return OnboardingPlatformStatus(
        provider_id=provider_id,
        name=descriptor.name,
        connection_type=descriptor.connection_type,
        onboarding_state=state,
        market_data_state=market_data_state,
        provider_status=provider_status,
        detail=detail,
        capabilities=_capabilities(current),
        historical_only=provider_id == "yahoo-finance",
        account_connection_supported=bool(supported.get(provider_id, False)),
        last_success_at=current.get("last_success_at"),
        last_error=current.get("last_error"),
    )


def _status_response(
    user_id: int,
    row: dict[str, Any] | None = None,
) -> OnboardingStatusResponse:
    store = get_user_onboarding_store()
    current = row if row is not None else store.get_for_user(user_id)
    supported = _account_supported_by_provider()
    return OnboardingStatusResponse(
        status=str(current.get("status") or "pending") if current else "pending",
        selected_provider_id=current.get("selected_provider_id") if current else None,
        connected_provider_id=current.get("connected_provider_id") if current else None,
        connected_at=current.get("connected_at") if current else None,
        skipped_at=current.get("skipped_at") if current else None,
        created_at=current.get("created_at") if current else None,
        updated_at=current.get("updated_at") if current else None,
        platforms=[
            _platform_status(provider_id, current, account_supported=supported)
            for provider_id in ONBOARDING_PROVIDER_IDS
        ],
    )


@router.get("/api/onboarding", response_model=OnboardingStatusResponse)
def get_onboarding(
    user: AuthUser = Depends(get_current_user),
) -> OnboardingStatusResponse:
    """Return the caller's onboarding choice and honest platform states."""
    return _status_response(user.id)


@router.post("/api/onboarding/select", response_model=OnboardingStatusResponse)
def select_onboarding_platform(
    payload: OnboardingProviderRequest,
    user: AuthUser = Depends(get_current_user),
) -> OnboardingStatusResponse:
    """Persist the chosen platform (does not claim any connection)."""
    _validate_onboarding_provider(payload.provider_id)
    store = get_user_onboarding_store()
    row = store.record_selection(user.id, payload.provider_id)
    return _status_response(user.id, row=row)


@router.post("/api/onboarding/skip", response_model=OnboardingStatusResponse)
def skip_onboarding(
    user: AuthUser = Depends(get_current_user),
) -> OnboardingStatusResponse:
    """Record "skip for now"; the user can connect later from Connections."""
    store = get_user_onboarding_store()
    row = store.record_skip(user.id)
    return _status_response(user.id, row=row)


@router.post("/api/onboarding/disconnect", response_model=OnboardingStatusResponse)
def disconnect_onboarding_platform(
    user: AuthUser = Depends(get_current_user),
) -> OnboardingStatusResponse:
    """Disconnect the verified platform; selection stays saved as ``pending``."""
    store = get_user_onboarding_store()
    row = store.record_disconnect(user.id)
    return _status_response(user.id, row=row)


@router.post("/api/onboarding/connect", response_model=OnboardingConnectResponse)
def connect_onboarding_platform(
    payload: OnboardingProviderRequest,
    user: AuthUser = Depends(get_current_user),
) -> OnboardingConnectResponse:
    """Verify one platform with its real read-only probe.

    Selection is persisted first. Completion is recorded only when the
    probe snapshot reports ``connected``; every other outcome (unavailable,
    not tested, stale, or an unexpected probe error) is returned honestly
    with ``connected: false`` and leaves the choice reconnectable.
    """
    provider_id = payload.provider_id
    provider = _validate_onboarding_provider(provider_id)
    store = get_user_onboarding_store()
    store.record_selection(user.id, provider_id)

    probe_error: str | None = None
    try:
        snapshot = provider.test_connection()
    except Exception as error:  # noqa: BLE001 - providers normally self-report
        probe_error = str(error)
        snapshot = provider.status_snapshot()

    connected = str(snapshot.get("status") or "") == "connected"
    row = store.get_for_user(user.id)
    if connected:
        row = store.record_connected(user.id, provider_id)
        detail = (
            f"{provider.descriptor.name} verified with a real read-only "
            "request. Trading stays simulated (paper) — no real-money order "
            "is possible."
        )
        if provider_id == "yahoo-finance":
            detail += " Yahoo Finance supplies delayed historical data only."
        if provider_id == "metatrader-4":
            detail += " This verifies local bridge market data only, not an MT4 account."
    else:
        failure = (
            str(snapshot.get("last_error") or "")
            or str(snapshot.get("detail") or "")
            or probe_error
            or "The provider did not verify a connection."
        )
        detail = (
            f"{provider.descriptor.name} is not connected yet: {failure} "
            "Your selection is saved; connect again when it is ready, or "
            "skip for now and connect later."
        )
        # A failed re-verification of a different platform must not read as
        # if setup was lost: an earlier genuinely verified connection (if
        # any) is untouched by this attempt and setup stays complete.
        prior_connected = str(row.get("connected_provider_id") or "") if row else ""
        if (
            row
            and str(row.get("status")) == "completed"
            and prior_connected
            and prior_connected != provider_id
        ):
            try:
                prior_name = get_provider(prior_connected).descriptor.name
            except KeyError:
                prior_name = prior_connected
            detail += (
                f" Your {prior_name} connection is still active, so your "
                "setup remains complete — you can continue without skipping."
            )

    platform = _platform_status(provider_id, row, snapshot=snapshot)
    return OnboardingConnectResponse(
        connected=connected,
        detail=detail,
        platform=platform,
        onboarding=_status_response(user.id, row=row),
    )
