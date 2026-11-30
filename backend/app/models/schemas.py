"""API schemas shared by all endpoints.

All responses include an explicit educational disclaimer where interpretation is involved.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

EDUCATIONAL_DISCLAIMER = (
    "Educational analysis of historical data only. Not financial advice and not a "
    "prediction: signals are observations, not guaranteed predictions. No real trades "
    "are executed."
)


class Candle(BaseModel):
    time: str
    open: float
    high: float
    low: float
    close: float
    volume: float


class MarketDataResponse(BaseModel):
    symbol: str
    interval: str
    range: str
    source: Literal["live", "demo"]
    provider: str = "Yahoo Finance"
    candles: list[Candle]
    note: str
    provider_status: Literal["ok", "fallback"] = "ok"
    provider_error: str | None = None
    latest_candle_complete: bool | None = None
    fetched_at: str | None = None
    freshness_seconds: float | None = None
    data_mode: str = "historical_snapshot"
    connection_type: str = "public_https"


class SeriesPoint(BaseModel):
    time: str
    value: float | None = None


class MacdData(BaseModel):
    macd: list[SeriesPoint]
    signal: list[SeriesPoint]
    histogram: list[SeriesPoint]


class SupportResistanceData(BaseModel):
    supports: list[float]
    resistances: list[float]
    method: str


class TrendData(BaseModel):
    direction: Literal["uptrend", "downtrend", "sideways"]
    detail: str


class PatternDetection(BaseModel):
    name: str
    time: str
    direction: Literal["bullish", "bearish", "neutral"]
    explanation: str
    strength: str | None = None
    rule: str


class PatternAnalysisData(BaseModel):
    patterns: list[PatternDetection]
    count: int
    method: str
    disclaimer: str


class VolumeAnalysisData(BaseModel):
    observation: Literal[
        "unusually_high",
        "above_average",
        "normal",
        "below_average",
        "unusually_low",
        "unavailable",
    ]
    volume_ma: float | None = None
    relative_volume: float | None = None
    trend: str
    price_relation: str
    method: str
    detail: str


class VolatilityData(BaseModel):
    interval: str
    annualization_periods: int | None = None
    classification: Literal["low", "moderate", "high", "insufficient"]
    atr: float | None = None
    atr_percent: float | None = None
    historical_volatility: float | None = None
    method: str
    detail: str


class AnalysisResponse(BaseModel):
    symbol: str
    interval: str
    range: str
    source: Literal["live", "demo"]
    provider: str = "Yahoo Finance"
    moving_averages: dict[str, list[SeriesPoint]]
    rsi: list[SeriesPoint]
    macd: MacdData
    support_resistance: SupportResistanceData
    trend: TrendData
    patterns: PatternAnalysisData
    volume: VolumeAnalysisData
    volatility: VolatilityData
    volume_ma: list[SeriesPoint]
    relative_volume: list[SeriesPoint]
    atr: list[SeriesPoint]
    historical_volatility: list[SeriesPoint]
    explanations: dict[str, str]
    summary: str
    disclaimer: str = Field(default=EDUCATIONAL_DISCLAIMER)
    provider_status: Literal["ok", "fallback"] = "ok"
    provider_error: str | None = None
    latest_candle_complete: bool | None = None
    fetched_at: str | None = None
    freshness_seconds: float | None = None
    data_mode: str = "historical_snapshot"
    connection_type: str = "public_https"


ChatRole = Literal["user", "assistant"]
EvidenceCategory = Literal[
    "bullish", "bearish", "neutral", "conflicting", "informational"
]
UncertaintyLevel = Literal["low", "moderate", "high"]
DataQualityLabel = Literal["complete", "limited", "unavailable"]
DataSourceLabel = Literal["live", "demo", "none"]
AgreementLabel = Literal[
    "bullish_leaning", "bearish_leaning", "mixed", "neutral_or_insufficient"
]


class ChatMessage(BaseModel):
    role: ChatRole
    content: str = Field(min_length=1, max_length=4000)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=1000)
    symbol: str | None = Field(default=None, max_length=20)
    interval: str | None = Field(default=None, max_length=10)
    range: str | None = Field(default=None, max_length=10)
    conversation_id: str | None = Field(default=None, max_length=64)


class EvidenceItem(BaseModel):
    category: EvidenceCategory
    label: str
    detail: str
    source_field: str
    interval: str | None = None


class StructuredAnalysisReport(BaseModel):
    symbol: str
    interval: str
    range: str
    source: Literal["live", "demo"]
    source_label: str
    provider: str = "Yahoo Finance"
    evidence: list[EvidenceItem]
    uncertainty: UncertaintyLevel
    data_quality: DataQualityLabel
    data_notes: list[str]
    provider_status: Literal["ok", "fallback"] = "ok"
    provider_error: str | None = None
    fetched_at: str | None = None
    freshness_seconds: float | None = None
    data_mode: str = "historical_snapshot"
    connection_type: str = "public_https"
    latest_candle_complete: bool | None = None
    disclaimer: str = Field(default=EDUCATIONAL_DISCLAIMER)


class TimeframeReport(BaseModel):
    interval: str
    report: StructuredAnalysisReport
    lean: Literal["bullish", "bearish", "neutral", "mixed"]


class MultiTimeframeReport(BaseModel):
    symbol: str
    range: str
    source: Literal["live", "demo"]
    provider: str = "Yahoo Finance"
    intervals: list[str]
    timeframe_reports: list[TimeframeReport]
    agreement: AgreementLabel
    summary: str
    disclaimer: str = Field(default=EDUCATIONAL_DISCLAIMER)


class ChatResponse(BaseModel):
    conversation_id: str
    answer: str
    intent: str
    source: DataSourceLabel
    provider: str | None = None
    needs_clarification: bool = False
    follow_up_questions: list[str] = Field(default_factory=list)
    report: StructuredAnalysisReport | None = None
    multi_timeframe: MultiTimeframeReport | None = None
    resolved_symbol: str | None = None
    resolved_interval: str | None = None
    resolved_range: str | None = None
    context_inferred: bool = False
    disclaimer: str = Field(default=EDUCATIONAL_DISCLAIMER)


class DerivIntegrationStatus(BaseModel):
    """Live status of the read-only Deriv public market-data integration."""

    provider: str
    status: Literal["not_tested", "connected", "unavailable"]
    detail: str
    last_success_at: str | None = None
    last_error: str | None = None
    last_symbol: str | None = None
    last_candle_count: int = 0
    success_count: int = 0
    authentication_required: bool = False
    markets: list[str] = Field(default_factory=list)
    timeframes: list[str] = Field(default_factory=list)
    max_candles: int = 0
    rate_limit_note: str = ""
    live_stream: dict[str, Any] = Field(default_factory=dict)
    documentation: str = ""


ProviderCapability = Literal[
    "historical_candles",
    "live_ticks",
    "account_info",
    "demo_account_documented",
    "order_placement",
]


class ProviderCapabilities(BaseModel):
    historical_candles: bool = False
    live_ticks: bool = False
    account_info: bool = False
    demo_account_documented: bool = False
    order_placement: bool = False


class ProviderDescriptor(BaseModel):
    """Static, documented provider metadata exposed to the Connections page."""

    id: str
    name: str
    logo: str = ""
    readiness: str
    role: str = "external"
    visible: bool = True
    connection_type: str
    capabilities: ProviderCapabilities
    markets: list[str] = Field(default_factory=list)
    timeframes: list[str] = Field(default_factory=list)
    instruments: list[str] = Field(default_factory=list)
    credentials: str
    cost: str
    documentation: str
    note: str


class ProviderStatusResponse(BaseModel):
    """Current connection state for one provider. Never assumes success."""

    provider_id: str
    provider: str
    status: Literal[
        "connected", "not_tested", "requires_credentials", "planned", "unavailable"
    ]
    detail: str
    readiness: str
    role: str = "external"
    visible: bool = True
    connection_type: str
    implemented: bool
    capabilities: ProviderCapabilities
    last_success_at: str | None = None
    last_error: str | None = None
    last_symbol: str | None = None
    last_candle_count: int = 0
    success_count: int = 0
    data_freshness_seconds: float | None = None
    markets: list[str] = Field(default_factory=list)
    timeframes: list[str] = Field(default_factory=list)
    instruments: list[str] = Field(default_factory=list)
    rate_limit_note: str = ""
    streaming: dict[str, Any] = Field(default_factory=dict)
    documentation: str = ""
    credentials: str = ""
    cost: str = ""


class ProviderDirectoryResponse(BaseModel):
    providers: list[ProviderDescriptor] = Field(default_factory=list)
    statuses: list[ProviderStatusResponse] = Field(default_factory=list)


PAPER_DISCLAIMER = (
    "Paper trading uses virtual funds only. Orders are simulated locally and are "
    "never sent to a broker or exchange. Results do not predict real outcomes."
)


class PaperTradeRequest(BaseModel):
    symbol: str = Field(default="AAPL", max_length=20)
    side: Literal["buy", "sell"]
    quantity: float = Field(gt=0, le=1_000_000)
    price: float | None = Field(default=None, gt=0)


class PaperPosition(BaseModel):
    symbol: str
    quantity: float
    average_entry_price: float
    last_price: float
    unrealized_pnl: float


class PaperTradeRecord(BaseModel):
    id: int
    symbol: str
    side: Literal["buy", "sell"]
    quantity: float
    price: float
    time: str
    realized_pnl: float | None = None


class PaperAccountResponse(BaseModel):
    starting_balance: float
    cash: float
    positions: list[PaperPosition]
    trades: list[PaperTradeRecord]
    total_equity: float
    total_realized_pnl: float
    last_price_source: Literal["live", "demo"]
    updated_at: str | None = None
    risk_notes: list[str]
    disclaimer: str = Field(default=PAPER_DISCLAIMER)


BotStatus = Literal["Stopped", "Starting", "Running", "Paused", "Risk Limit Reached"]
BotStopPolicy = Literal["close_positions", "keep_positions"]
BotActivityType = Literal[
    "start", "stop", "analysis", "entry", "exit", "rejection", "risk", "settings",
    "error", "source"
]
BotDataSource = Literal["live", "demo", "none"]
BotProviderStatus = Literal["ok", "fallback", "unavailable", "none"]
BotLossLimit = Literal[1.0, 1.25, 1.5]


class BotSettings(BaseModel):
    max_session_loss: BotLossLimit = 1.5
    stop_policy: BotStopPolicy = "close_positions"


class BotSettingsRequest(BaseModel):
    # Optional fields allow partial updates; omitted settings keep their saved values.
    max_session_loss: BotLossLimit | None = None
    stop_policy: BotStopPolicy | None = None


class BotStartRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=20)
    interval: str = Field(default="1d", max_length=10)
    range: str = Field(default="6mo", max_length=10)
    max_session_loss: BotLossLimit | None = None
    stop_policy: BotStopPolicy | None = None


class BotActivity(BaseModel):
    id: int
    time: str
    type: BotActivityType
    message: str
    symbol: str | None = None
    interval: str | None = None
    candle_time: str | None = None
    source: BotDataSource = "none"
    provider_status: BotProviderStatus | None = None
    provider_error: str | None = None
    reasons: list[str] = Field(default_factory=list)


class BotTradeRecord(BaseModel):
    id: int
    time: str
    symbol: str
    side: Literal["buy", "sell"]
    quantity: float
    price: float
    realized_pnl: float | None = None
    explanation: str
    candle_time: str | None = None


class BotSessionRecord(BaseModel):
    id: str
    status: BotStatus
    symbol: str
    interval: str
    range: str
    source: BotDataSource
    started_at: str
    stopped_at: str | None = None
    starting_balance: float
    starting_equity: float
    current_cash: float | None = None
    current_equity: float | None = None
    session_pnl: float | None = None
    realized_pnl: float | None = None
    unrealized_pnl: float | None = None
    max_session_loss: float
    stop_policy: BotStopPolicy
    stop_reason: str | None = None
    entries: int
    exits: int
    rejections: int
    last_price: float | None = None
    last_candle_time: str | None = None
    provider_status: BotProviderStatus = "none"
    provider_error: str | None = None
    last_source_change: str | None = None
    latest_candle_complete: bool | None = None


class BotStatusResponse(BaseModel):
    status: BotStatus
    settings: BotSettings
    session: BotSessionRecord | None = None
    account: PaperAccountResponse
    current_symbol: str | None = None
    current_interval: str | None = None
    current_range: str | None = None
    starting_balance: float | None = None
    current_equity: float
    session_pnl: float | None = None
    realized_pnl: float | None = None
    unrealized_pnl: float | None = None
    account_pnl: float | None = None
    account_realized_pnl: float | None = None
    account_unrealized_pnl: float | None = None
    open_positions: list[PaperPosition] = Field(default_factory=list)
    completed_trades: list[BotTradeRecord] = Field(default_factory=list)
    activity: list[BotActivity] = Field(default_factory=list)
    stop_reason: str | None = None
    data_source: BotDataSource = "none"
    provider_status: BotProviderStatus = "none"
    provider_error: str | None = None
    last_source_change: str | None = None
    latest_candle_complete: bool | None = None
    risk_notes: list[str] = Field(default_factory=list)
    disclaimer: str = Field(default=EDUCATIONAL_DISCLAIMER)


class BotHistoryResponse(BaseModel):
    sessions: list[BotSessionRecord]
    activity: list[BotActivity]
    count: int
    disclaimer: str = Field(default=EDUCATIONAL_DISCLAIMER)
