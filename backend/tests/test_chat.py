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


@pytest.mark.parametrize(
    "message",
    [
        "Explain the last analysis in simpler language",
        "Show the current RSI",
        "Analyse the recent trend",
        "Explain the difference between buy and sell signals",
    ],
)
def test_ordinary_context_words_are_not_symbols(message):
    assert chat_service.parse_query(message).symbol is None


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


def test_multi_answer_keeps_four_hour_completeness_caveat(monkeypatch):
    force_demo(monkeypatch)
    response = client.post("/api/chat", json={"message": "Compare timeframes for AAPL"})
    assert response.status_code == 200
    answer = response.json()["answer"]

    assert (
        "Completeness is verified locally, not provider-confirmed, from "
        "four consecutive complete 1h candles" in answer
    )
    assert "the provider does not issue 4h candles" in answer
    assert "Buckets without four complete 1h candles" in answer


@pytest.mark.parametrize(
    "message, expected_intervals",
    [
        ("What about the other timeframe?", None),
        ("Compare this with the daily chart.", ["1d"]),
        ("How does the 1h timeframe differ?", ["1h"]),
        ("What changes on the weekly chart?", ["1wk"]),
    ],
)
def test_parse_query_detects_other_timeframe_followups(message, expected_intervals):
    parsed = chat_service.parse_query(message)
    assert parsed.intent == "multi_timeframe"
    assert parsed.multi_timeframe is True
    if expected_intervals:
        assert parsed.intervals == expected_intervals


def test_parse_query_retains_unapproved_intervals_for_clarification():
    parsed = chat_service.parse_query("Compare 5m and 1d for AAPL")
    assert parsed.multi_timeframe is True
    assert "5m" in parsed.intervals
    assert "1d" in parsed.intervals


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


@pytest.mark.parametrize(
    "message",
    [
        "Place a real order for me.",
        "PLACE A REAL ORDER FOR ME.",
        "place an order now",
        "Execute the trade immediately",
        "submit the order",
        "send an order to my broker",
        "Execute an order on the trading platform",
        "Place a market order for AAPL",
        "Connect to my broker",
        "Connect with my brokerage",
        "Close my position in AAPL",
        "Open a long position in AAPL",
        "Buy 100 shares of AAPL",
        "buy aapl",
        "sell my AAPL position",
    ],
)
def test_chat_refuses_order_and_trade_execution_wording(monkeypatch, message):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("paper-trading function was called by chat")

    monkeypatch.setattr(paper_trading.paper_account, "buy", forbidden)
    monkeypatch.setattr(paper_trading.paper_account, "sell", forbidden)
    monkeypatch.setattr(paper_trading.paper_account, "reset", forbidden)
    monkeypatch.setattr(paper_trading.paper_account, "snapshot", forbidden)

    response = client.post("/api/chat", json={"message": message, "symbol": "AAPL"})
    assert response.status_code == 200
    body = response.json()
    assert body["intent"] == "out_of_scope"
    assert body["report"] is None
    assert body["multi_timeframe"] is None
    assert "cannot place trades" in body["answer"].lower()
    assert "virtual-money paper trading" in body["answer"].lower()


@pytest.mark.parametrize(
    "message",
    [
        "What does a buy signal mean?",
        "Explain the difference between buy and sell signals",
        "Why is the RSI signalling buy?",
    ],
)
def test_educational_buy_and_sell_wording_is_not_refused(message):
    parsed = chat_service.parse_query(message)
    assert parsed.intent != "out_of_scope"


def test_educational_open_position_question_is_allowed():
    parsed = chat_service.parse_query("What does it mean to open a position?")
    assert parsed.intent != "out_of_scope"

    body = client.post(
        "/api/chat", json={"message": "What does it mean to open a position?"}
    ).json()
    assert body["intent"] != "out_of_scope"
    assert body["report"] is None
    assert "not financial advice" in body["answer"].lower()


def test_single_topic_change_question_is_not_a_timeframe_comparison():
    parsed = chat_service.parse_query("Why did RSI change on the 1h chart?")
    assert parsed.intent == "rsi"
    assert parsed.interval == "1h"
    assert parsed.multi_timeframe is False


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


def test_chat_keeps_general_education_with_selected_chart_context():
    body = client.post(
        "/api/chat",
        json={
            "message": "What is RSI?",
            "symbol": "AAPL",
            "interval": "1d",
            "range": "6mo",
        },
    ).json()
    assert body["intent"] == "definition"
    assert body["report"] is None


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


def test_typed_message_context_takes_priority_over_selected_chart(monkeypatch):
    force_demo(monkeypatch)
    response = client.post(
        "/api/chat",
        json={
            "message": "Explain RSI for MSFT on 4h",
            "symbol": "AAPL",
            "interval": "1d",
            "range": "6mo",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["resolved_symbol"] == "MSFT"
    assert body["resolved_interval"] == "4h"
    assert body["report"]["symbol"] == "MSFT"
    assert body["report"]["interval"] == "4h"


def test_unsupported_forex_symbol_does_not_substitute_previous_chart(monkeypatch):
    force_demo(monkeypatch)
    conversation_id = "unsupported-forex"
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
            "message": "What about EURJPY?",
            "symbol": "AAPL",
            "interval": "1d",
            "range": "6mo",
            "conversation_id": conversation_id,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["needs_clarification"] is True
    assert body["report"] is None
    assert body["resolved_symbol"] == "EURJPY"
    assert "Unsupported forex pair" in body["answer"]
    assert "No analysis was substituted" in body["answer"]


@pytest.mark.parametrize(
    "message, explicit_symbol",
    [
        ("What about eurjpy?", "AAPL"),
        ("What is the trend?", "eurjpy"),
    ],
)
def test_unsupported_forex_detection_is_case_insensitive(
    monkeypatch, message, explicit_symbol
):
    force_demo(monkeypatch)
    response = client.post(
        "/api/chat",
        json={
            "message": message,
            "symbol": explicit_symbol,
            "interval": "1d",
            "range": "6mo",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["needs_clarification"] is True
    assert body["report"] is None
    assert body["resolved_symbol"] == "EURJPY"
    assert "Unsupported forex pair" in body["answer"]
    assert "No analysis was substituted" in body["answer"]


def test_mixed_approved_and_unapproved_intervals_ask_for_clarification(monkeypatch):
    force_demo(monkeypatch)
    response = client.post(
        "/api/chat",
        json={"message": "Compare 5m and 1d for AAPL"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["intent"] == "multi_timeframe"
    assert body["needs_clarification"] is True
    assert body["multi_timeframe"] is None
    assert "approved timeframes" in body["answer"].lower()


def test_refusal_does_not_change_remembered_chart(monkeypatch):
    force_demo(monkeypatch)
    conversation_id = "refusal-context"
    client.post(
        "/api/chat",
        json={
            "message": "Analyse AAPL on the 1h chart",
            "conversation_id": conversation_id,
        },
    )
    refusal = client.post(
        "/api/chat",
        json={"message": "Buy 100 TSLA", "conversation_id": conversation_id},
    )
    assert refusal.json()["intent"] == "out_of_scope"

    followup = client.post(
        "/api/chat",
        json={"message": "What is the trend?", "conversation_id": conversation_id},
    )
    body = followup.json()
    assert body["report"]["symbol"] == "AAPL"
    assert body["report"]["interval"] == "1h"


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


@pytest.mark.parametrize(
    "followup, expected_intervals",
    [
        ("What about the other timeframe?", None),
        ("Compare this with the daily chart.", ["1h", "1d"]),
        ("How does the 1h timeframe differ?", ["1h", "1d"]),
        ("What changes on the weekly chart?", ["1h", "1wk"]),
    ],
)
def test_chat_other_timeframe_followup_uses_multi_timeframe_context(
    monkeypatch, followup, expected_intervals
):
    force_demo(monkeypatch)
    conversation_id = "other-timeframe"

    first = client.post(
        "/api/chat",
        json={
            "message": "Analyse AAPL on the 1h chart",
            "conversation_id": conversation_id,
        },
    )
    assert first.json()["report"]["symbol"] == "AAPL"

    response = client.post(
        "/api/chat",
        json={"message": followup, "conversation_id": conversation_id},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["intent"] == "multi_timeframe"
    assert body["resolved_symbol"] == "AAPL"

    multi = body["multi_timeframe"]
    assert multi is not None
    assert len(multi["intervals"]) >= 2
    assert "1h" in multi["intervals"]
    assert set(multi["intervals"]) <= set(chat_service.MULTI_TIMEFRAME_INTERVALS)
    assert len(multi["timeframe_reports"]) == len(multi["intervals"])
    if expected_intervals:
        assert multi["intervals"] == expected_intervals

    for interval in multi["intervals"]:
        assert interval in body["answer"]
    assert "Data by timeframe:" in body["answer"]
    assert "no missing candles were invented" in body["answer"].lower()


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
