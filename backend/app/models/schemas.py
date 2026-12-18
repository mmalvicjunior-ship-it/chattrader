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
    data_stale: bool = False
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
    data_stale: bool = False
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


class ChatMarketContext(BaseModel):
    provider_id: str = Field(default="deriv", max_length=32)
    symbol: str = Field(min_length=1, max_length=20)
    interval: str | None = Field(default=None, max_length=10)
    range: str | None = Field(default=None, max_length=10)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=1000)
    symbol: str | None = Field(default=None, max_length=20)
    interval: str | None = Field(default=None, max_length=10)
    range: str | None = Field(default=None, max_length=10)
    conversation_id: str | None = Field(default=None, max_length=64)
    markets: list[ChatMarketContext] | None = Field(default=None, max_length=6)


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
    data_stale: bool = False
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
    market_comparison: MarketComparisonResponse | None = None
    resolved_symbol: str | None = None
    resolved_interval: str | None = None
    resolved_range: str | None = None
    context_inferred: bool = False
    disclaimer: str = Field(default=EDUCATIONAL_DISCLAIMER)


class DerivIntegrationStatus(BaseModel):
    """Live status of the read-only Deriv public market-data integration."""

    provider: str
    status: Literal["not_tested", "connected", "stale", "unavailable"]
    detail: str
    last_success_at: str | None = None
    last_error: str | None = None
    last_error_at: str | None = None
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
    implemented: bool = True
    connection_type: str
    capabilities: ProviderCapabilities
    markets: list[str] = Field(default_factory=list)
    timeframes: list[str] = Field(default_factory=list)
    instruments: list[str] = Field(default_factory=list)
    default_symbol: str | None = None
    default_native_symbol: str | None = None
    supported_symbols: dict[str, str] = Field(default_factory=dict)
    asset_classes: dict[str, str] = Field(default_factory=dict)
    live_intervals: list[str] = Field(default_factory=list)
    default_interval: str | None = None
    credentials: str
    cost: str
    documentation: str
    note: str


class ProviderStatusResponse(BaseModel):
    """Current connection state for one provider. Never assumes success."""

    provider_id: str
    provider: str
    status: Literal[
        "connected",
        "not_tested",
        "stale",
        "requires_credentials",
        "planned",
        "unavailable",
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
    last_error_at: str | None = None
    last_symbol: str | None = None
    last_candle_count: int = 0
    success_count: int = 0
    data_freshness_seconds: float | None = None
    markets: list[str] = Field(default_factory=list)
    timeframes: list[str] = Field(default_factory=list)
    instruments: list[str] = Field(default_factory=list)
    default_symbol: str | None = None
    default_native_symbol: str | None = None
    supported_symbols: dict[str, str] = Field(default_factory=dict)
    asset_classes: dict[str, str] = Field(default_factory=dict)
    live_intervals: list[str] = Field(default_factory=list)
    default_interval: str | None = None
    rate_limit_note: str = ""
    streaming: dict[str, Any] = Field(default_factory=dict)
    documentation: str = ""
    credentials: str = ""
    cost: str = ""


class ProviderDirectoryResponse(BaseModel):
    providers: list[ProviderDescriptor] = Field(default_factory=list)
    statuses: list[ProviderStatusResponse] = Field(default_factory=list)


class ProviderAccountCapability(BaseModel):
    """Whether an existing provider account can genuinely be recognized."""

    provider_id: str
    name: str
    account_connection_supported: bool
    auth_method: str
    detail: str
    secret_fields: list[str] = Field(default_factory=list)
    capabilities: dict[str, bool] = Field(default_factory=dict)


class ProviderAccountConnection(BaseModel):
    """One masked, per-user account recognition. Never carries secrets."""

    id: int
    provider_id: str
    masked_identifier: str
    display_name: str
    account_type: str = "unknown"
    currency: str | None = None
    is_active: bool = False
    created_at: str | None = None
    updated_at: str | None = None
    last_verified_at: str | None = None


class ProviderAccountConnectionsResponse(BaseModel):
    connections: list[ProviderAccountConnection] = Field(default_factory=list)
    capabilities: list[ProviderAccountCapability] = Field(default_factory=list)
    note: str = (
        "Existing-account recognition only (read-only/paper trading). No "
        "balance, order, deposit or withdrawal data is read or returned, "
        "and no provider secret is ever stored or echoed."
    )


class ProviderAccountConnectResponse(BaseModel):
    connection: ProviderAccountConnection
    detail: str = ""
    symbols: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Connect Your Market Platform onboarding (per-user, read-only market data)
# ---------------------------------------------------------------------------

OnboardingOverallStatus = Literal["pending", "skipped", "completed"]
OnboardingPlatformState = Literal[
    "connected",
    "not_connected",
    "requires_configuration",
    "not_supported_yet",
]
OnboardingMarketDataState = Literal["available", "unavailable"]


class OnboardingPlatformStatus(BaseModel):
    """Honest onboarding view of one platform. Never assumes success."""

    provider_id: str
    name: str
    connection_type: str
    onboarding_state: OnboardingPlatformState
    market_data_state: OnboardingMarketDataState
    provider_status: str
    detail: str
    capabilities: ProviderCapabilities
    historical_only: bool = False
    account_connection_supported: bool = False
    last_success_at: str | None = None
    last_error: str | None = None


class OnboardingStatusResponse(BaseModel):
    """The signed-in user's saved onboarding choice plus platform states."""

    status: OnboardingOverallStatus = "pending"
    selected_provider_id: str | None = None
    connected_provider_id: str | None = None
    connected_at: str | None = None
    skipped_at: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    platforms: list[OnboardingPlatformStatus] = Field(default_factory=list)
    note: str = (
        "Read-only market-data onboarding only. No broker password is ever "
        "requested or stored, no real-money order can be placed, and paper "
        "trading stays simulated. A platform is shown as connected only "
        "after its real read-only check succeeded for this account."
    )


class OnboardingProviderRequest(BaseModel):
    provider_id: str = Field(min_length=1, max_length=32)


class OnboardingConnectResponse(BaseModel):
    """Result of one onboarding verification attempt (never fakes success)."""

    connected: bool
    detail: str = ""
    platform: OnboardingPlatformStatus
    onboarding: OnboardingStatusResponse


class PaymentOptionStatus(BaseModel):
    """Credential-free availability/configuration state for one option."""

    id: str
    label: str
    availability: str
    configuration_status: str
    sandbox_enabled: bool
    sandbox_adapter: str
    provider_client_ready: bool
    live_processing_enabled: bool
    display_label: str
    note: str


class PaymentProfileAccount(BaseModel):
    """The signed-in customer's own identity, taken from the session only."""

    id: int
    email: str


class CustomerPaymentProfileResponse(BaseModel):
    """A customer's own profile, options and payment ledger rows only."""

    account: PaymentProfileAccount
    payment_options: list[PaymentOptionStatus]
    payment_history: list[dict[str, Any]]
    history_count: int
    note: str


class OwnerPaymentProfileRequest(BaseModel):
    """Owner-only EcoCash number update. No credential-shaped field exists."""

    model_config = {"extra": "forbid"}

    ecocash_phone_number: str | None = Field(default=None, max_length=64)


class OwnerPaymentProfileResponse(BaseModel):
    """Owner-only masked merchant profile plus card network readiness."""

    ecocash_number_masked: str | None
    has_ecocash_number: bool
    payment_options: list[PaymentOptionStatus]
    created_at: str | None
    updated_at: str | None
    note: str


class MarketCatalogItem(BaseModel):
    """One registered, curated instrument from one implemented provider."""

    provider_id: str
    provider: str
    symbol: str
    native_symbol: str
    asset_class: str
    role: str
    connection_type: str
    historical_candles: bool
    live_ticks: bool
    live_intervals: list[str] = Field(default_factory=list)
    timeframes: list[str] = Field(default_factory=list)
    default_interval: str | None = None
    is_default: bool = False
    note: str = ""


class MarketCatalogResponse(BaseModel):
    markets: list[MarketCatalogItem] = Field(default_factory=list)
    asset_classes: list[str] = Field(default_factory=list)
    provider_count: int = 0
    note: str = ""


class MarketExplorerRequest(BaseModel):
    asset_class: str | None = Field(default=None, max_length=40)
    provider_id: str | None = Field(default=None, max_length=32)
    search: str | None = Field(default=None, max_length=40)
    interval: str | None = Field(default=None, max_length=10)
    range: str = Field(default="1mo", max_length=10)
    limit: int = Field(default=24, ge=1, le=48)


class MarketExplorerItem(BaseModel):
    provider_id: str
    provider: str
    symbol: str
    native_symbol: str
    asset_class: str
    interval: str
    range: str
    candle_time: str | None = None
    close: float | None = None
    change: float | None = None
    change_percent: float | None = None
    source: str
    provider_status: str
    data_mode: str
    fetched_at: str | None = None
    freshness_seconds: float | None = None
    latest_candle_complete: bool | None = None
    live_ticks: bool = False
    note: str = ""
    error: str | None = None


class MarketExplorerFailure(BaseModel):
    provider_id: str
    provider: str
    symbol: str
    asset_class: str
    reason: str


class MarketExplorerResponse(BaseModel):
    items: list[MarketExplorerItem] = Field(default_factory=list)
    failures: list[MarketExplorerFailure] = Field(default_factory=list)
    requested_count: int = 0
    returned_count: int = 0
    generated_at: str
    note: str
    disclaimer: str = Field(default=EDUCATIONAL_DISCLAIMER)


class MarketComparisonMarket(BaseModel):
    provider_id: str = Field(default="deriv", max_length=32)
    symbol: str = Field(min_length=1, max_length=20)
    interval: str | None = Field(default=None, max_length=10)
    range: str | None = Field(default=None, max_length=10)


class MarketComparisonRequest(BaseModel):
    markets: list[MarketComparisonMarket] = Field(min_length=1, max_length=6)
    include_evidence: bool = False


class MarketComparisonItem(BaseModel):
    provider_id: str
    provider: str
    symbol: str
    native_symbol: str
    asset_class: str
    interval: str
    range: str
    candle_time: str | None = None
    close: float | None = None
    change: float | None = None
    change_percent: float | None = None
    source: str
    provider_status: str
    data_mode: str
    fetched_at: str | None = None
    freshness_seconds: float | None = None
    latest_candle_complete: bool | None = None
    live_ticks: bool = False
    evidence_summary: str | None = None
    report: StructuredAnalysisReport | None = None
    note: str = ""


class MarketComparisonFailure(BaseModel):
    provider_id: str
    symbol: str
    reason: str


class MarketComparisonDifference(BaseModel):
    """Arithmetic gap between two independent quotes for the same display symbol."""

    symbol: str
    provider_a: str
    provider_b: str
    provider_id_a: str
    provider_id_b: str
    price_a: float
    price_b: float
    absolute_difference: float
    percent_difference: float
    fetched_at_a: str | None = None
    fetched_at_b: str | None = None
    note: str


class MarketComparisonGroup(BaseModel):
    asset_class: str
    items: list[MarketComparisonItem] = Field(default_factory=list)
    summary: str = ""


class MarketComparisonResponse(BaseModel):
    items: list[MarketComparisonItem] = Field(default_factory=list)
    groups: list[MarketComparisonGroup] = Field(default_factory=list)
    differences: list[MarketComparisonDifference] = Field(default_factory=list)
    failures: list[MarketComparisonFailure] = Field(default_factory=list)
    summary: str
    methodology: str
    generated_at: str
    disclaimer: str = Field(default=EDUCATIONAL_DISCLAIMER)


# ChatResponse is declared above so chat schemas stay with other chat contracts.
# Resolve its forward reference once the comparison response model exists.
ChatResponse.model_rebuild()


PAPER_DISCLAIMER = (
    "Paper trading uses virtual funds only. Orders are simulated locally and are "
    "never sent to a broker or exchange. Results do not predict real outcomes."
)


class PaperTradeRequest(BaseModel):
    symbol: str = Field(default="AAPL", max_length=20)
    side: Literal["buy", "sell"]
    quantity: float = Field(gt=0, le=1_000_000)
    price: float | None = Field(default=None, gt=0)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=200)


class PaperPosition(BaseModel):
    symbol: str
    direction: str = "long"
    status: str = "open"
    quantity: float
    average_entry_price: float
    last_price: float
    current_price: float | None = None
    current_price_source: str = "last_fill"
    valuation_provider: str | None = None
    market_value: float | None = None
    unrealized_pnl: float | None = None
    opened_at: str | None = None
    updated_at: str | None = None
    price_note: str | None = None
    valuation_status: str = "last_fill"
    valuation_timestamp: str | None = None
    valuation_age_seconds: float | None = None


class PaperTradeRecord(BaseModel):
    id: int
    symbol: str
    side: Literal["buy", "sell"]
    quantity: float
    price: float
    time: str
    realized_pnl: float | None = None
    entry_price: float | None = None
    exit_price: float | None = None
    cash_after: float | None = None
    equity_after: float | None = None


class PaperEquityPoint(BaseModel):
    time: str
    label: str
    equity: float
    realized_pnl: float
    unrealized_pnl: float


class PaperRealizedPoint(BaseModel):
    time: str
    symbol: str
    entry_price: float
    exit_price: float
    trade_realized_pnl: float
    cumulative_realized_pnl: float


class PaperPerformance(BaseModel):
    equity_curve: list[PaperEquityPoint] = Field(default_factory=list)
    realized_pnl_history: list[PaperRealizedPoint] = Field(default_factory=list)
    unrealized_pnl: float | None = 0.0
    closed_trade_count: int = 0
    winning_trade_count: int = 0
    losing_trade_count: int = 0
    breakeven_trade_count: int = 0
    win_rate: float | None = None
    largest_gain: float | None = None
    largest_loss: float | None = None
    has_history: bool = False
    has_closed_trades: bool = False
    note: str = ""


class PaperAccountResponse(BaseModel):
    starting_balance: float
    cash: float
    available_balance: float = 0.0
    positions: list[PaperPosition]
    trades: list[PaperTradeRecord]
    total_equity: float | None
    total_realized_pnl: float
    total_unrealized_pnl: float | None = 0.0
    total_pnl: float | None = 0.0
    open_position_count: int = 0
    closed_trade_count: int = 0
    account_epoch: int = 1
    valuation_source: str = "last_fill"
    valuation_provider: str | None = None
    valuation_status: str = "last_fill"
    valuation_timestamp: str | None = None
    valuation_age_seconds: float | None = None
    valuation_note: str | None = None
    valuation_available: bool = True
    unavailable_position_count: int = 0
    performance: PaperPerformance = Field(default_factory=PaperPerformance)
    last_price_source: Literal["live", "demo"]
    updated_at: str | None = None
    risk_notes: list[str]
    disclaimer: str = Field(default=PAPER_DISCLAIMER)


BotStatus = Literal[
    "Stopped", "Starting", "Running", "Paused", "Risk Limit Reached", "Stopping", "Error"
]
BotStopPolicy = Literal["close_positions", "keep_positions"]
BotActivityType = Literal[
    "start", "stop", "analysis", "entry", "exit", "rejection", "risk", "settings",
    "error", "source", "correction", "pause", "resume"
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
    provider: str = "deriv"
    max_session_loss: BotLossLimit | None = None
    stop_policy: BotStopPolicy | None = None


class BotActivity(BaseModel):
    id: int
    time: str
    type: BotActivityType
    message: str
    symbol: str | None = None
    provider: str | None = None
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


class BotSignalRecord(BaseModel):
    action: Literal["buy", "hold"]
    score: int = Field(ge=0, le=9)
    available_checks: int = Field(default=9, ge=0, le=9)
    required_score: int = Field(default=7, ge=0, le=9)
    evaluated_at: str
    candle_time: str
    reasons: list[str] = Field(default_factory=list)
    checks: list[str] = Field(default_factory=list)
    # Kept as an alias of hard_blockers for older clients. These are safety
    # conditions that force HOLD regardless of the numeric score.
    blockers: list[str] = Field(default_factory=list)
    hard_blockers: list[str] = Field(default_factory=list)
    # Score deductions that are not safety vetoes. They explain why a score is
    # below the entry threshold without pretending the condition is fatal.
    informational_signals: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    volume_status: Literal["confirmed", "not_confirmed", "unavailable", "unknown"] = "unknown"
    decision_reason: str = ""
    price: float | None = None
    provider: str | None = None
    provider_status: BotProviderStatus = "none"
    candle_complete: bool | None = None
    order_result: str | None = None


class BotSessionRecord(BaseModel):
    id: str
    status: BotStatus
    symbol: str
    interval: str
    range: str
    provider: str = "deriv"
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
    error: str | None = None
    entries: int
    exits: int
    rejections: int
    last_price: float | None = None
    last_candle_time: str | None = None
    last_evaluated_at: str | None = None
    last_signal: BotSignalRecord | None = None
    recent_signals: list[BotSignalRecord] = Field(default_factory=list)
    last_mark_price: float | None = None
    last_mark_source: str = "none"
    last_mark_at: str | None = None
    last_mark_candle_time: str | None = None
    last_mark_error: str | None = None
    provider_status: BotProviderStatus = "none"
    provider_error: str | None = None
    last_source_change: str | None = None
    latest_candle_complete: bool | None = None
    manual_paused: bool = False
    # Bounded self-correction state: 0 = baseline strategy thresholds; higher
    # levels only ever tighten the entry threshold and pause new entries.
    correction_level: int = 0
    consecutive_losing_exits: int = 0
    correction_pause_candles_remaining: int = 0
    last_correction_reason: str | None = None
    # Automatic per-position price exits for the session symbol (−1.0%
    # stop-loss / +2.0% take-profit from entry by default). None when no bot
    # position is open or the entry predates price levels.
    stop_loss_price: float | None = None
    take_profit_price: float | None = None


class BotStatusResponse(BaseModel):
    status: BotStatus
    settings: BotSettings
    session: BotSessionRecord | None = None
    account: PaperAccountResponse
    current_symbol: str | None = None
    current_interval: str | None = None
    current_range: str | None = None
    current_provider: str | None = None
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
    error: str | None = None
    data_source: BotDataSource = "none"
    provider_status: BotProviderStatus = "none"
    provider_error: str | None = None
    last_source_change: str | None = None
    latest_candle_complete: bool | None = None
    manual_paused: bool = False
    recent_signals: list[BotSignalRecord] = Field(default_factory=list)
    last_mark_price: float | None = None
    last_mark_source: str = "none"
    last_mark_at: str | None = None
    last_mark_candle_time: str | None = None
    last_mark_error: str | None = None
    risk_notes: list[str] = Field(default_factory=list)
    disclaimer: str = Field(default=EDUCATIONAL_DISCLAIMER)


class BotHistoryResponse(BaseModel):
    sessions: list[BotSessionRecord]
    activity: list[BotActivity]
    count: int
    disclaimer: str = Field(default=EDUCATIONAL_DISCLAIMER)


# ---------------------------------------------------------------------------
# Isolated demo simulation (offline synthetic data)
# ---------------------------------------------------------------------------

DEMO_SIMULATION_LABEL = "SIMULATED — NOT REAL MARKET DATA OR REAL PROFITS"
DEMO_SIMULATION_DISCLAIMER = (
    "Demo Simulation Mode is entirely offline and deterministic. Prices are synthetic, "
    "not live or historical market data. Balances, positions, and P/L are simulated and "
    "use a separate account from the live paper-trading account."
)


class DemoSimulationActivity(BaseModel):
    id: int
    time: str
    type: Literal["start", "pause", "resume", "reset", "entry", "exit", "info"]
    message: str


class DemoSimulationStatusResponse(BaseModel):
    status: Literal["Stopped", "Running", "Paused"]
    simulation_label: str = DEMO_SIMULATION_LABEL
    disclaimer: str = DEMO_SIMULATION_DISCLAIMER
    isolation_note: str = (
        "Separate in-memory demo session and separate SQLite account. The live paper "
        "account and automated bot are never read or modified by this mode."
    )
    symbol: str = "DEMO-SIM"
    session_id: str | None = None
    strategy: str = (
        "Long-only synthetic SMA crossover: buy when the short average crosses above "
        "the long average, sell when it crosses below. No real orders are sent."
    )
    strategy_signal: Literal["BUY", "SELL", "HOLD"] = "HOLD"
    signal_reason: str = "Demo simulation is stopped."
    current_price: float | None = None
    previous_price: float | None = None
    price_change: float | None = None
    price_change_percent: float | None = None
    step: int = 0
    prices: list[float] = Field(default_factory=list)
    started_at: str | None = None
    paused_at: str | None = None
    paused_reason: str | None = None
    last_tick_at: str | None = None
    last_updated_at: str | None = None
    starting_balance: float
    account: PaperAccountResponse
    cash: float
    total_equity: float
    realized_pnl: float
    unrealized_pnl: float
    total_pnl: float
    open_position_count: int = 0
    closed_trade_count: int = 0
    activity: list[DemoSimulationActivity] = Field(default_factory=list)
