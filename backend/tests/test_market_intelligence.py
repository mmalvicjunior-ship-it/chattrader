"""Focused tests for the unified explorer, comparison, and AI market context."""

from __future__ import annotations

from datetime import datetime, timezone
import threading
import time

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.data import (
    DERIV_PROVIDER,
    KRAKEN_PROVIDER,
    YAHOO_PROVIDER,
    DEMO_PROVIDER,
    MarketData,
    MarketDataError,
)
from app.main import app
from app.models.schemas import ChatRequest
from app.services import bot_trading, market_intelligence_service as intelligence
from app.services.chat_service import handle_chat

client = TestClient(app)

PROVIDER_NAMES = {
    "deriv": DERIV_PROVIDER,
    "kraken": KRAKEN_PROVIDER,
    "yahoo-finance": YAHOO_PROVIDER,
}


def make_frame(base: float, periods: int = 40) -> pd.DataFrame:
    values = [base + index * 0.25 for index in range(periods)]
    # End two days back so the final daily candle is conservatively complete.
    index = pd.date_range(
        end=pd.Timestamp.now(tz="UTC").floor("D") - pd.Timedelta(days=2),
        periods=len(values),
        freq="D",
        name="time",
    )
    return pd.DataFrame(
        {
            "open": values,
            "high": [value + 0.5 for value in values],
            "low": [value - 0.5 for value in values],
            "close": [value + 0.1 for value in values],
            "volume": [1000 + index for index in range(len(values))],
        },
        index=index,
    )


def install_fake_market(monkeypatch, failures: set[tuple[str, str]] | None = None):
    failures = failures or set()
    calls: list[tuple[str, str, str, str]] = []

    def fake(symbol: str, interval: str, range_: str, *, allow_demo: bool, provider: str):
        calls.append((symbol, interval, range_, provider))
        if (provider, symbol) in failures:
            raise MarketDataError(f"{provider} has no usable data for {symbol}")
        if provider == "kraken" and symbol == "BTCUSD":
            close = 60_000.0
        elif provider == "deriv" and symbol == "BTCUSD":
            close = 60_100.0
        elif symbol == "AAPL":
            close = 200.0
        else:
            close = 100.0
        return MarketData(
            frame=make_frame(close),
            source="live",
            provider=PROVIDER_NAMES[provider],
            symbol=symbol,
            provider_symbol=symbol,
            provider_status="ok",
            completeness_known=True,
            note=f"Deterministic test data from {provider}.",
            fetched_at=datetime.now(timezone.utc),
            data_mode="historical_snapshot",
            connection_type="public_https",
        )

    monkeypatch.setattr(intelligence, "get_ohlcv", fake)
    return calls


def test_catalog_is_registry_owned_and_covers_all_asset_classes():
    response = client.get("/api/market/catalog")
    assert response.status_code == 200
    payload = response.json()

    assert payload["provider_count"] == 3
    assert set(payload["asset_classes"]) == {
        "Forex",
        "Synthetic indices",
        "Crypto",
        "Stocks",
        "Indices",
        "Commodities",
    }
    by_provider = {row["provider_id"] for row in payload["markets"]}
    assert by_provider == {"deriv", "kraken", "yahoo-finance"}
    assert all(row["native_symbol"] for row in payload["markets"])
    assert all(
        row["live_ticks"] is False
        for row in payload["markets"]
        if row["provider_id"] == "yahoo-finance"
    )


def test_explorer_isolates_failure_and_keeps_provider_provenance(monkeypatch):
    calls = install_fake_market(monkeypatch, failures={("yahoo-finance", "BTCUSD")})
    response = client.post(
        "/api/market/explorer",
        json={"asset_class": "Crypto", "limit": 12, "range": "1mo"},
    )
    assert response.status_code == 200
    payload = response.json()

    assert payload["returned_count"] == len(payload["items"])
    assert payload["items"]
    assert any(failure["symbol"] == "BTCUSD" for failure in payload["failures"])
    assert not any(
        item["provider_id"] == "yahoo-finance" and item["symbol"] == "BTCUSD"
        for item in payload["items"]
    )
    for item in payload["items"]:
        assert item["provider"] and item["fetched_at"]
        assert item["candle_time"]
        assert item["close"] is not None
        assert item["data_mode"] == "historical_snapshot"
    assert calls


def test_explorer_covers_all_providers_in_comparable_daily_windows_with_bounded_parallelism(
    monkeypatch,
):
    lock = threading.Lock()
    active: dict[str, int] = {}
    peaks: dict[str, int] = {}

    def fake(
        symbol: str,
        interval: str,
        range_: str,
        *,
        allow_demo: bool,
        provider: str,
    ):
        with lock:
            active[provider] = active.get(provider, 0) + 1
            peaks[provider] = max(peaks.get(provider, 0), active[provider])
        try:
            time.sleep(0.01)
            close = 200.0 if symbol == "AAPL" else 100.0
            return MarketData(
                frame=make_frame(close),
                source="live",
                provider=PROVIDER_NAMES[provider],
                symbol=symbol,
                provider_symbol=symbol,
                provider_status="ok",
                completeness_known=True,
                fetched_at=datetime.now(timezone.utc),
                data_mode="historical_snapshot",
                connection_type="public_https",
            )
        finally:
            with lock:
                active[provider] -= 1

    monkeypatch.setattr(intelligence, "get_ohlcv", fake)
    expected_count = len(client.get("/api/market/catalog").json()["markets"])
    response = client.post(
        "/api/market/explorer",
        json={"limit": 48, "interval": "1d", "range": "1mo"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["requested_count"] == expected_count
    assert payload["returned_count"] == expected_count
    assert {item["provider_id"] for item in payload["items"]} == {
        "deriv",
        "kraken",
        "yahoo-finance",
    }
    assert all(
        item["interval"] == "1d"
        and item["range"] == "1mo"
        and item["data_mode"] == "historical_snapshot"
        for item in payload["items"]
    )
    assert all(
        not item["live_ticks"]
        for item in payload["items"]
        if item["provider_id"] == "yahoo-finance"
    )
    assert max(peaks.values()) > 1
    assert max(peaks.values()) <= 2


def test_explorer_counts_stale_recently_fetched_data_as_failure(monkeypatch):
    def stale(*_args, **_kwargs):
        return MarketData(
            frame=make_frame(100.0).assign(
                **{"close": [100.0 + index for index in range(40)]}
            ).set_axis(
                pd.date_range("2020-01-01", periods=40, freq="D", tz="UTC"),
                axis="index",
            ),
            source="live",
            provider=DERIV_PROVIDER,
            symbol="R50",
            provider_status="ok",
            fetched_at=datetime.now(timezone.utc),
        )

    monkeypatch.setattr(intelligence, "get_ohlcv", stale)
    response = client.post(
        "/api/market/explorer",
        json={"search": "R50", "limit": 1, "interval": "1d", "range": "1mo"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["requested_count"] == 1
    assert payload["returned_count"] == 0
    assert len(payload["failures"]) == 1
    assert "stale historical data" in payload["failures"][0]["reason"]


def test_comparison_keeps_independent_prices_and_reports_gaps(monkeypatch):
    install_fake_market(monkeypatch)
    response = client.post(
        "/api/market/compare",
        json={
            "markets": [
                {"provider_id": "deriv", "symbol": "BTCUSD", "interval": "1d"},
                {"provider_id": "kraken", "symbol": "BTCUSD", "interval": "1d"},
                {"provider_id": "yahoo-finance", "symbol": "AAPL", "interval": "1d"},
                {"provider_id": "kraken", "symbol": "NOPE", "interval": "1d"},
            ],
            "include_evidence": True,
        },
    )
    assert response.status_code == 200
    payload = response.json()

    assert len(payload["items"]) == 3
    assert len(payload["failures"]) == 1
    assert payload["failures"][0]["symbol"] == "NOPE"
    providers = {item["provider"] for item in payload["items"]}
    assert providers == {DERIV_PROVIDER, KRAKEN_PROVIDER, YAHOO_PROVIDER}
    assert all(item["report"] is not None for item in payload["items"])
    assert all(item["evidence_summary"] for item in payload["items"])
    assert payload["differences"]
    gap = payload["differences"][0]
    assert gap["symbol"] == "BTCUSD"
    assert gap["price_a"] != gap["price_b"]
    assert "not a synchronized quote" in gap["note"]
    assert "not financial advice" in payload["methodology"].lower()


def test_same_symbol_unsupported_provider_is_failure_not_substitute(monkeypatch):
    install_fake_market(monkeypatch)
    response = client.post(
        "/api/market/compare",
        json={
            "markets": [
                {"provider_id": "deriv", "symbol": "XAUUSD", "interval": "1d"},
                {"provider_id": "kraken", "symbol": "XAUUSD", "interval": "1d"},
            ]
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert len(payload["items"]) == 1
    assert payload["items"][0]["provider_id"] == "deriv"
    assert payload["items"][0]["symbol"] == "XAUUSD"
    assert payload["failures"][0]["provider_id"] == "kraken"
    assert "does not support" in payload["failures"][0]["reason"]


def test_chat_uses_market_context_with_provider_and_timestamp(monkeypatch):
    install_fake_market(monkeypatch)
    response = client.post(
        "/api/chat",
        json={
            "message": "Compare these markets.",
            "markets": [
                {
                    "provider_id": "deriv",
                    "symbol": "BTCUSD",
                    "interval": "1d",
                    "range": "1mo",
                },
                {
                    "provider_id": "kraken",
                    "symbol": "BTCUSD",
                    "interval": "1d",
                    "range": "1mo",
                },
            ],
        },
    )
    assert response.status_code == 200
    payload = response.json()
    comparison = payload["market_comparison"]
    assert comparison and len(comparison["items"]) == 2
    assert payload["intent"] == "market_comparison"
    assert DERIV_PROVIDER in payload["answer"]
    assert KRAKEN_PROVIDER in payload["answer"]
    candle_date = payload["market_comparison"]["items"][0]["candle_time"][:10]
    assert candle_date in payload["answer"]
    assert "no substitute was used" in payload["answer"]


def test_chat_marks_missing_markets_as_missing_not_neutral(monkeypatch):
    install_fake_market(monkeypatch, failures={("kraken", "BTCUSD")})
    response = handle_chat(
        ChatRequest(
            message="Compare these markets.",
            markets=[
                {"provider_id": "deriv", "symbol": "BTCUSD", "interval": "1d"},
                {"provider_id": "kraken", "symbol": "BTCUSD", "interval": "1d"},
            ],
        )
    )
    assert response.market_comparison is not None
    assert len(response.market_comparison.failures) == 1
    assert "missing data, not neutral signals" in response.answer


def test_bot_error_state_is_visible_and_preserves_details(tmp_path):
    account = bot_trading.PaperTradingAccount(db_path=tmp_path / "bot-error.sqlite3")
    service = bot_trading.AutomatedPaperTradingService(
        account, poll_seconds=0.01, stop_join_seconds=0.05
    )
    worker = bot_trading._Worker(event=threading.Event(), session=None)
    session = bot_trading._Session(
        id="error-test",
        symbol="AAPL",
        interval="1d",
        range="6mo",
        started_at="2026-01-01T00:00:00Z",
        starting_equity=1000.0,
        starting_cash=1000.0,
        starting_realized=0.0,
        max_session_loss=1.5,
        stop_policy="close_positions",
        status="Running",
    )
    service._session = session
    service._worker = worker
    worker.session = session
    service._status = "Running"

    service._error_locked("Deterministic engine failure.")

    status = service.status()
    assert status.status == "Error"
    assert status.error == "Deterministic engine failure."
    assert status.session is not None
    assert status.session.error == "Deterministic engine failure."
    assert any(item.type == "error" for item in status.activity)
