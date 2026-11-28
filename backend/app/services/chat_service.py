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
    MULTI_TIMEFRAME_INTERVALS,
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

_NEARBY_WORDS = {
    "A", "AI", "AN", "AND", "API", "ARE", "ATR", "BACK", "BASE", "BASIC",
    "BASICS", "BEARISH", "BEGINNER", "BODY", "BROKER", "BULLISH", "BUY",
    "CANDLE", "CANDLES", "CANDLESTICK", "CAN", "CHART", "CHARTING", "CLOSE",
    "CONDITIONS", "CONFLICT", "CONFLICTING", "DAILY", "DAY", "DAYS", "DEFINE",
    "DEFINITION", "DETAILS", "DIRECTION", "DO", "DOES", "EMA", "EUR", "EVIDENCE",
    "EXPLAIN", "FAQ", "FOR", "FRAME", "FRAMES", "GBP", "GIVE", "HI", "HISTORY",
    "HOURLY", "HOW", "I", "IN", "INFORMATIONAL", "IS", "IT", "ITS", "JPY",
    "LEVEL", "LEVELS", "LIMITED", "MACD", "MARKET", "ME", "MINUTE", "MINUTELY",
    "MONTH", "MONTHLY", "MULTI", "MY", "NEUTRAL", "NO", "NOW", "OF", "ON",
    "OR", "OUR", "OVER", "PAST", "PATTERN", "PATTERNS", "PLEASE", "POSITION",
    "PREDICT", "PREDICTION", "PRICE", "RANGE", "REAL", "RESISTANCE", "RSI",
    "SELL", "SHAPE", "SHAPES", "SHOW", "SIGNAL", "SIGNALS", "SMA", "SUMMARY",
    "SUMMARIZE", "SUPPORT", "TARGET", "TELL", "THAT", "THE", "THEIR", "THEM",
    "THESE", "THIS", "THOSE", "TIME", "TIMEFRAME", "TIMEFRAMES", "TODAY", "TO",
    "TRADE", "TRADING", "TREND", "UNIVERSITY", "USD", "VOLUME", "VOLATILITY",
    "WANT", "WAS", "WEEK", "WEEKLY", "WHAT", "WHEN", "WHERE", "WHY", "WIDER",
    "WITH", "WOULD", "YOU",
}

# Kept as an alias because earlier tests and callers use this name.
_NON_SYMBOL_TOKENS = _NEARBY_WORDS

_RANGE_PATTERNS = [
    (re.compile(r"\b(?:1|one)\s*(?:mo|month)\b|\b(?:last|past)\s+month\b", re.I), "1mo"),
    (re.compile(r"\b(?:3|three)\s*mo(?:nths)?\b", re.I), "3mo"),
    (re.compile(r"\b(?:6|six)\s*mo(?:nths)?\b|\bhalf year\b", re.I), "6mo"),
    (re.compile(r"\b(?:1|one)\s*(?:y|yr|year)\b|\bannual\b", re.I), "1y"),
    (re.compile(r"\b(?:2|two)\s*(?:y|yr|years)\b", re.I), "2y"),
    (re.compile(r"\b(?:5|five)\s*(?:y|yr|years)\b", re.I), "5y"),
    (
        re.compile(
            r"\b(?:5|five)\s*(?:d|days)\b|\b(?:last|past)\s+week\b",
            re.I,
        ),
        "5d",
    ),
    (re.compile(r"\b(?:1|one)\s*(?:d|day)\b|\btoday\b|\b(?:last|past)\s+day\b", re.I), "1d"),
]

_RANGE_CUE = re.compile(
    r"\b(?:over|past|last|during|within|history|historical|for\s+the)\b", re.I
)

_INTERVAL_PATTERNS = [
    (re.compile(r"\b4\s*[- ]?h(?:ours?)?\b|\b4h\b", re.I), "4h"),
    (
        re.compile(
            r"\b1\s*[- ]?h(?:ours?)?\b|\b1h\b|\bhourly\b|\b60\s*m(?:in(?:ute)?s?)?\b",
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
    r"\b(?:analyse|analyze|show|explain|compare|for|of|on|about|ticker|symbol)"
    r"\s+(?:the\s+)?([A-Za-z][A-Za-z0-9.\-]{0,19})\b",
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

_COMPARISON_PHRASE = re.compile(r"\b(?:compare|versus|vs\.?|against)\b", re.I)

_OUT_OF_SCOPE_PATTERN = re.compile(
    r"\b(?:place\s+(?:a\s+)?trade|buy|sell|open\s+a\s+position|close\s+a\s+position|"
    r"connect\s+(?:my\s+)?broker|real\s+money|live\s+trading|price\s+target|"
    r"predict\s+the\s+price|will\s+the\s+price\s+go|guarantee|portfolio|"
    r"account\s+balance)\b",
    re.I,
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

# "What is the trend?" asks about the selected chart; "What is a trend?" asks
# for an explanation. The explicit patterns preserve that distinction.
_EXPLICIT_DEFINITION_REQUEST = re.compile(
    r"\b(?:define|definition\s+of)\b"
    r"|\bwhat\s+(?:is|are)\s+(?:a|an)\b"
    r"|\bwhat\s+does\s+[\w\s-]{1,40}\s+(?:mean|stand\s+for)\b"
    r"|\bbeginner(?:-friendly)?\s+(?:explanation|guide)\b",
    re.I,
)
_CHART_SPECIFIC_WORDS = re.compile(
    r"\b(?:the|this|that|current|selected|latest|last|now|today)\b", re.I
)

_DEFINITION_TOPICS = {
    "rsi",
    "macd",
    "moving_averages",
    "patterns",
    "volume",
    "volatility",
    "trend",
    "support_resistance",
}

_FOLLOWUP_PATTERNS = [
    (
        re.compile(
            r"\b(?:in simpler (?:terms|language)|plain (?:english|language)|"
            r"last analysis|previous analysis|repeat that|explain that again|"
            r"simplify that)\b",
            re.I,
        ),
        "simplify",
    ),
    (
        re.compile(
            r"\b(?:invalidate|invalidation|prove this wrong|"
            r"what would change (?:your|the) (?:view|analysis))\b",
            re.I,
        ),
        "invalidation",
    ),
    (
        re.compile(r"\b(?:risks?|what could go wrong|dangers?)\b", re.I),
        "risks",
    ),
    (
        re.compile(
            r"\bwhy\s+(?:did|didn't|did not|has|hasn't|has not)\s+the\s+bot\b|"
            r"\bbot\s+(?:didn't|did not|has not)\b|"
            r"\bno\s+(?:opportunity|signal|trade)\b",
            re.I,
        ),
        "bot_explanation",
    ),
]

_REFERENCE_WORDS = re.compile(
    r"\b(?:it|that|this|previous|last|same|again|there|those|them|other|"
    r"why|what about)\b",
    re.I,
)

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

_TOPIC_LABELS = {
    "rsi": "RSI momentum reading",
    "macd": "MACD momentum reading",
    "moving_averages": "moving-average reading",
    "patterns": "candlestick-pattern reading",
    "volume": "volume reading",
    "volatility": "volatility reading",
    "support_resistance": "support/resistance reading",
    "trend": "trend reading",
    "evidence": "overall evidence reading",
    "general_summary": "overall chart reading",
    "invalidation": "analysis-invalidation review",
    "risks": "risk review",
    "bot_explanation": "paper-bot explanation",
    "simplify": "simplified explanation",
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
    intervals: list[str] = field(default_factory=list)
    multi_timeframe: bool = False
    refers_to_previous: bool = False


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
        if candidate.upper() in _NEARBY_WORDS:
            continue
        try:
            return normalize_symbol(candidate)
        except MarketDataError:
            continue

    for token in re.findall(r"\b[A-Z][A-Z0-9.\-]{0,19}\b", text.upper()):
        if len(token) < 2 or len(token) > 6 or token in _NEARBY_WORDS:
            continue
        try:
            return normalize_symbol(token)
        except MarketDataError:
            continue
    return None


def _find_range_match(text: str) -> tuple[str, int, int] | None:
    """Find a range only when the wording actually asks for a history window."""
    for pattern, value in _RANGE_PATTERNS:
        for match in pattern.finditer(text):
            before = text[max(0, match.start() - 36):match.start()]
            phrase = match.group(0)
            if _RANGE_CUE.search(before) or re.search(
                r"\b(?:today|last|past)\b", phrase, re.I
            ):
                return value, match.start(), match.end()
    return None


def _extract_range(text: str) -> str | None:
    found = _find_range_match(text)
    return found[0] if found else None


def _extract_intervals(text: str) -> list[str]:
    found = {
        value
        for pattern, value in _INTERVAL_PATTERNS
        if pattern.search(text)
    }
    return [value for value in MULTI_TIMEFRAME_INTERVALS if value in found] or [
        value for _, value in _INTERVAL_PATTERNS if value in found
    ]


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


def parse_query(
    message: str, *, has_explicit_context: bool = False
) -> ParsedQuery:
    """Parse intent and context locally; validation of explicit context happens later.

    ``has_explicit_context`` tells the parser that the caller supplied a chart
    selection, so an otherwise general question such as "Explain RSI" should be
    answered against that chart.
    """
    lower = message.lower()
    range_match = _find_range_match(lower)
    range_value = range_match[0] if range_match else None
    masked = lower
    if range_match:
        _value, start, end = range_match
        masked = lower[:start] + " " + lower[end:]

    intervals = _extract_intervals(masked)
    comparison_requested = bool(_COMPARISON_PHRASE.search(lower))
    multi = (
        any(phrase in lower for phrase in _MULTI_PHRASES)
        or len(intervals) >= 2
        or (comparison_requested and len(intervals) == 1)
    )
    interval_value = None if multi else (intervals[0] if intervals else None)
    symbol = _extract_symbol(message)
    refers_to_previous = bool(_REFERENCE_WORDS.search(lower))

    if _OUT_OF_SCOPE_PATTERN.search(lower):
        return ParsedQuery(
            intent="out_of_scope",
            symbol=symbol,
            interval=interval_value,
            range=range_value,
            intervals=intervals,
            multi_timeframe=multi,
            refers_to_previous=refers_to_previous,
        )

    followup_intent = None
    for pattern, intent in _FOLLOWUP_PATTERNS:
        if pattern.search(lower):
            followup_intent = intent
            break

    topic = _detect_topic(lower)
    wants_definition = any(phrase in lower for phrase in _DEFINITION_PHRASES)
    explicit_definition = bool(_EXPLICIT_DEFINITION_REQUEST.search(lower))
    general_definition = (
        wants_definition
        and not has_explicit_context
        and symbol is None
        and not _CHART_SPECIFIC_WORDS.search(lower)
    )

    if followup_intent:
        intent = followup_intent
        topic = topic or followup_intent
    elif multi:
        intent = "multi_timeframe"
    elif topic in _DEFINITION_TOPICS and (explicit_definition or general_definition):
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
        intervals=intervals,
        multi_timeframe=multi,
        refers_to_previous=refers_to_previous,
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
        "chart', 'Show candlestick patterns for MSFT', 'Compare timeframes for AAPL', "
        "'Why did the bot not identify an opportunity?', or 'Explain the last analysis in "
        "simpler language'. I use the existing analysis rules, label live versus demo data, "
        "and never place trades. " + EDUCATIONAL_DISCLAIMER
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


def _simplify_answer(previous_answer: str | None) -> str:
    if not previous_answer:
        return (
            "I do not have a previous answer to simplify in this conversation yet. "
            "Ask me to analyse a chart first. " + EDUCATIONAL_DISCLAIMER
        )
    shortened = previous_answer[:650]
    if len(previous_answer) > len(shortened):
        shortened = shortened.rsplit(" ", 1)[0] + "…"
    return (
        "In simpler terms, the earlier answer said: "
        + shortened
        + " The main point is that these are observations from past candles, not a guaranteed "
        "future price. " + EDUCATIONAL_DISCLAIMER
    )


def _topic_grounding(intent: str, report) -> str:
    source_fields = {
        "rsi": {"rsi.latest"},
        "macd": {"macd.histogram", "macd.macd", "macd.signal"},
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
    details = []
    for item in matches[:3]:
        detail = item.detail.strip()
        if item.label and not detail.lower().startswith(item.label.lower()):
            detail = f"{item.label}: {detail}"
        details.append(detail)
    if intent in _DEFINITIONS:
        return _DEFINITIONS[intent] + " Latest readings: " + " ".join(details)
    return " ".join(details)


def _monitor_next(intent: str, report) -> str:
    notes = " ".join(report.data_notes or []).lower()
    if report.source != "live":
        return (
            "What to monitor next: this answer uses labelled demo data, so watch for a "
            "verified live source before treating the readings as market evidence."
        )
    if "conflicting" in notes or "conflicting" in str(report.uncertainty).lower():
        return (
            "What to monitor next: wait for the next completed candle and see whether the "
            "conflicting readings resolve in one direction."
        )
    if "incomplete" in notes or "partial" in notes:
        return (
            "What to monitor next: wait for fully completed candles before relying on the "
            "current reading."
        )
    return (
        f"What to monitor next: watch the same {_TOPIC_LABELS.get(intent, 'chart')} on the next "
        "completed candle and check whether the evidence still agrees."
    )


def _grounded_answer(intent: str, report) -> str:
    topic_text = _topic_grounding(intent, report)
    label = _TOPIC_LABELS.get(intent, "chart reading")
    short = (
        f"Short answer: for {report.symbol} on {report.interval} candles over {report.range}, "
        f"the {label} is {report.source_label.rstrip('.')}."
    )
    chart_text = f"What the chart shows: {topic_text}" if topic_text else ""
    evidence_text = f"Supporting and conflicting evidence: {summarize_evidence(report.evidence)}"
    quality_text = (
        f"Important uncertainties: Uncertainty: {report.uncertainty}. "
        f"Data quality: {report.data_quality}. " + "; ".join(report.data_notes) + "."
    )
    educational = ""
    if intent in _DEFINITIONS:
        educational = f"Educational note: {_DEFINITIONS[intent]}"
    monitor = _monitor_next(intent, report)
    return " ".join(
        part for part in (
            short, chart_text, evidence_text, quality_text, educational, monitor,
            report.disclaimer,
        ) if part
    )


def _invalidation_answer(report) -> str:
    evidence = summarize_evidence(report.evidence)
    return (
        "Short answer: I cannot say what will happen next, but I can tell you what would weaken "
        f"this reading. Current uncertainty is {report.uncertainty} and data quality is "
        f"{report.data_quality}. The reading would be less reliable if newer completed candles "
        "show conflicting evidence, if the chart source changes or the provider fails, or if "
        "the newest candle was incomplete. What the chart shows: " + evidence + " "
        + _monitor_next("invalidation", report) + " " + report.disclaimer
    )


def _risks_answer(report) -> str:
    notes = " ".join(report.data_notes or [])
    return (
        "Short answer: the main risks are data quality, uncertainty, and interpretation. "
        f"For {report.symbol} on {report.interval}, uncertainty is {report.uncertainty} and data "
        f"quality is {report.data_quality}. Additional notes: {notes or 'none reported'}. "
        "Indicators describe past candles; they can disagree and can stay extreme longer than "
        "expected. Educational analysis is not a prediction or financial advice. "
        + _monitor_next("risks", report) + " " + report.disclaimer
    )


def _bot_explanation_answer(report) -> str:
    evidence = summarize_evidence(report.evidence)
    return (
        "Short answer: I cannot read live bot status through chat, but I can explain why the "
        "paper bot may skip a setup. It requires completed candles and at least 30 valid bars, "
        "pauses when evidence conflicts, when a bearish pattern is among the newest patterns, "
        "when volatility is high, or when market data is demo/unavailable. It also stops opening "
        "new positions after its configured virtual loss limit and requires a manual restart. "
        "What the chart shows: " + evidence + " "
        f"Current uncertainty is {report.uncertainty}. Chat never places orders. "
        + report.disclaimer
    )


def _multi_answer(report) -> str:
    lean_text = "; ".join(
        f"{item.interval}: {item.lean.replace('_', ' ')}"
        for item in report.timeframe_reports
    )
    agreement = report.agreement.replace("_", " ")
    return (
        f"Short answer: for {report.symbol}, the compared intervals are "
        f"{', '.join(report.intervals)} and overall agreement is {agreement}. "
        f"What the chart shows: {report.summary} Interval leans: {lean_text}. "
        "Supporting and conflicting evidence: each interval keeps its own evidence and source "
        "label; values from different timeframes are not directly comparable. "
        "Important uncertainties: uncertainty is reported separately on each interval. "
        "Educational note: multi-timeframe analysis checks whether independent interval "
        "readings lean in the same direction; it does not forecast price. "
        "What to monitor next: watch the next completed candle on each compared interval and "
        "see whether agreement improves or weakens. " + report.disclaimer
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
    resolved_symbol: str | None = None,
    resolved_interval: str | None = None,
    resolved_range: str | None = None,
    context_inferred: bool = False,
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
        resolved_symbol=resolved_symbol,
        resolved_interval=resolved_interval,
        resolved_range=resolved_range,
        context_inferred=context_inferred,
        disclaimer=EDUCATIONAL_DISCLAIMER,
    )


def _finish(response: ChatResponse) -> ChatResponse:
    """Persist the assistant turn without holding the lock during analysis."""
    with _LOCK:
        state = _CONVERSATIONS.get(response.conversation_id)
        if state is not None:
            _append_message(state, ChatMessage(role="assistant", content=response.answer))
    return response


def handle_chat(request: ChatRequest) -> ChatResponse:
    """Handle one chat turn using only in-memory conversation state."""
    conversation_id = (request.conversation_id or "").strip() or str(uuid.uuid4())
    parsed = parse_query(
        request.message, has_explicit_context=bool(request.symbol)
    )

    with _LOCK:
        state = _CONVERSATIONS.get(conversation_id)
        if state is None:
            if len(_CONVERSATIONS) >= MAX_CONVERSATIONS:
                _CONVERSATIONS.pop(next(iter(_CONVERSATIONS)))
            state = ConversationState()
        else:
            # Touch the conversation so eviction is least-recently-used.
            _CONVERSATIONS.pop(conversation_id, None)
        _CONVERSATIONS[conversation_id] = state

        previous_assistant = next(
            (
                message.content
                for message in reversed(state.messages)
                if message.role == "assistant"
            ),
            None,
        )
        _append_message(state, ChatMessage(role="user", content=request.message))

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
            return _finish(
                _response(
                    conversation_id=conversation_id,
                    answer=answer,
                    intent=parsed.intent,
                    source="none",
                    needs_clarification=True,
                    follow_up_questions=["Which symbol and timeframe should I use?"],
                    resolved_symbol=symbol_value,
                    resolved_interval=interval_value,
                    resolved_range=range_value,
                )
            )

        if symbol:
            state.symbol = symbol
        if interval:
            state.interval = interval
        if range_:
            state.range = range_

        inferred = bool(symbol and not request.symbol and parsed.symbol is None)
        base = dict(
            conversation_id=conversation_id,
            resolved_symbol=symbol,
            resolved_interval=interval,
            resolved_range=range_,
            context_inferred=inferred,
        )

    if parsed.intent == "out_of_scope":
        return _finish(_response(**base, answer=_out_of_scope_answer(), intent=parsed.intent, source="none"))

    if parsed.intent == "help":
        return _finish(_response(**base, answer=_help_answer(), intent=parsed.intent, source="none"))

    if parsed.intent == "definition":
        return _finish(
            _response(
                **base,
                answer=_definition_answer(parsed.topic),
                intent=parsed.intent,
                source="none",
            )
        )

    if parsed.intent == "simplify":
        return _finish(
            _response(
                **base,
                answer=_simplify_answer(previous_assistant),
                intent=parsed.intent,
                source="none",
                follow_up_questions=["Ask for a grounded indicator explanation on this chart."],
            )
        )

    if parsed.intent == "multi_timeframe" or parsed.multi_timeframe:
        if not symbol:
            return _finish(
                _response(
                    **base,
                    answer=_clarification_answer("multi-timeframe"),
                    intent="multi_timeframe",
                    source="none",
                    needs_clarification=True,
                    follow_up_questions=["Which symbol should I compare across timeframes?"],
                )
            )
        selected = [item for item in parsed.intervals if item in MULTI_TIMEFRAME_INTERVALS]
        if parsed.intervals and not selected:
            return _finish(
                _response(
                    **base,
                    answer=(
                        "I can only compare the approved timeframes: "
                        + ", ".join(MULTI_TIMEFRAME_INTERVALS)
                        + ". Please choose from those."
                    ),
                    intent="multi_timeframe",
                    source="none",
                    needs_clarification=True,
                    follow_up_questions=["Compare the 1h, 4h, 1d, and 1wk charts."],
                )
            )
        if parsed.refers_to_previous and interval and interval not in selected and len(selected) == 1:
            selected = [interval, *selected]
        selected = [item for item in MULTI_TIMEFRAME_INTERVALS if item in selected] or None
        try:
            multi = build_multi_timeframe_report(
                symbol, range_ or "6mo", intervals=selected, adapter=None
            )
            return _finish(
                _response(
                    **base,
                    answer=_multi_answer(multi),
                    intent="multi_timeframe",
                    source=multi.source,
                    follow_up_questions=[
                        "Ask about a specific indicator on one interval for more detail.",
                        "What would invalidate this multi-timeframe view?",
                    ],
                    multi=multi,
                )
            )
        except MarketDataError as error:
            answer = f"I could not load the multi-timeframe data: {error}"
        except Exception:
            answer = (
                "I could not complete that multi-timeframe comparison right now because the "
                "analysis service returned an unusable result. Please try again or ask about "
                "one interval."
            )
        return _finish(
            _response(
                **base,
                answer=answer,
                intent="multi_timeframe",
                source="none",
                needs_clarification=True,
                follow_up_questions=["Which approved timeframes should I compare?"],
            )
        )

    grounded_intents = {
        "rsi", "macd", "moving_averages", "patterns", "volume", "volatility",
        "support_resistance", "trend", "evidence", "general_summary",
        "invalidation", "risks", "bot_explanation",
    }
    if parsed.intent in grounded_intents:
        if not symbol:
            return _finish(
                _response(
                    **base,
                    answer=_clarification_answer(parsed.topic),
                    intent=parsed.intent,
                    source="none",
                    needs_clarification=True,
                    follow_up_questions=["Which symbol should I analyse?"],
                )
            )
        try:
            report = build_single_report(
                symbol, interval or "1d", range_ or "6mo", adapter=None
            )
            if parsed.intent == "invalidation":
                answer = _invalidation_answer(report)
            elif parsed.intent == "risks":
                answer = _risks_answer(report)
            elif parsed.intent == "bot_explanation":
                answer = _bot_explanation_answer(report)
            else:
                answer = _grounded_answer(parsed.intent, report)
            return _finish(
                _response(
                    **base,
                    answer=answer,
                    intent=parsed.intent,
                    source=report.source,
                    follow_up_questions=[
                        "Explain that in simpler language.",
                        "What would invalidate this analysis?",
                        "Compare it with the 4-hour timeframe.",
                    ],
                    report=report,
                )
            )
        except MarketDataError as error:
            answer = f"I could not analyse that chart: {error}"
        except Exception:
            answer = (
                "I could not complete that chart analysis right now because the analysis "
                "service returned an unusable result. No prediction was made."
            )
        return _finish(
            _response(
                **base,
                answer=answer,
                intent=parsed.intent,
                source="none",
                needs_clarification=True,
                follow_up_questions=["Please check the symbol, interval, and range."],
            )
        )

    return _finish(
        _response(
            **base,
            answer=_definition_answer(parsed.topic),
            intent=parsed.intent,
            source="none",
        )
    )
