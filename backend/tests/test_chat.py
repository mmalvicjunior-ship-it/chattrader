"""Tests for the local deterministic educational chatbot."""

import pytest
from fastapi.testclient import TestClient

import app.data.market_data as market_data
from app.main import app
from app.models.schemas import EDUCATIONAL_DISCLAIMER
from app.services import chat_service
from app.services import paper_trading

client = TestClient(app)

ALLOWED_CATEGORIES = {
    "bullish",
    "bearish",
    "neutral",
    "conflicting",
    "informational",
}


@pytest.fixture(autouse=True)
def clear_state():
    market_data._market_cache.clear()
    market_data._cache_inflight.clear()
    chat_service.reset_conversations()
    yield
    market_data._market_cache.clear()
    market_data._cache_inflight.clear()
    chat_service.reset_conversations()


def force_demo(monkeypatch):
    def offline(*_args, **_kwargs):
        raise RuntimeError("offline for test")

    monkeypatch.setattr("app.data.market_data._fetch_yahoo", offline)


def test_parse_query_extracts_symbol_interval_range_and_topic():
    parsed = chat_service.parse_query("Explain RSI for MSFT on 1h over 6mo")
    assert parsed.intent == "rsi"
    assert parsed.topic == "rsi"
    assert parsed.symbol == "MSFT"
    assert parsed.interval == "1h"
    assert parsed.range == "6mo"
    assert parsed.multi_timeframe is False


def test_parse_query_detects_multi_timeframe_request():
    parsed = chat_service.parse_query("Compare timeframes for AAPL")
    assert parsed.intent == "multi_timeframe"
    assert parsed.multi_timeframe is True
    assert parsed.symbol == "AAPL"
    assert parsed.interval is None


def test_chat_answers_trend_with_grounded_report(monkeypatch):
    force_demo(monkeypatch)
    response = client.post(
        "/api/chat",
        json={
            "message": "What is the trend?",
            "symbol": "AAPL",
            "interval": "1d",
            "range": "6mo",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["intent"] == "trend"
    assert body["source"] == "demo"
    assert body["needs_clarification"] is False

    report = body["report"]
    assert report["symbol"] == "AAPL"
    assert report["interval"] == "1d"
    assert report["range"] == "6mo"
    assert report["source"] == "demo"
    assert "demo" in report["source_label"].lower()
    assert report["uncertainty"] in ("low", "moderate", "high")
    assert report["data_quality"] in ("complete", "limited", "unavailable")
    assert report["evidence"]
    assert {item["category"] for item in report["evidence"]} <= ALLOWED_CATEGORIES
    assert "Uncertainty:" in body["answer"]
    assert "not financial advice" in body["answer"].lower()
    assert body["disclaimer"] == EDUCATIONAL_DISCLAIMER


def test_chat_explains_rsi_without_prediction(monkeypatch):
    force_demo(monkeypatch)
    response = client.post(
        "/api/chat",
        json={"message": "Explain RSI for AAPL on the daily chart"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["intent"] == "rsi"
    assert "RSI" in body["answer"]
    assert "momentum" in body["answer"].lower()
    assert "not a buy or sell signal" in body["answer"].lower()
    assert any(item["source_field"] == "rsi.latest" for item in body["report"]["evidence"])


def test_chat_creates_multi_timeframe_report(monkeypatch):
    force_demo(monkeypatch)
    response = client.post("/api/chat", json={"message": "Compare timeframes for AAPL"})
    assert response.status_code == 200
    body = response.json()
    assert body["intent"] == "multi_timeframe"
    multi = body["multi_timeframe"]
    assert multi is not None
    assert multi["intervals"] == ["1h", "4h", "1d", "1wk"]
    assert len(multi["timeframe_reports"]) == 4
    assert all(
        item["interval"] == item["report"]["interval"]
        for item in multi["timeframe_reports"]
    )
    assert all(item["report"]["source"] == "demo" for item in multi["timeframe_reports"])
    assert multi["agreement"] in {
        "bullish_leaning",
        "bearish_leaning",
        "mixed",
        "neutral_or_insufficient",
    }
    assert "not directly comparable" in body["answer"].lower()


def test_chat_asks_for_symbol_when_missing():
    response = client.post("/api/chat", json={"message": "What is the trend?"})
    assert response.status_code == 200
    body = response.json()
    assert body["needs_clarification"] is True
    assert body["report"] is None
    assert "which symbol" in body["answer"].lower()
    assert body["follow_up_questions"]


def test_chat_refuses_trade_execution(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("paper-trading function was called by chat")

    monkeypatch.setattr(paper_trading.paper_account, "buy", forbidden)
    monkeypatch.setattr(paper_trading.paper_account, "sell", forbidden)
    monkeypatch.setattr(paper_trading.paper_account, "reset", forbidden)
    monkeypatch.setattr(paper_trading.paper_account, "snapshot", forbidden)

    response = client.post("/api/chat", json={"message": "Buy 100 AAPL now"})
    assert response.status_code == 200
    body = response.json()
    assert body["intent"] == "out_of_scope"
    assert body["report"] is None
    assert "cannot place trades" in body["answer"].lower()


def test_chat_grounded_request_never_invokes_paper_trading(monkeypatch):
    force_demo(monkeypatch)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("paper-trading function was called by chat")

    monkeypatch.setattr(paper_trading.paper_account, "buy", forbidden)
    monkeypatch.setattr(paper_trading.paper_account, "sell", forbidden)
    monkeypatch.setattr(paper_trading.paper_account, "reset", forbidden)
    monkeypatch.setattr(paper_trading.paper_account, "snapshot", forbidden)

    response = client.post(
        "/api/chat",
        json={"message": "Show candlestick patterns for MSFT"},
    )
    assert response.status_code == 200
    assert response.json()["report"] is not None


def test_chat_handles_invalid_symbol_as_clarification():
    response = client.post(
        "/api/chat",
        json={"message": "trend", "symbol": "BAD SYMBOL"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["needs_clarification"] is True
    assert body["report"] is None
    assert "could not use that chart context" in body["answer"].lower()


def test_chat_conversation_history_is_in_memory_and_capped(monkeypatch):
    force_demo(monkeypatch)
    first = client.post(
        "/api/chat",
        json={
            "message": "What is the trend for AAPL?",
            "conversation_id": "memory-test",
        },
    )
    second = client.post(
        "/api/chat",
        json={"message": "RSI please", "conversation_id": "memory-test"},
    )
    assert first.json()["conversation_id"] == "memory-test"
    assert second.json()["conversation_id"] == "memory-test"
    assert second.json()["report"]["symbol"] == "AAPL"

    state = chat_service._CONVERSATIONS["memory-test"]
    assert len(state.messages) == 4
    assert [message.role for message in state.messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]

    chat_service.reset_conversations()
    assert chat_service._CONVERSATIONS == {}


def test_chat_rejects_empty_message():
    assert client.post("/api/chat", json={"message": ""}).status_code == 422
