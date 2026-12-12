"""Regression tests for the stale-backend incident seen in local QA.

A server left running from older source served /api/providers without the
implemented-provider fields and returned 404 for the market-intelligence
routes. The frontend correctly refused to guess, but the failure was easy to
misread as a product regression. These tests lock down the startup contract.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.data import DERIV_PROVIDER, KRAKEN_PROVIDER, deriv_client, kraken_client
from app.integrations import provider_registry
from app.main import app, configured_cors_origins

client = TestClient(app)

REQUIRED_API_ROUTES = {
    "/api/health",
    "/api/providers",
    "/api/market/catalog",
    "/api/market/explorer",
    "/api/market/compare",
    "/api/chat",
    "/api/bot/start",
    "/api/bot/pause",
    "/api/bot/resume",
    "/api/bot/stop",
    "/api/bot/history",
    "/api/paper/account",
}


def test_application_exposes_current_api_route_surface() -> None:
    paths = set(app.openapi()["paths"])
    missing = REQUIRED_API_ROUTES - paths
    assert not missing, f"current backend is missing routes: {sorted(missing)}"


def test_cors_origins_add_deployment_origin_without_wildcard(monkeypatch) -> None:
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    defaults = configured_cors_origins()
    assert defaults == ["http://127.0.0.1:5173", "http://localhost:5173"]

    monkeypatch.setenv(
        "CORS_ORIGINS",
        "https://app.example.com, https://preview.example.com",
    )
    origins = configured_cors_origins()
    assert "https://app.example.com" in origins
    assert "https://preview.example.com" in origins
    assert "*" not in origins


def test_provider_directory_schema_matches_frontend_expectations(monkeypatch) -> None:
    # Avoid any live network state probe; this test is about the schema only.
    monkeypatch.setattr(
        deriv_client,
        "status_snapshot",
        lambda: {
            "provider": DERIV_PROVIDER,
            "status": "not_tested",
            "detail": "Controlled test state.",
            "last_success_at": None,
            "last_error": None,
            "last_symbol": None,
            "last_candle_count": 0,
            "success_count": 0,
            "authentication_required": False,
            "markets": list(deriv_client.SUPPORTED_MARKETS),
            "timeframes": list(deriv_client.SUPPORTED_TIMEFRAMES),
            "max_candles": deriv_client.MAX_CANDLES,
            "rate_limit_note": "220 requests per minute.",
            "documentation": "https://developers.deriv.com/docs/intro/api-overview/",
        },
    )
    monkeypatch.setattr(
        kraken_client,
        "status_snapshot",
        lambda: {
            "provider": KRAKEN_PROVIDER,
            "status": "not_tested",
            "detail": "Controlled test state.",
            "last_success_at": None,
            "last_error": None,
            "last_symbol": None,
            "last_candle_count": 0,
            "success_count": 0,
            "authentication_required": False,
            "markets": list(kraken_client.SUPPORTED_MARKETS),
            "timeframes": list(kraken_client.SUPPORTED_TIMEFRAMES),
            "max_candles": kraken_client.MAX_CANDLES,
            "rate_limit_note": "Public OHLC caching and timeouts.",
            "documentation": "https://docs.kraken.com/api/docs/rest-api/get-ohlc-data",
        },
    )

    response = client.get("/api/providers")
    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload.get("providers"), list)
    assert isinstance(payload.get("statuses"), list)

    by_id = {item["id"]: item for item in payload["providers"]}
    implemented = [item for item in payload["providers"] if item.get("implemented")]
    assert {"deriv", "kraken", "yahoo-finance"} <= {item["id"] for item in implemented}

    for item in payload["providers"]:
        for field in (
            "id",
            "name",
            "implemented",
            "readiness",
            "capabilities",
            "default_symbol",
            "default_interval",
            "supported_symbols",
            "live_intervals",
        ):
            assert field in item, f"{item.get('id')} lacks {field}"

    assert by_id["deriv"]["default_symbol"] == "R50"
    assert by_id["deriv"]["default_interval"] == "1m"
    assert by_id["deriv"]["supported_symbols"]["R50"] == "R_50"
    assert by_id["kraken"]["default_symbol"] == "BTCUSD"
    assert by_id["kraken"]["supported_symbols"]["BTCUSD"] == "BTC/USD"
    assert by_id["yahoo-finance"]["capabilities"]["live_ticks"] is False

    for item in payload["statuses"]:
        assert "implemented" in item
        assert "supported_symbols" in item
        assert item["capabilities"]["order_placement"] is False


def test_market_catalog_is_registry_owned_and_not_empty() -> None:
    response = client.get("/api/market/catalog")
    assert response.status_code == 200
    payload = response.json()
    assert payload["provider_count"] >= 3
    assert len(payload["markets"]) >= 30
    assert payload["asset_classes"]
    assert {"deriv", "kraken", "yahoo-finance"} <= {
        item["provider_id"] for item in payload["markets"]
    }
