"""Unified market explorer and independent multi-market comparison endpoints."""

from fastapi import APIRouter

from app.integrations import provider_registry
from app.models.schemas import (
    MarketCatalogResponse,
    MarketComparisonRequest,
    MarketComparisonResponse,
    MarketExplorerRequest,
    MarketExplorerResponse,
)
from app.services.market_intelligence_service import (
    build_market_comparison,
    build_market_explorer,
)

router = APIRouter(tags=["market-intelligence"])


@router.get("/api/market/catalog", response_model=MarketCatalogResponse)
def market_catalog() -> MarketCatalogResponse:
    """Return the registry-owned market universe grouped by asset class."""
    markets = provider_registry.list_market_catalog()
    return MarketCatalogResponse(
        markets=markets,
        asset_classes=list(provider_registry.ASSET_CLASS_ORDER),
        provider_count=len({item["provider_id"] for item in markets}),
        note=(
            "Derived from registered provider capabilities. Live ticks are shown "
            "separately from delayed historical snapshots."
        ),
    )


@router.post("/api/market/explorer", response_model=MarketExplorerResponse)
def market_explorer(request: MarketExplorerRequest) -> MarketExplorerResponse:
    """Return bounded historical snapshots from independently selected markets."""
    return build_market_explorer(request)


@router.post("/api/market/compare", response_model=MarketComparisonResponse)
def market_compare(request: MarketComparisonRequest) -> MarketComparisonResponse:
    """Compare explicit markets without substituting or blending provider data."""
    return build_market_comparison(request)
