"""Local deterministic educational chart chatbot.

No API key, external model, broker connection, or trade execution is used. The
responder parses a question, reuses existing analysis services, and returns a
grounded answer with structured evidence. Conversation history is in-memory
only and is never written to disk.
"""

from __future__ import annotations

import re
import threading
import uuid
from dataclasses import dataclass, field

from app.data import MarketDataError, normalize_symbol, validate_range
from app.models.schemas import (
    EDUCATIONAL_DISCLAIMER,
    ChatMessage,
    ChatRequest,
    ChatResponse,
)
from app.services.evidence_service import summarize_evidence
from app.services.multi_timeframe_service import (
    build_multi_timeframe_report,
    build_single_report,
)

MAX_HISTORY_MESSAGES = 12
MAX_CONVERSATIONS = 100

_CONVERSATIONS: dict[str, "ConversationState"] = {}
_LOCK = threading.RLock()

CHAT_SINGLE_INTERVALS = {
    "1m", "5m", "15m", "30m", "1h", "4h", "1d", "1wk", "1mo"
}

_NON_SYMBOL_TOKENS = {
    "A", "AN", "ABOUT", "ACCOUNT", "AGREEMENT", "ALL", "AND", "ANNUAL", "ARE",
    "ATR", "BACK", "BASE", "BASIC", "BASICS", "BEARISH", "BEGINNER", "BODY",
    "BROKER", "BULLISH", "BUY", "CANDLE", "CANDLES", "CANDLESTICK", "CAN",
    "CHART", "CHARTING", "CLOSE", "CONDITIONS", "CONFLICTING", "CONFLICT",
    "DAILY", "DAY", "DAYS", "DEFINE", "DEFINITION", "DETAILS", "DIRECTION",
    "DO", "DOES", "EMA", "EVIDENCE", "EXPLAIN", "FOR", "FRAME", "FRAMES",
    "GIVE", "HISTORY", "HOURLY", "HOW", "I", "IN", "INFORMATIONAL", "IS",
    "IT", "ITS", "LEVEL", "LEVELS", "LIMITED", "MACD", "MARKET", "ME",
    "MINUTE", "MINUTELY", "MONTH", "MONTHLY", "MULTI", "MY", "NEUTRAL", "NO",
    "NOW", "OF", "ON", "OR", "OUR", "OVER", "PAST", "PATTERN", "PATTERNS",
    "PLEASE", "POSITION", "PREDICT", "PREDICTION", "PRICE", "RANGE", "REAL",
    "RESISTANCE", "RSI", "SELL", "SHAPE", "SHAPES", "SHOW", "SIGNAL", "SIGNALS",
    "SMA", "SUMMARY", "SUMMARIZE", "SUPPORT", "TARGET", "TELL", "THAT",
    "THE", "THEIR", "THEM", "THESE", "THIS", "THOSE", "TIME", "TIMEFRAME",
    "TIMEFRAMES", "TODAY", "TO", "TRADE", "TRADING", "TREND", "UNIVERSITY",
    "VOLUME", "VOLATILITY", "WANT", "WAS", "WEEK", "WEEKLY", "WHAT", "WHEN",
    "WHERE", "WHY", "WIDER", "WITH", "WOULD", "YOU",
}

_RANGE_PATTERNS = [
    (re.compile(r"\b(?:1|one)\s*(?:mo|month)\b|\blast month\b", re.I), "1mo"),
    (re.compile(r"\b(?:3|three)\s*mo(?:nths)?\b", re.I), "3mo"),
    (re.compile(r"\b(?:6|six)\s*mo(?:nths)?\b|\bhalf year\b", re.I), "6mo"),
    (re.compile(r"\b(?:1|one)\s*(?:y|yr|year)\b|\bannual\b", re.I), "1y"),
    (re.compile(r"\b(?:2|two)\s*(?:y|yr|years)\b", re.I), "2y"),
    (re.compile(r"\b(?:5|five)\s*(?:y|yr|years)\b", re.I), "5y"),
    (re.compile(r"\b(?:5|five)\s*(?:d|days)\b|\blast week\b", re.I), "5d"),
    (re.compile(r"\b(?:1|one)\s*(?:d|day)\b|\btoday\b|\blast day\b", re.I), "1d"),
]

_INTERVAL_PATTERNS = [
    (re.compile(r"\b4\s*h(?:ours?)?\b|\b4h\b", re.I), "4h"),
    (
        re.compile(
            r"\b1\s*h(?:ours?)?\b|\b1h\b|\bhourly\b|\b60\s*m(?:in(?:ute)?s?)?\b",
            re.I,
        ),
        "1h",
    ),
    (re.compile(r"\b30\s*m(?:in(?:ute)?s?)?\b|\b30m\b", re.I), "30m"),
    (re.compile(r"\b15\s*m(?:in(?:ute)?s?)?\b|\b15m\b", re.I), "15m"),
    (re.compile(r"\b5\s*m(?:in(?:ute)?s?)?\b|\b5m\b", re.I), "5m"),
    (re.compile(r"\b1\s*m(?:in(?:ute)?s?)?\b|\b1m\b|\bminutely\b", re.I), "1m"),
    (re.compile(r"\b1\s*wk\b|\b1wk\b|\bweekly\b|\b(?:one\s+)?week\b", re.I), "1wk"),
    (re.compile(r"\b1\s*d\b|\b1d\b|\bdaily\b|\b(?:one\s+)?day\b", re.I), "1d"),
    (re.compile(r"\b1\s*mo(?:nth)?\b|\bmonthly\b", re.I), "1mo"),
]

_SYMBOL_CONTEXT = re.compile(
    r"\b(?:for|of|on|about|ticker|symbol)\s+([A-Za-z][A-Za-z0-9.\-]{0,19})\b",
    re.I,
)

_MULTI_PHRASES = (
    "multi timeframe",
    "multi-timeframe",
    "multiple timeframe",
    "multiple timeframes",
    "compare timeframe",
    "compare timeframes",
    "compare time frames",
    "across timeframe",
    "across timeframes",
    "across time frames",
    "different timeframe",
    "different timeframes",
    "different time frames",
    "timeframes",
    "time frames",
    "weekly and daily",
    "daily and weekly",
)

_OUT_OF_SCOPE_PHRASES = (
    "place a trade",
    "place trade",
    "buy ",
    "sell ",
    "should i buy",
    "should i sell",
    "open a position",
    "close a position",
    "connect my broker",
    "connect to a broker",
    "real money",
    "live trading",
    "price target",
    "predict the price",
    "will the price go",
    "guarantee",
    "portfolio",
    "account balance",
)

_DEFINITION_PHRASES = (
    "what is",
    "what are",
    "what does",
    "define",
    "definition",
    "explain",
    "beginner",
)

_DEFINITION_TOPICS = {
    "rsi",
    "macd",
    "moving_averages",
    "patterns",
    "volume",
    "volatility",
    "support_resistance",
}

_DEFINITIONS = {
    "rsi": (
        "RSI (relative strength index) is a 0-100 momentum reading that compares the size "
        "of recent gains with recent losses. Readings above 70 are often called overbought "
        "and below 30 oversold, but extremes can persist and RSI alone is not a buy or sell "
        "signal."
    ),
    "macd": (
        "MACD compares a faster and a slower moving average. Its signal line smooths that "
        "difference, and the histogram shows the gap between them. It describes recent "
        "momentum, not a guaranteed reversal."
    ),
    "moving_averages": (
        "Moving averages smooth past closes so the general path is easier to see. A shorter "
        "average reacts sooner than a longer one; their relationship describes past price "
        "behaviour and does not predict the next candle."
    ),
    "patterns": (
        "Candlestick patterns are named shapes based on a candle's body and shadows, sometimes "
        "with the previous one or two candles as context. They describe past OHLC geometry; "
        "the same shape can appear before prices rise, fall, or move sideways."
    ),
    "volume": (
        "Volume shows how many shares or contracts traded in a candle. Comparing it with its "
        "moving average describes participation in past moves; high volume does not guarantee "
        "that a direction will continue."
    ),
    "volatility": (
        "Volatility describes how wide recent price swings have been. ATR measures typical "
        "range in price units, while historical volatility annualizes log-return variation. "
        "Higher volatility means more uncertainty, not a market direction."
    ),
    "trend": (
        "A trend reading here is a rule-based label: uptrend, downtrend, or sideways. It comes "
        "from comparing short and long averages with recent price in the selected historical "
        "sample. It is not a forecast."
    ),
    "support_resistance": (
        "Support and resistance zones are clusters of past swing lows and highs. They can help "
        "you frame questions about where price reacted before, but they are not guaranteed "
        "barriers or targets."
    ),
}


@dataclass
class ConversationState:
    messages: list[ChatMessage] = field(default_factory=list)
    symbol: str | None = None
    interval: str | None = None
    range: str | None = None


@dataclass
class ParsedQuery:
    intent: str
    topic: str | None = None
    symbol: str | None = None
    interval: str | None = None
    range: str | None = None
    multi_timeframe: bool = False


def reset_conversations() -> None:
    """Clear all in-memory conversations (used by tests; no disk state exists)."""
    with _LOCK:
        _CONVERSATIONS.clear()


def _append_message(state: ConversationState, message: ChatMessage) -> None:
    state.messages.append(message)
    if len(state.messages) > MAX_HISTORY_MESSAGES:
        del state.messages[:-MAX_HISTORY_MESSAGES]


def _normalize_chat_interval(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    if cleaned not in CHAT_SINGLE_INTERVALS:
        raise MarketDataError(
            "Interval must be one of: " + ", ".join(sorted(CHAT_SINGLE_INTERVALS)) + "."
        )
    return cleaned


def _extract_symbol(text: str) -> str | None:
    for match in _SYMBOL_CONTEXT.finditer(text):
        candidate = match.group(1)
        if candidate.upper() in _NON_SYMBOL_TOKENS:
            continue
        try:
            return normalize_symbol(candidate)
        except MarketDataError:
            continue

    for token in re.findall(r"\b[A-Z][A-Z0-9.\-]{0,19}\b", text.upper()):
        if len(token) < 2 or token in _NON_SYMBOL_TOKENS:
            continue
        try:
            return normalize_symbol(token)
        except MarketDataError:
            continue
    return None


def _extract_range(text: str) -> str | None:
    for pattern, value in _RANGE_PATTERNS:
        if pattern.search(text):
            return value
    return None


def _extract_intervals(text: str) -> list[str]:
    found: list[str] = []
    for pattern, value in _INTERVAL_PATTERNS:
        if pattern.search(text) and value not in found:
            found.append(value)
    return found


def _detect_topic(lower: str) -> str | None:
    if re.search(r"\brsi\b|relative strength", lower):
        return "rsi"
    if re.search(r"\bmacd\b", lower):
        return "macd"
    if re.search(r"\bmoving average|\bsma\b|\bema\b|\baverage\b", lower):
        return "moving_averages"
    if re.search(
        r"\bpattern|\bcandlestick|\bhammer|\bengulf|\bdoji|\bharami|\bstars?\b", lower
    ):
        return "patterns"
    if re.search(r"\bvolume\b", lower):
        return "volume"
    if re.search(r"\bvolatility|\batr\b|\bswings?\b", lower):
        return "volatility"
    if re.search(r"\bsupport|\bresistance|\blevels?\b", lower):
        return "support_resistance"
    if re.search(r"\btrend|\bdirection\b|\bsideways\b", lower):
        return "trend"
    if re.search(
        r"\bbullish|\bbearish|\bevidence|\bmarket conditions|\boverall\b|\bsummary\b",
        lower,
    ):
        return "evidence"
    return None


def parse_query(message: str) -> ParsedQuery:
    """Parse intent and context locally; validation of explicit context happens later."""
    lower = message.lower()
    masked = lower
    for pattern, _value in _RANGE_PATTERNS:
        masked = pattern.sub(" ", masked)

    range_value = _extract_range(lower)
    intervals = _extract_intervals(masked)
    multi = any(phrase in lower for phrase in _MULTI_PHRASES) or len(intervals) >= 2
    interval_value = None if multi else (intervals[0] if intervals else None)
    symbol = _extract_symbol(message)

    if any(phrase in lower for phrase in _OUT_OF_SCOPE_PHRASES):
        return ParsedQuery(
            intent="out_of_scope",
            symbol=symbol,
            interval=interval_value,
            range=range_value,
            multi_timeframe=multi,
        )

    topic = _detect_topic(lower)
    wants_definition = any(phrase in lower for phrase in _DEFINITION_PHRASES)

    if multi:
        intent = "multi_timeframe"
    elif topic in _DEFINITION_TOPICS and symbol is None and wants_definition:
        intent = "definition"
    elif topic:
        intent = topic
    elif wants_definition:
        intent = "definition"
    elif re.search(r"\bhelp\b|\bwhat can you do\b|\bcapabilities\b", lower):
        intent = "help"
    else:
        intent = "general_summary"

    return ParsedQuery(
        intent=intent,
        topic=topic,
        symbol=symbol,
        interval=interval_value,
        range=range_value,
        multi_timeframe=multi,
    )


def _definition_answer(topic: str | None) -> str:
    if topic and topic in _DEFINITIONS:
        return _DEFINITIONS[topic] + " " + EDUCATIONAL_DISCLAIMER
    return (
        "I can explain moving averages, RSI, MACD, volume, ATR/volatility, support and "
        "resistance, candlestick patterns, trend labels, or multi-timeframe evidence. "
        + EDUCATIONAL_DISCLAIMER
    )


def _help_answer() -> str:
    return (
        "Ask a question such as 'What is the trend for AAPL?', 'Explain RSI on the 1h "
        "chart', 'Show candlestick patterns for MSFT', or 'Compare timeframes for AAPL'. "
        "I use the existing analysis rules, label live versus demo data, and never place trades. "
        + EDUCATIONAL_DISCLAIMER
    )


def _out_of_scope_answer() -> str:
    return (
        "I cannot place trades, connect to a broker, access a live account, or promise a price "
        "outcome. I can only provide educational analysis of historical chart data. "
        + EDUCATIONAL_DISCLAIMER
    )


def _clarification_answer(topic: str | None) -> str:
    subject = topic.replace("_", " ") if topic else "chart"
    return (
        f"Which symbol should I use for the {subject} question? For example: "
        "'What is the trend for AAPL?' You can also select a symbol in the dashboard."
    )


def _topic_grounding(intent: str, report) -> str:
    source_fields = {
        "rsi": {"rsi.latest"},
        "macd": {"macd.histogram"},
        "moving_averages": {"moving_averages"},
        "patterns": {"patterns.patterns"},
        "volume": {"volume.observation"},
        "volatility": {"volatility.classification"},
        "support_resistance": {"support_resistance"},
        "trend": {"trend.direction"},
    }
    wanted = source_fields.get(intent)
    if not wanted:
        return ""
    matches = [item for item in report.evidence if item.source_field in wanted]
    if not matches:
        return f"No {intent.replace('_', ' ')} evidence was available in this sample."
    detail = matches[0].detail
    if intent in _DEFINITIONS:
        return _DEFINITIONS[intent] + " Latest reading: " + detail
    return detail


def _grounded_answer(intent: str, report) -> str:
    lead = (
        f"For {report.symbol} on {report.interval} candles over {report.range}, "
        f"the grounded reading uses {report.source_label.rstrip('.')}."
    )
    topic_text = _topic_grounding(intent, report)
    evidence_text = summarize_evidence(report.evidence)
    quality_text = (
        f"Uncertainty: {report.uncertainty}. Data quality: {report.data_quality}. "
        + "; ".join(report.data_notes)
        + "."
    )
    return " ".join(
        part for part in (lead, topic_text, evidence_text, quality_text, report.disclaimer) if part
    )


def _multi_answer(report) -> str:
    lean_text = "; ".join(
        f"{item.interval}: {item.lean.replace('_', ' ')}"
        for item in report.timeframe_reports
    )
    agreement = report.agreement.replace("_", " ")
    return (
        f"For {report.symbol}, the approved intervals are {', '.join(report.intervals)}. "
        f"{report.summary} Interval leans: {lean_text}. Overall agreement: {agreement}. "
        f"Uncertainty is reported separately on each interval because data from different "
        f"timeframes is not directly comparable. {report.disclaimer}"
    )


def _response(
    *,
    conversation_id: str,
    answer: str,
    intent: str,
    source: str,
    needs_clarification: bool = False,
    follow_up_questions: list[str] | None = None,
    report=None,
    multi=None,
) -> ChatResponse:
    return ChatResponse(
        conversation_id=conversation_id,
        answer=answer,
        intent=intent,
        source=source,  # type: ignore[arg-type]
        needs_clarification=needs_clarification,
        follow_up_questions=follow_up_questions or [],
        report=report,
        multi_timeframe=multi,
        disclaimer=EDUCATIONAL_DISCLAIMER,
    )


def handle_chat(request: ChatRequest) -> ChatResponse:
    """Handle one chat turn using only in-memory conversation state."""
    conversation_id = (request.conversation_id or "").strip() or str(uuid.uuid4())
    user_message = ChatMessage(role="user", content=request.message)
    parsed = parse_query(request.message)

    with _LOCK:
        state = _CONVERSATIONS.get(conversation_id)
        if state is None:
            if len(_CONVERSATIONS) >= MAX_CONVERSATIONS:
                _CONVERSATIONS.pop(next(iter(_CONVERSATIONS)))
            state = ConversationState()
            _CONVERSATIONS[conversation_id] = state
        _append_message(state, user_message)

        symbol_value = request.symbol or parsed.symbol or state.symbol
        interval_value = request.interval or parsed.interval or state.interval
        range_value = request.range or parsed.range or state.range

        try:
            symbol = normalize_symbol(symbol_value) if symbol_value else None
            interval = _normalize_chat_interval(interval_value)
            range_ = validate_range(range_value) if range_value else None
        except MarketDataError as error:
            answer = (
                f"I could not use that chart context: {error} Please try a symbol such as "
                "AAPL, an interval such as 1d, and a range such as 6mo."
            )
            response = _response(
                conversation_id=conversation_id,
                answer=answer,
                intent=parsed.intent,
                source="none",
                needs_clarification=True,
                follow_up_questions=["Which symbol and timeframe should I use?"],
            )
            _append_message(state, ChatMessage(role="assistant", content=answer))
            return response

        if symbol:
            state.symbol = symbol
        if interval:
            state.interval = interval
        if range_:
            state.range = range_

        if parsed.intent == "out_of_scope":
            answer = _out_of_scope_answer()
            response = _response(
                conversation_id=conversation_id,
                answer=answer,
                intent=parsed.intent,
                source="none",
            )
        elif parsed.intent == "help":
            answer = _help_answer()
            response = _response(
                conversation_id=conversation_id,
                answer=answer,
                intent=parsed.intent,
                source="none",
            )
        elif parsed.intent == "definition":
            answer = _definition_answer(parsed.topic)
            response = _response(
                conversation_id=conversation_id,
                answer=answer,
                intent=parsed.intent,
                source="none",
            )
        elif parsed.intent == "multi_timeframe":
            if not symbol:
                answer = _clarification_answer("multi-timeframe")
                response = _response(
                    conversation_id=conversation_id,
                    answer=answer,
                    intent=parsed.intent,
                    source="none",
                    needs_clarification=True,
                    follow_up_questions=["Which symbol should I compare across timeframes?"],
                )
            else:
                try:
                    multi = build_multi_timeframe_report(
                        symbol, range_ or "6mo", adapter=None
                    )
                    answer = _multi_answer(multi)
                    response = _response(
                        conversation_id=conversation_id,
                        answer=answer,
                        intent=parsed.intent,
                        source=multi.source,
                        follow_up_questions=[
                            "Ask about a specific indicator on one interval for more detail."
                        ],
                        multi=multi,
                    )
                except MarketDataError as error:
                    answer = f"I could not load the multi-timeframe data: {error}"
                    response = _response(
                        conversation_id=conversation_id,
                        answer=answer,
                        intent=parsed.intent,
                        source="none",
                        needs_clarification=True,
                    )
        elif parsed.intent in {
            "rsi", "macd", "moving_averages", "patterns", "volume", "volatility",
            "support_resistance", "trend", "evidence", "general_summary",
        }:
            if not symbol:
                answer = _clarification_answer(parsed.topic)
                response = _response(
                    conversation_id=conversation_id,
                    answer=answer,
                    intent=parsed.intent,
                    source="none",
                    needs_clarification=True,
                    follow_up_questions=["Which symbol should I analyse?"],
                )
            else:
                try:
                    report = build_single_report(
                        symbol, interval or "1d", range_ or "6mo", adapter=None
                    )
                    answer = _grounded_answer(parsed.intent, report)
                    response = _response(
                        conversation_id=conversation_id,
                        answer=answer,
                        intent=parsed.intent,
                        source=report.source,
                        follow_up_questions=[
                            "Would you like an educational explanation of one indicator?",
                            "Ask me to compare the approved timeframes.",
                        ],
                        report=report,
                    )
                except MarketDataError as error:
                    answer = f"I could not analyse that chart: {error}"
                    response = _response(
                        conversation_id=conversation_id,
                        answer=answer,
                        intent=parsed.intent,
                        source="none",
                        needs_clarification=True,
                        follow_up_questions=["Please check the symbol, interval, and range."],
                    )
        else:
            answer = _definition_answer(parsed.topic)
            response = _response(
                conversation_id=conversation_id,
                answer=answer,
                intent=parsed.intent,
                source="none",
            )

        _append_message(state, ChatMessage(role="assistant", content=answer))
        return response
