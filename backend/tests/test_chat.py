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


def test_parse_query_distinguishes_definition_from_chart_question():
    definition = chat_service.parse_query("What is a trend?")
    chart_question = chat_service.parse_query("What is the trend for AAPL?")

    assert definition.intent == "definition"
    assert definition.topic == "trend"
    assert chart_question.intent == "trend"
    assert chart_question.symbol == "AAPL"


def test_parse_query_disambiguates_interval_and_range():
    parsed = chat_service.parse_query("Compare the 1h and 4h charts over 6mo")
    assert parsed.multi_timeframe is True
    assert parsed.intervals == ["1h", "4h"]
    assert parsed.range == "6mo"
    assert parsed.interval is None

    single = chat_service.parse_query("Show RSI for MSFT on 1d over 5d")
    assert single.intent == "rsi"
    assert single.interval == "1d"
    assert single.range == "5d"


def test_chat_compares_requested_timeframe_subset(monkeypatch):
    force_demo(monkeypatch)
    response = client.post(
        "/api/chat",
        json={"message": "Compare the 1h and 4h charts for AAPL"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["intent"] == "multi_timeframe"
    assert body["multi_timeframe"]["intervals"] == ["1h", "4h"]
    assert len(body["multi_timeframe"]["timeframe_reports"]) == 2


def test_chat_followup_uses_previous_chart_context(monkeypatch):
    force_demo(monkeypatch)
    conversation_id = "followup-context"

    first = client.post(
        "/api/chat",
        json={
            "message": "Analyse AAPL on the 1h chart",
            "conversation_id": conversation_id,
        },
    )
    followup = client.post(
        "/api/chat",
        json={
            "message": "Why is the trend bullish?",
            "conversation_id": conversation_id,
        },
    )

    assert first.json()["report"]["symbol"] == "AAPL"
    assert followup.json()["intent"] == "trend"
    assert followup.json()["report"]["symbol"] == "AAPL"
    assert followup.json()["report"]["interval"] == "1h"
    assert followup.json()["context_inferred"] is True
    assert followup.json()["resolved_symbol"] == "AAPL"


def test_chat_new_selection_overrides_previous_context(monkeypatch):
    force_demo(monkeypatch)
    conversation_id = "switch-chart"

    client.post(
        "/api/chat",
        json={
            "message": "Analyse AAPL on the 1h chart",
            "conversation_id": conversation_id,
        },
    )
    response = client.post(
        "/api/chat",
        json={
            "message": "Explain RSI",
            "symbol": "MSFT",
            "interval": "4h",
            "conversation_id": conversation_id,
        },
    )

    body = response.json()
    assert body["report"]["symbol"] == "MSFT"
    assert body["report"]["interval"] == "4h"
    assert body["resolved_symbol"] == "MSFT"
    assert body["context_inferred"] is False


def test_chat_followup_multi_timeframe_keeps_current_interval(monkeypatch):
    force_demo(monkeypatch)
    conversation_id = "followup-multi"

    client.post(
        "/api/chat",
        json={
            "message": "Analyse AAPL on the 1h chart",
            "conversation_id": conversation_id,
        },
    )
    response = client.post(
        "/api/chat",
        json={
            "message": "Compare it with the 4-hour timeframe",
            "conversation_id": conversation_id,
        },
    )

    body = response.json()
    assert body["intent"] == "multi_timeframe"
    assert body["multi_timeframe"]["intervals"] == ["1h", "4h"]


def test_chat_handles_analysis_exception_without_stack_trace(monkeypatch):
    force_demo(monkeypatch)

    def broken(*_args, **_kwargs):
        raise ValueError("sensitive internal failure")

    monkeypatch.setattr(chat_service, "build_single_report", broken)
    response = client.post(
        "/api/chat",
        json={"message": "Analyse AAPL", "interval": "1d", "range": "6mo"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["report"] is None
    assert body["needs_clarification"] is True
    assert "unusable result" in body["answer"].lower()
    assert "sensitive internal failure" not in response.text


def test_chat_reports_resolved_context_without_changing_question_context():
    response = client.post(
        "/api/chat",
        json={
            "message": "What does RSI mean?",
            "symbol": "AAPL",
            "interval": "1h",
            "range": "3mo",
        },
    )
    body = response.json()
    assert body["intent"] == "definition"
    assert body["report"] is None
    assert body["resolved_symbol"] == "AAPL"
    assert body["resolved_interval"] == "1h"
    assert body["resolved_range"] == "3mo"
