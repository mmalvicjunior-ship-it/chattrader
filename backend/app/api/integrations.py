"""Read-only integration status endpoints.

The original Deriv endpoints remain unchanged for backwards compatibility. The
generic provider endpoints expose the same honest state model for every adapter
in the provider registry; a test endpoint only reports connected after a real
provider request succeeds.
"""

from fastapi import APIRouter, HTTPException

from app.data.deriv_client import probe_connection, status_snapshot
from app.integrations import provider_registry
from app.models.schemas import (
    DerivIntegrationStatus,
    ProviderDirectoryResponse,
    ProviderStatusResponse,
)

router = APIRouter(tags=["integrations"])


@router.get("/api/integrations/deriv", response_model=DerivIntegrationStatus)
def deriv_integration_status() -> DerivIntegrationStatus:
    """Report the last verified Deriv public-data state without making a request."""
    return DerivIntegrationStatus(**status_snapshot())


@router.post("/api/integrations/deriv/test", response_model=DerivIntegrationStatus)
def deriv_integration_test() -> DerivIntegrationStatus:
    """Make one genuine read-only Deriv market-data request and report the result."""
    return DerivIntegrationStatus(**probe_connection())


@router.get("/api/providers", response_model=ProviderDirectoryResponse)
def provider_directory() -> ProviderDirectoryResponse:
    """List documented providers and their current, honest connection state."""
    return ProviderDirectoryResponse(**provider_registry.get_directory())


@router.get("/api/providers/{provider_id}", response_model=ProviderStatusResponse)
def provider_status(provider_id: str) -> ProviderStatusResponse:
    """Return one provider's capabilities and state without making a request."""
    try:
        return ProviderStatusResponse(**provider_registry.get_status(provider_id))
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/api/providers/{provider_id}/test", response_model=ProviderStatusResponse)
def provider_test(provider_id: str) -> ProviderStatusResponse:
    """Run the provider's allowed read-only check and report the real result."""
    try:
        return ProviderStatusResponse(**provider_registry.test_provider(provider_id))
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
