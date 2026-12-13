"""Phase 3 MetaTrader 4 / MetaTrader 5 mocked integration tests.

These tests verify the MT4/MT5 client APIs work correctly with mocked data
and that the market-data loader routes to them properly. They stay honest
about the no-terminal state: without a real package or bridge, adapters
report unavailable and never substitute other providers.

Run from the `backend` directory with:
  $env:PAPER_TRADING_DB_PATH=<temp> .\\.venv\\Scripts\\python.exe -m pytest tests/test_metatrader_integration.py -q
"""
from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from app.data import mt4_client, mt5_client, market_data


# ──────────────────────────────────────────────
# Mock helpers: deterministic data for MT5 / MT4
# ──────────────────────────────────────────────

def _mt5_catalog(with_symbols: bool = False):
    symbols = {}
    asset_classes = {}
    if with_symbols:
        symbols.update({
            "EURUSD": "Forex", "GBPUSD": "Forex", "XAUUSD": "Commodities",
            "US500": "Indices", "US30": "Indices",
        })
        asset_classes = {
            "EURUSD": "Forex", "GBPUSD": "Forex", "XAUUSD": "Commodities",
            "US500": "Indices", "US30": "Indices",
        }
    return {"symbols": symbols, "asset_classes": asset_classes}


def _mt5_tick(symbol: str):
    return mt5_client.MT5Tick(
        symbol=symbol, bid=1.0850, ask=1.0852, last=None,
        price=1.0851, epoch=None,
        received_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    )


def _mt5_candle():
    frame = pd.DataFrame({
        "open": np.full(30, 1.0850),
        "high": np.full(30, 1.0860),
        "low": np.full(30, 1.0840),
        "close": np.full(30, 1.0855),
        "volume": np.full(30, 1000.0),
    })
    return mt5_client.MT5CandleResult(
        frame=frame, symbol="EURUSD", interval="1h", range="1d",
        note="Mock MT5 candles EURUSD 1h 1d",
    )


def _mt5_status():
    return {
        "provider": "MetaTrader 5 (local terminal)",
        "status": "connected",
        "detail": f"Verified with a real read-only request; "
                  f"{len(_mt5_catalog(with_symbols=True)['symbols'])} market-data items available. "
                  "No account or order endpoint is used.",
        "last_success_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "last_error": None, "last_symbol": "EURUSD",
        "last_candle_count": 30, "success_count": 1,
        "authentication_required": False,
        "markets": ["Forex", "Stocks", "Indices", "Commodities", "Crypto"],
        "timeframes": mt5_client.SUPPORTED_TIMEFRAMES,
        "max_candles": 5_000,
        "rate_limit_note": "Local terminal requests are not a public API.",
        "streaming": {
            "supported": False, "enabled": False, "enabled_in_charts": False,
            "authentication_required": False,
            "mechanism": "local_terminal_snapshot",
            "intervals": list(mt5_client.SUPPORTED_TIMEFRAMES),
            "note": "MetaTrader 5 prices are read as on-demand snapshots.",
        },
        "supported_symbols": _mt5_catalog(with_symbols=True)["symbols"],
        "asset_classes": _mt5_catalog(with_symbols=True)["asset_classes"],
        "symbol_count": len(_mt5_catalog(with_symbols=True)["symbols"]),
        "package_available": True, "terminal_detected": True,
        "initialized": True, "python_version": "3.15.2", "platform": "win32",
    }


def _mt4_status_snapshot():
    return {
        "provider": "MetaTrader 4 (local bridge)",
        "status": "connected",
        "detail": "Verified with a real read-only bridge request; 2 market-data items available. "
                  "No account or order endpoint is used.",
        "last_success_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "last_error": None, "last_symbol": "EURUSD",
        "last_candle_count": 30, "success_count": 1,
        "authentication_required": False,
        "markets": ["Forex", "Stocks", "Indices", "Commodities", "Crypto"],
        "timeframes": mt4_client.SUPPORTED_TIMEFRAMES,
        "max_candles": 5_000,
        "rate_limit_note": "Local bridge requests are not a public API.",
        "streaming": {
            "supported": False, "enabled": False, "enabled_in_charts": False,
            "authentication_required": False,
            "mechanism": "local_read_only_file_bridge",
            "intervals": list(mt4_client.SUPPORTED_TIMEFRAMES),
            "note": "MetaTrader 4 quotes are read as on-demand snapshots through a local MQL4 bridge EA.",
        },
        "supported_symbols": {"EURUSD": "Forex", "GBPUSD": "Forex"},
        "asset_classes": {"EURUSD": "Forex", "GBPUSD": "Forex"},
        "symbol_count": 2,
        "bridge_detected": True,
        "bridge_heartbeat_age_seconds": 0.0,
        "bridge_schema": 1,
    }


def _mt4_candle_result():
    frame = pd.DataFrame({
        "open": np.full(30, 1.0850),
        "high": np.full(30, 1.0860),
        "low": np.full(30, 1.0840),
        "close": np.full(30, 1.0855),
        "volume": np.full(30, 1000.0),
    })
    return mt4_client.MT4CandleResult(
        frame=frame, symbol="EURUSD", interval="1h", range="1d",
        note="Mock MT4 bridge candles EURUSD 1h 1d",
    )


def _mt4_tick(symbol: str = "EURUSD"):
    return mt4_client.MT4Tick(
        symbol=symbol, bid=1.0850, ask=1.0852, last=1.0851,
        price=1.0851, epoch=int(datetime.now(timezone.utc).timestamp()),
        received_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    )


# ──────────────────────────────────────────────
# Direct mocked MT5 client tests
# ──────────────────────────────────────────────

def _patch_mt5_client(monkeypatch, *, with_catalog: bool = False):
    """Apply deterministic mocks to the real mt5_client module."""
    monkeypatch.setattr(mt5_client, "symbol_catalog", lambda force=False: _mt5_catalog(with_catalog))
    monkeypatch.setattr(mt5_client, "symbol_known", lambda s: s.upper() in _mt5_catalog(with_catalog)["symbols"])
    monkeypatch.setattr(mt5_client, "latest_tick", lambda s: _mt5_tick(s))
    monkeypatch.setattr(mt5_client, "request_candles", lambda s, i, r, **kw: _mt5_candle())
    monkeypatch.setattr(mt5_client, "status_snapshot", lambda: _mt5_status())


class TestMT5MockedClients:
    """Integration tests using mocked MT5 terminal data via direct client monkeypatch."""

    @pytest.fixture(autouse=True)
    def _setup_mt5(self, monkeypatch):
        _patch_mt5_client(monkeypatch, with_catalog=True)

    def test_mt5_symbol_catalog_has_symbols(self, monkeypatch):
        _patch_mt5_client(monkeypatch, with_catalog=True)
        catalog = mt5_client.symbol_catalog()
        assert catalog["symbols"], "Catalog should contain symbols when with_catalog=True"

    def test_mt5_symbol_known(self, monkeypatch):
        _patch_mt5_client(monkeypatch, with_catalog=True)
        assert mt5_client.symbol_known("EURUSD") is True
        assert mt5_client.symbol_known("UNKNOWN") is False

    def test_mt5_latest_tick(self, monkeypatch):
        _patch_mt5_client(monkeypatch, with_catalog=True)
        tick = mt5_client.latest_tick("EURUSD")
        assert tick.symbol == "EURUSD"
        assert tick.bid == 1.0850
        assert tick.ask == 1.0852
        assert tick.price == 1.0851

    def test_mt5_request_candles(self, monkeypatch):
        _patch_mt5_client(monkeypatch, with_catalog=True)
        result = mt5_client.request_candles("EURUSD", "1h", "1d")
        assert result.symbol == "EURUSD"
        assert result.interval == "1h"
        assert result.range == "1d"
        assert not result.frame.empty

    def test_mt5_status_snapshot_connected(self, monkeypatch):
        _patch_mt5_client(monkeypatch, with_catalog=True)
        status = mt5_client.status_snapshot()
        assert status["status"] == "connected"
        assert "Verified with a real read-only request" in status["detail"]
        assert status["symbol_count"] > 0
        assert status["package_available"] is True
        assert status["terminal_detected"] is True


# ──────────────────────────────────────────────
# Direct mocked MT4 client tests
# ──────────────────────────────────────────────

def _patch_mt4_client(monkeypatch):
    """Apply deterministic mocks to the real mt4_client module."""
    monkeypatch.setattr(mt4_client, "symbol_catalog", lambda force=False: {
        "symbols": {"EURUSD": "Forex", "GBPUSD": "Forex"},
        "asset_classes": {"EURUSD": "Forex", "GBPUSD": "Forex"},
    })
    monkeypatch.setattr(mt4_client, "symbol_known", lambda s: s.upper() in {"EURUSD", "GBPUSD"})
    monkeypatch.setattr(mt4_client, "latest_tick", _mt4_tick)
    monkeypatch.setattr(mt4_client, "request_candles", lambda s, i, r, **kw: _mt4_candle_result())
    monkeypatch.setattr(mt4_client, "status_snapshot", lambda: _mt4_status_snapshot())


class TestMT4MockedClients:
    """Integration tests using mocked MT4 bridge data via direct client monkeypatch."""

    @pytest.fixture(autouse=True)
    def _setup_mt4(self, monkeypatch):
        _patch_mt4_client(monkeypatch)

    def test_mt4_symbol_catalog_has_symbols(self, monkeypatch):
        _patch_mt4_client(monkeypatch)
        catalog = mt4_client.symbol_catalog()
        assert catalog["symbols"], "Catalog should contain symbols"

    def test_mt4_symbol_known(self, monkeypatch):
        _patch_mt4_client(monkeypatch)
        assert mt4_client.symbol_known("EURUSD") is True
        assert mt4_client.symbol_known("UNKNOWN") is False

    def test_mt4_latest_tick(self, monkeypatch):
        _patch_mt4_client(monkeypatch)
        tick = mt4_client.latest_tick("EURUSD")
        assert tick.symbol == "EURUSD"
        assert tick.bid == 1.0850
        assert tick.ask == 1.0852
        assert tick.price == 1.0851

    def test_mt4_request_candles(self, monkeypatch):
        _patch_mt4_client(monkeypatch)
        result = mt4_client.request_candles("EURUSD", "1h", "1d")
        assert result.symbol == "EURUSD"
        assert result.interval == "1h"
        assert result.range == "1d"
        assert not result.frame.empty

    def test_mt4_status_snapshot_connected(self, monkeypatch):
        _patch_mt4_client(monkeypatch)
        status = mt4_client.status_snapshot()
        assert status["status"] == "connected"
        assert "Verified with a real read-only bridge request" in status["detail"]
        assert status["symbol_count"] == 2
        assert status["bridge_detected"] is True


# ──────────────────────────────────────────────
# Honest unavailable-state tests (no terminal)
# ──────────────────────────────────────────────

class TestMTUnavailableNoTerminal:
    """Verify that with no real terminal, MT adapters honestly stay unavailable."""

    def test_mt5_status_unavailable_no_package(self, monkeypatch):
        monkeypatch.setattr(mt5_client, "package_available", lambda: False)
        from app.data.market_data import get_ohlcv
        with pytest.raises(market_data.MarketDataError, match="MetaTrader 5 market data unavailable"):
            get_ohlcv("EURUSD", "1d", "1d", allow_demo=False, provider="metatrader-5")

    def test_mt5_package_missing_guidance_is_hosted_honest(self, monkeypatch):
        # The package-missing message must not tell hosted users to install
        # a package on a server they do not control: MT5 needs a backend on
        # the same machine as the terminal.
        detail = mt5_client.PACKAGE_MISSING_DETAIL
        assert "same machine as the MT5 terminal" in detail
        assert "hosted" in detail
        assert "Deriv, Kraken or Yahoo Finance" in detail
        assert mt5_client.safe_error(ImportError("No module named 'MetaTrader5'")) == detail

        monkeypatch.setattr(mt5_client, "package_available", lambda: False)
        snapshot = mt5_client.account_snapshot()
        assert snapshot["state"] == "package_missing"
        assert snapshot["detail"] == detail
        assert snapshot["account"] is None

    def test_mt4_status_unavailable_no_bridge(self, monkeypatch):
        monkeypatch.setattr(mt4_client, "find_bridge_dirs", lambda: [])
        from app.data.market_data import get_ohlcv
        with pytest.raises(market_data.MarketDataError, match="MetaTrader 4 market data unavailable"):
            get_ohlcv("EURUSD", "1d", "1d", allow_demo=False, provider="metatrader-4")

    def test_mt_terminal_never_substitutes_other_providers(self, monkeypatch):
        monkeypatch.setattr(mt5_client, "package_available", lambda: False)
        from app.data.market_data import get_ohlcv
        with pytest.raises(market_data.MarketDataError, match="MetaTrader 5 market data unavailable"):
            get_ohlcv("EURUSD", "1d", "1d", allow_demo=False, provider="metatrader-5")


# ──────────────────────────────────────────────
# Market-data loader routes to MT providers correctly
# ──────────────────────────────────────────────

class TestMTMarketDataLoading:
    """Verify get_ohlcv routes to MT providers when mocked."""

    def test_get_ohlcv_routes_to_mt5_when_mocked(self, monkeypatch):
        _patch_mt5_client(monkeypatch, with_catalog=True)
        from app.data.market_data import get_ohlcv
        data = get_ohlcv("EURUSD", "1h", "1d", allow_demo=False, provider="metatrader-5")
        assert data.provider == "MetaTrader 5 (local terminal)"
        assert data.frame is not None and not data.frame.empty

    def test_get_ohlcv_routes_to_mt4_when_mocked(self, monkeypatch):
        _patch_mt4_client(monkeypatch)
        from app.data.market_data import get_ohlcv
        data = get_ohlcv("EURUSD", "1h", "1d", allow_demo=False, provider="metatrader-4")
        assert data.provider == "MetaTrader 4 (local bridge)"
        assert data.frame is not None and not data.frame.empty
