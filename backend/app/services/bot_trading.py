"""Deterministic educational automated paper trading.

This service is a thin coordinator around the existing market-data service,
analysis engine, and persistent virtual paper account. It never connects to a
broker, never uses real money, and never bypasses ``PaperTradingAccount`` order
validation.

Strategy summary (all decisions are rule based and repeatable):
* Long-only entries on the selected symbol/timeframe.
* Require at least 30 valid, reasonably fresh candles.
* Hard blockers: conflicting evidence, a bearish pattern in the latest three
  candles, high volatility, or insufficient indicator values.
* A bullish entry needs at least 7 of 9 transparent checks to agree.
* Fill price is the latest close of the selected chart; fees and slippage are
  not simulated.
* One open bot position, 4 entries per session, one entry per symbol, and a
  60-second cooldown between entries.
* One evaluation per candle; repeated processing of the same candle cannot
  create another order.
* A marked-to-market loss limit based only on bot-attributable P/L (default
  $1.50) pauses new entries, requires a manual restart, and can close only
  bot-managed virtual quantity. Manual paper-trading P/L never hides bot losses
  or triggers the bot stop.
* Lifecycle guards are process-local; run a single backend worker so two
  processes cannot share one paper account with independent bot singletons.

The loss limit is an educational control, not a guarantee: gaps, delayed data,
and the no-slippage simulation can produce different results in real markets.
"""

from __future__ import annotations

import copy
import math
import sqlite3
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import pandas as pd

from app.data import (
    CANDLE_COMPLETION_TOLERANCE,
    MarketDataError,
    completed_candle_frame,
    get_ohlcv,
    latest_candle_is_complete,
    normalize_symbol,
    validate_interval,
    validate_range,
)
from app.models.schemas import (
    BotActivity,
    BotHistoryResponse,
    BotSessionRecord,
    BotSettings,
    BotStatus,
    BotStatusResponse,
    BotStopPolicy,
    BotTradeRecord,
    PaperAccountResponse,
)
from app.services.analysis_service import build_analysis
from app.services.evidence_service import build_evidence_items
from app.services.paper_storage import utc_now
from app.services.paper_trading import (
    PaperTradingAccount,
    PaperTradingError,
    paper_account,
)

DEFAULT_MAX_SESSION_LOSS = 1.50
MIN_MAX_SESSION_LOSS = 1.00
MAX_MAX_SESSION_LOSS = 1.50

POLL_SECONDS = 5.0
COOLDOWN_SECONDS = 60.0
MIN_CANDLES = 30
TARGET_NOTIONAL = 100.0
MAX_OPEN_POSITIONS = 1
ALLOWED_LOSS_LIMITS = frozenset({1.0, 1.25, 1.5})
MAX_ENTRIES_PER_SESSION = 4
MAX_ACTIVITY_RECORDS = 120
MAX_SESSION_RECORDS = 20
MAX_CONSECUTIVE_DATA_FAILURES = 2
MIN_SIGNAL_SCORE = 7
TOTAL_SIGNAL_CHECKS = 9

# Timestamps from a public provider can differ slightly from the local clock.
# A candle newer than this tolerance is rejected as future-dated instead of
# being treated as a valid completed bar. The same tolerance is used by the
# conservative candle-completion check in the market-data layer.
BOT_CLOCK_SKEW_TOLERANCE = CANDLE_COMPLETION_TOLERANCE

ACTIVE_STATUSES = frozenset({"Starting", "Running", "Paused"})

BOT_DISCLAIMER = (
    "Educational simulation only. This deterministic strategy is not profitable-by-design, "
    "is not financial advice, and is not suitable for real-money trading. All fills are "
    "virtual and no order is sent to a broker or exchange."
)

BOT_RISK_NOTES = [
    "Virtual funds only: no real money, broker login, API key, leverage, deposit, or withdrawal is used.",
    "The maximum session loss is an educational control, not a guarantee. Market gaps, delayed data, and simulation assumptions can change outcomes.",
    "Fills use the latest close of the selected chart; fees, spread, and slippage are not simulated.",
    "Demo data, when shown, is deterministic simulated data and is not real market prices.",
    "The bot is long-only, uses one small notional per idea, and enforces a cooldown and entry cap.",
    "The loss limit uses only bot-attributable P/L; manual paper trades are reported separately.",
    "Lifecycle locks are process-local. Run one backend worker to avoid duplicate bots sharing an account.",
]

_MAX_CANDLE_AGE = {
    "1m": timedelta(minutes=10),
    "5m": timedelta(minutes=30),
    "15m": timedelta(hours=1),
    "30m": timedelta(hours=2),
    "1h": timedelta(hours=4),
    "4h": timedelta(hours=16),
    "1d": timedelta(days=3),
    "1wk": timedelta(days=10),
    "1mo": timedelta(days=45),
}

_FRESHNESS_NOTE = (
    "No trade is placed when candles are missing, stale, invalid, or when the indicator "
    "history is too short. Conflicting or low-confidence signals are skipped with an explanation."
)


class BotStateError(RuntimeError):
    """Raised when a lifecycle request conflicts with the current bot state."""


class BotValidationError(ValueError):
    """Raised for invalid bot settings or unusable market data."""


@dataclass(frozen=True)
class SignalDecision:
    action: str  # "buy" or "hold"
    score: int
    checks: list[str]
    blockers: list[str]

    @property
    def reasons(self) -> list[str]:
        return [*self.blockers, *self.checks]


@dataclass
class _Settings:
    max_session_loss: float = DEFAULT_MAX_SESSION_LOSS
    stop_policy: str = "close_positions"


@dataclass
class _Session:
    id: str
    symbol: str
    interval: str
    range: str
    started_at: str
    starting_equity: float
    starting_cash: float
    starting_realized: float
    max_session_loss: float
    stop_policy: str
    status: str = "Starting"
    source: str = "none"
    stopped_at: str | None = None
    stop_reason: str | None = None
    current_cash: float | None = None
    current_equity: float | None = None
    realized_pnl: float | None = None
    unrealized_pnl: float | None = None
    session_pnl: float | None = None
    last_price: float | None = None
    last_price_source: str = "none"
    last_candle_time: str | None = None
    provider_status: str = "none"
    provider_error: str | None = None
    last_source_change: str | None = None
    latest_candle_complete: bool | None = None
    processed_candle: str | None = None
    duplicate_notified: bool = False
    failure_streak: int = 0
    high_trade_id: int | None = None
    last_entry_clock: float | None = None
    last_entry_time: str | None = None
    rejections: int = 0
    owned: dict[str, float] = field(default_factory=dict)
    owned_cost: dict[str, float] = field(default_factory=dict)
    bot_realized: float = 0.0
    expected_fingerprint: tuple[Any, ...] | None = None
    account_epoch: int = 1
    entry_candle: dict[str, str] = field(default_factory=dict)
    entries: list[BotTradeRecord] = field(default_factory=list)
    exits: list[BotTradeRecord] = field(default_factory=list)
    archived: bool = False


@dataclass
class _Worker:
    """Immutable lifecycle identity for one bot thread."""

    event: threading.Event
    session: _Session
    thread: threading.Thread | None = None


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _account_fingerprint(snapshot: dict[str, Any]) -> tuple[Any, ...]:
    """Identify the exact observable account state, not just trade IDs.

    Comparing a full fingerprint detects resets that clear trades and also
    detects external changes made while the bot is active.
    """
    return (
        int(snapshot.get("account_epoch", 1)),
        float(snapshot["starting_balance"]),
        float(snapshot["cash"]),
        float(snapshot["total_realized_pnl"]),
        str(snapshot.get("last_price_source", "")),
        str(snapshot.get("updated_at", "")),
        tuple(
            (
                str(item["symbol"]),
                float(item["quantity"]),
                float(item["average_entry_price"]),
                float(item["last_price"]),
            )
            for item in snapshot["positions"]
        ),
        tuple(
            (
                int(item["id"]),
                str(item["side"]),
                float(item["quantity"]),
                float(item["price"]),
            )
            for item in snapshot["trades"]
        ),
    )


def _last_value(points: Any) -> float | None:
    if not points:
        return None
    try:
        last = points[-1]
    except (TypeError, IndexError):
        return None
    if isinstance(last, dict):
        return _finite(last.get("value"))
    return _finite(getattr(last, "value", None))


def _field(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _safe_detail(value: Any, limit: int = 300) -> str:
    """Keep provider details short; they are already sanitized upstream."""
    text = " ".join(str(value or "").split())
    return text[:limit]


def _provider_status_value(data: Any) -> str:
    """Map market-data provenance to the documented bot status vocabulary."""
    status = str(getattr(data, "provider_status", "") or "").strip().lower()
    if status in {"ok", "fallback", "unavailable", "none"}:
        return status
    return "fallback" if getattr(data, "source", "none") == "demo" else "ok"


def validate_market_frame(
    frame: pd.DataFrame,
    interval: str,
    *,
    now: datetime | None = None,
    skew: timedelta = BOT_CLOCK_SKEW_TOLERANCE,
) -> None:
    """Reject empty, malformed, stale, or future-dated frames before analysis.

    Timestamps are normalized to UTC. Duplicate, invalid, out-of-order, and
    future-dated candles are rejected; a small clock-skew tolerance is allowed
    so harmless provider/local clock differences do not stop the bot.
    """
    if frame is None or getattr(frame, "empty", True):
        raise BotValidationError("Market data is empty; no simulated order was submitted.")
    required = {"open", "high", "low", "close", "volume"}
    if not required.issubset(frame.columns):
        raise BotValidationError("Market data is missing required OHLCV columns.")
    if len(frame) < MIN_CANDLES:
        raise BotValidationError(
            f"At least {MIN_CANDLES} candles are required; received {len(frame)}."
        )

    values = frame[list(required)].apply(pd.to_numeric, errors="coerce")
    if values.isna().any().any():
        raise BotValidationError("Market data contains non-numeric or missing values.")
    if not all(math.isfinite(float(value)) for value in values.to_numpy().ravel()):
        raise BotValidationError("Market data contains non-finite values.")
    if (values[["open", "high", "low", "close"]] <= 0).any().any():
        raise BotValidationError("Market prices must be positive.")
    if (values["high"] < values["low"]).any():
        raise BotValidationError("Candle highs cannot be below their lows.")
    if (values["high"] < values[["open", "close"]].max(axis=1)).any():
        raise BotValidationError("Candle highs cannot be below open or close.")
    if (values["low"] > values[["open", "close"]].min(axis=1)).any():
        raise BotValidationError("Candle lows cannot be above open or close.")
    if (values["volume"] < 0).any():
        raise BotValidationError("Candle volume cannot be negative.")

    timestamps: list[pd.Timestamp] = []
    for raw in frame.index:
        try:
            parsed = pd.Timestamp(raw)
        except (TypeError, ValueError) as error:
            raise BotValidationError("A candle timestamp is invalid.") from error
        if pd.isna(parsed):
            raise BotValidationError("A candle timestamp is invalid.")
        if parsed.tzinfo is None:
            parsed = parsed.tz_localize(timezone.utc)
        else:
            parsed = parsed.tz_convert(timezone.utc)
        timestamps.append(parsed)
    if len(set(timestamps)) != len(timestamps):
        raise BotValidationError("Duplicate candle timestamps are not allowed.")
    if any(current < previous for previous, current in zip(timestamps, timestamps[1:])):
        raise BotValidationError("Candle timestamps are not in chronological order.")

    latest = timestamps[-1]
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    age = reference - latest.to_pydatetime()
    if age < -skew:
        raise BotValidationError(
            "The latest candle is future-dated beyond the allowed clock-skew tolerance; "
            "no simulated order was submitted."
        )
    max_age = _MAX_CANDLE_AGE.get(interval, timedelta(days=3))
    if age > max_age:
        raise BotValidationError("The latest candle appears stale; no simulated order was submitted.")


def evaluate_signal(
    analysis: dict[str, Any],
    evidence: list[Any],
    latest_close: float,
) -> SignalDecision:
    """Apply the documented, deterministic entry rules to one analysis result."""
    checks: list[str] = []
    blockers: list[str] = []

    trend = str(_field(analysis.get("trend"), "direction", "sideways"))
    if trend == "uptrend":
        checks.append("Trend classification is an uptrend in past data.")
    else:
        blockers.append(f"Trend is {trend}, not an uptrend.")

    ma_series = analysis.get("moving_averages") or {}
    ma_names = list(ma_series)[:2]
    short_ma = _last_value(ma_series[ma_names[0]]) if len(ma_names) == 2 else None
    long_ma = _last_value(ma_series[ma_names[1]]) if len(ma_names) == 2 else None
    if short_ma is None or long_ma is None:
        blockers.append("Moving-average readings are unavailable.")
    else:
        if latest_close > short_ma:
            checks.append("Latest close is above the short moving average.")
        else:
            blockers.append("Latest close is not above the short moving average.")
        if short_ma > long_ma:
            checks.append("Short moving average is above the long moving average.")
        else:
            blockers.append("Short moving average is not above the long moving average.")

    rsi_value = _last_value(analysis.get("rsi"))
    if rsi_value is None:
        blockers.append("RSI is unavailable.")
    elif 45.0 <= rsi_value <= 65.0:
        checks.append(f"RSI is {rsi_value:.1f}, inside the 45-65 range.")
    else:
        blockers.append(f"RSI is {rsi_value:.1f}, outside the 45-65 range.")

    histogram = _last_value((analysis.get("macd") or {}).get("histogram"))
    if histogram is None:
        blockers.append("MACD histogram is unavailable.")
    elif histogram > 0:
        checks.append("MACD histogram is positive in the latest reading.")
    else:
        blockers.append("MACD histogram is not positive.")

    volume = analysis.get("volume") or {}
    volume_text = f"{_field(volume, 'observation', '')} {_field(volume, 'price_relation', '')}".lower()
    if _field(volume, "observation") in ("above_average", "unusually_high") and "rose" in volume_text:
        checks.append("Volume was above average while price rose in past data.")
    else:
        blockers.append("Volume did not confirm a price rise with above-average volume.")

    # detect_patterns() returns newest-first, so the latest three candles are the
    # first three entries rather than the tail of the list.
    patterns = (_field(analysis.get("patterns"), "patterns", []) or [])[:3]
    bearish_patterns = [
        str(_field(item, "name", "unnamed pattern"))
        for item in patterns
        if _field(item, "direction") == "bearish"
    ]
    bullish_patterns = [
        str(_field(item, "name", "unnamed pattern"))
        for item in patterns
        if _field(item, "direction") == "bullish"
    ]
    if bearish_patterns:
        blockers.append(f"Bearish candle pattern present: {', '.join(bearish_patterns)}.")
    elif bullish_patterns:
        checks.append(f"Bullish candle pattern observed: {', '.join(bullish_patterns)}.")
    else:
        checks.append("No bearish candle pattern appeared in the latest three candles.")

    volatility = str(_field(analysis.get("volatility"), "classification", "insufficient"))
    if volatility in ("low", "moderate"):
        checks.append(f"Volatility is classified as {volatility} for this interval.")
    else:
        blockers.append(f"Volatility is {volatility}; uncertain conditions are skipped.")

    evidence_categories = [_field(item, "category") for item in (evidence or [])]
    bullish_count = evidence_categories.count("bullish")
    if "conflicting" in evidence_categories:
        blockers.append("Evidence is conflicting; the bot skips mixed signals.")
    elif bullish_count < 2:
        blockers.append(f"Only {bullish_count} bullish evidence item(s) were available.")
    else:
        checks.append(f"{bullish_count} bullish evidence items agree without conflict.")

    has_hard_blocker = (
        trend != "uptrend"
        or bool(bearish_patterns)
        or volatility not in ("low", "moderate")
        or "conflicting" in evidence_categories
        or short_ma is None
        or long_ma is None
        or rsi_value is None
        or histogram is None
    )
    qualifies = not has_hard_blocker and len(checks) >= MIN_SIGNAL_SCORE
    return SignalDecision(
        action="buy" if qualifies else "hold",
        score=len(checks),
        checks=checks,
        blockers=blockers,
    )


def evaluate_exit_signal(
    analysis: dict[str, Any],
    evidence: list[Any],
    latest_close: float,
) -> list[str]:
    """Return deterministic reasons to close a bot-managed virtual position."""
    reasons: list[str] = []
    if _field(analysis.get("trend"), "direction") == "downtrend":
        reasons.append("Trend classification changed to a downtrend.")
    histogram = _last_value((analysis.get("macd") or {}).get("histogram"))
    if histogram is not None and histogram < 0:
        reasons.append("MACD histogram turned negative.")
    rsi_value = _last_value(analysis.get("rsi"))
    if rsi_value is not None and rsi_value >= 70:
        reasons.append(f"RSI reached {rsi_value:.1f}, an extreme reading.")
    ma_series = analysis.get("moving_averages") or {}
    ma_names = list(ma_series)[:2]
    short_ma = _last_value(ma_series[ma_names[0]]) if ma_names else None
    if short_ma is not None and latest_close < short_ma:
        reasons.append("Latest close fell below the short moving average.")
    bearish_count = [_field(item, "category") for item in (evidence or [])].count("bearish")
    if bearish_count >= 2:
        reasons.append(f"{bearish_count} bearish evidence items are present.")
    return reasons


class AutomatedPaperTradingService:
    """Single in-process bot lifecycle with lock-protected state."""

    def __init__(
        self,
        account: PaperTradingAccount | None = None,
        *,
        poll_seconds: float = POLL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        utc_now_fn: Callable[[], str] = utc_now,
        stop_join_seconds: float = 2.0,
    ) -> None:
        self.account = account if account is not None else paper_account
        self._poll_seconds = max(0.01, float(poll_seconds))
        self._stop_join_seconds = max(0.0, float(stop_join_seconds))
        self._clock = clock
        self._utc_now = utc_now_fn
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._worker: _Worker | None = None
        self._status: BotStatus = "Stopped"
        self._settings = _Settings()
        self._session: _Session | None = None
        self._sessions: list[_Session] = []
        self._activity: list[dict[str, Any]] = []
        self._next_activity_id = 1
        self._next_session_number = 1
        self._next_trade_record_id = 1

    # ------------------------------------------------------------------
    # Public lifecycle API
    # ------------------------------------------------------------------
    def status(self) -> BotStatusResponse:
        with self._lock:
            info = self._sync_metrics_locked()
            if info and info.get("reset_detected"):
                self._handle_external_change_locked(
                    "The virtual account was reset or replaced while the bot was active; "
                    "the session was stopped to protect P/L accounting."
                )
                info = self._sync_metrics_locked()
            return self._response_locked(info)

    def session(self) -> BotStatusResponse:
        """Alias for :meth:`status` used by the session API route."""
        return self.status()

    def history(self) -> BotHistoryResponse:
        with self._lock:
            return BotHistoryResponse(
                sessions=[self._session_record_locked(item) for item in self._sessions],
                activity=[BotActivity(**item) for item in self._activity],
                count=len(self._sessions),
                disclaimer=BOT_DISCLAIMER,
            )

    def update_settings(
        self,
        *,
        max_session_loss: float | None = None,
        stop_policy: str | None = None,
    ) -> BotStatusResponse:
        normalized_loss = (
            self._settings.max_session_loss
            if max_session_loss is None
            else _validate_loss_limit(max_session_loss)
        )
        normalized_policy = (
            self._settings.stop_policy
            if stop_policy is None
            else _validate_stop_policy(stop_policy)
        )
        with self._lock:
            if self._status in ACTIVE_STATUSES:
                raise BotStateError(
                    "Stop the bot before changing risk settings. This keeps the active "
                    "session's loss limit stable."
                )
            self._settings.max_session_loss = normalized_loss
            self._settings.stop_policy = normalized_policy
            self._log_locked(
                "settings",
                f"Maximum session loss set to ${normalized_loss:.2f}; "
                f"stop policy set to {normalized_policy}.",
            )
            return self._response_locked()

    def start(
        self,
        *,
        symbol: str,
        interval: str = "1d",
        range_: str = "6mo",
        max_session_loss: float | None = None,
        stop_policy: str | None = None,
    ) -> BotStatusResponse:
        ticker = normalize_symbol(symbol)
        selected_interval = validate_interval(interval)
        selected_range = validate_range(range_)
        loss_limit = (
            _validate_loss_limit(max_session_loss)
            if max_session_loss is not None
            else self._settings.max_session_loss
        )
        policy = (
            _validate_stop_policy(stop_policy)
            if stop_policy is not None
            else self._settings.stop_policy
        )

        # Lifecycle lock is held across the alive-worker check and thread start.
        # A stop request therefore cannot race a new session into existence.
        with self._lifecycle_lock:
            with self._lock:
                if self._worker is not None and self._worker.thread is not None:
                    if self._worker.thread.is_alive():
                        raise BotStateError(
                            "A bot session is already active or its previous worker is still "
                            "stopping. Wait for it to exit before starting another session."
                        )
                if self._status in ACTIVE_STATUSES:
                    raise BotStateError(
                        f"The bot is already {self._status.lower()}. Stop it before starting a new session."
                    )
                if self._status == "Risk Limit Reached":
                    self._archive_locked()
                    self._log_locked(
                        "start",
                        "Manual restart requested after a risk-limit stop. The previous session "
                        "was preserved in history and the loss counter now starts from the "
                        "current virtual equity.",
                    )

                self._settings.max_session_loss = loss_limit
                self._settings.stop_policy = policy
                snapshot = self.account.snapshot()
                session = _Session(
                    id=f"bot-session-{self._next_session_number}",
                    symbol=ticker,
                    interval=selected_interval,
                    range=selected_range,
                    started_at=self._utc_now(),
                    starting_equity=float(snapshot["total_equity"]),
                    starting_cash=float(snapshot["cash"]),
                    starting_realized=float(snapshot["total_realized_pnl"]),
                    max_session_loss=loss_limit,
                    stop_policy=policy,
                    current_cash=float(snapshot["cash"]),
                    current_equity=float(snapshot["total_equity"]),
                    realized_pnl=0.0,
                    unrealized_pnl=0.0,
                    session_pnl=0.0,
                    high_trade_id=max(
                        (int(item["id"]) for item in snapshot["trades"]), default=0
                    ),
                    expected_fingerprint=_account_fingerprint(snapshot),
                    account_epoch=int(snapshot.get("account_epoch", 1)),
                )
                self._next_session_number += 1
                self._session = session
                self._status = "Starting"
                worker = _Worker(event=threading.Event(), session=session)
                worker.thread = threading.Thread(
                    target=self._run_loop,
                    args=(worker,),
                    name=f"educational-paper-bot-{session.id}",
                    daemon=True,
                )
                self._worker = worker
                self._log_locked(
                    "start",
                    f"Start Bot requested for {ticker} on {selected_interval}; "
                    f"session baseline equity ${session.starting_equity:,.2f}.",
                    symbol=ticker,
                    interval=selected_interval,
                    source="none",
                    reasons=[
                        f"Maximum session loss: ${loss_limit:.2f} virtual dollars.",
                        f"Risk stop policy: {policy}.",
                        _FRESHNESS_NOTE,
                        BOT_DISCLAIMER,
                    ],
                )
                worker.thread.start()
                info = self._sync_metrics_locked()
                return self._response_locked(info)

    def stop(self) -> BotStatusResponse:
        with self._lifecycle_lock:
            worker: _Worker | None = None
            with self._lock:
                was_active = self._status in ACTIVE_STATUSES or self._status == "Starting"
                if not was_active and self._session is None:
                    self._log_locked("stop", "Stop Bot was clicked, but the bot was already stopped.")
                    return self._response_locked()
                worker = self._worker
                if worker is not None:
                    worker.event.set()
                session = self._session
                if session is not None:
                    self._sync_metrics_locked()
                    session.status = "Stopped"
                    session.stopped_at = self._utc_now()
                    session.stop_reason = "Manual stop"
                    self._archive_locked()
                self._status = "Stopped"
                self._log_locked(
                    "stop",
                    "Stop Bot confirmed. The background loop will exit and no further "
                    "virtual orders will be submitted.",
                    symbol=session.symbol if session else None,
                    interval=session.interval if session else None,
                )
            if (
                worker is not None
                and worker.thread is not None
                and worker.thread is not threading.current_thread()
                and worker.thread.is_alive()
            ):
                worker.thread.join(timeout=self._stop_join_seconds)
            return self.status()

    # ------------------------------------------------------------------
    # Background loop and evaluation
    # ------------------------------------------------------------------
    def _run_loop(self, worker: _Worker) -> None:
        with self._lock:
            if self._session is not worker.session or worker.event.is_set():
                return
            self._status = "Running"
            worker.session.status = "Running"
            self._log_locked(
                "start",
                "Bot is running. It evaluates one candle at a time and waits between checks.",
                symbol=worker.session.symbol,
                interval=worker.session.interval,
            )
        try:
            while not worker.event.is_set():
                self.evaluate_once(worker)
                with self._lock:
                    if self._session is not worker.session or self._status != "Running":
                        break
                if worker.event.wait(self._poll_seconds):
                    break
        except Exception as error:  # keep the loop bounded and explain failures
            with self._lock:
                if self._session is worker.session and self._status in ACTIVE_STATUSES:
                    self._pause_locked(
                        f"Unexpected bot error: {type(error).__name__}. "
                        "The bot paused instead of retrying indefinitely.",
                        session=worker.session,
                    )
        # A stop request already finalized the session; never resurrect it here.

    def evaluate_once(self, worker: _Worker | None = None) -> None:
        """Run one bounded analysis/evaluation cycle for one specific worker."""
        with self._lock:
            if worker is None:
                worker = self._worker
            if worker is None or self._session is not worker.session:
                return
            if self._status != "Running":
                return
            session = worker.session
            symbol = session.symbol
            interval = session.interval
            range_ = session.range

        try:
            data = get_ohlcv(symbol, interval, range_, allow_demo=True)
            provider_status = _provider_status_value(data)
            provider_error = _safe_detail(getattr(data, "provider_error", None))
            frame = data.frame

            with self._lock:
                if self._session is not worker.session or self._status != "Running":
                    return
                session = worker.session
                # Check existing risk state before accepting a new data source as
                # a price mark. A source change can never skip a triggered stop.
                info = self._sync_metrics_locked()
                if info is None or info.get("reset_detected"):
                    self._handle_external_change_locked(
                        "The virtual account was reset or replaced while the bot was active; "
                        "the session was stopped to protect P/L accounting.",
                        session=session,
                    )
                    return
                if self._ownership_uncertain_locked(session, info["snapshot"]):
                    return
                if self._risk_limit_reached_locked(info):
                    self._trigger_risk_stop_locked(info, session=session)
                    return
                session.provider_status = provider_status
                session.provider_error = provider_error
                if not self._apply_source_policy_locked(
                    session,
                    source=str(getattr(data, "source", "none")),
                    provider_status=provider_status,
                    provider_error=provider_error,
                ):
                    return

            source_value = str(getattr(data, "source", "none"))
            completeness_known = bool(getattr(data, "completeness_known", False))
            # 4h candles are locally aggregated from completed 1h candles, so
            # provider confirmation is not available. Accept that path only for
            # a live, non-fallback source; every other unknown-completeness frame
            # still waits instead of entering.
            locally_completed_four_hour = (
                interval == "4h"
                and source_value == "live"
                and provider_status == "ok"
                and not completeness_known
            )
            if not completeness_known and not locally_completed_four_hour:
                self._handle_data_failure(
                    "The provider did not confirm candle completeness; the bot waits for "
                    "completed candles instead of entering a position.",
                    worker,
                    source=source_value,
                    provider_status=provider_status,
                    provider_error=provider_error,
                )
                return

            evaluation_frame = completed_candle_frame(frame, interval)
            validate_market_frame(evaluation_frame, interval)
            analysis = build_analysis(evaluation_frame, interval)
            evidence = build_evidence_items(analysis, interval)
            latest_close = float(evaluation_frame["close"].iloc[-1])
            candle_time = str(pd.Timestamp(evaluation_frame.index[-1]).isoformat())
            latest_complete = latest_candle_is_complete(evaluation_frame, interval)
        except (MarketDataError, BotValidationError, ValueError, TypeError) as error:
            self._handle_data_failure(_safe_detail(error), worker)
            return
        except Exception as error:  # provider/analysis failures must never trade
            self._handle_data_failure(
                f"{type(error).__name__}: market analysis was unavailable.", worker
            )
            return

        with self._lock:
            if self._session is not worker.session or self._status != "Running":
                return
            session = worker.session
            session.last_price = latest_close
            session.last_price_source = str(getattr(data, "source", "none"))
            session.last_candle_time = candle_time
            session.latest_candle_complete = latest_complete

            info = self._sync_metrics_locked()
            if info is None or info.get("reset_detected"):
                self._handle_external_change_locked(
                    "The virtual account was reset or replaced while the bot was active; "
                    "the session was stopped to protect P/L accounting.",
                    session=session,
                )
                return
            if self._ownership_uncertain_locked(session, info["snapshot"]):
                return
            if self._risk_limit_reached_locked(info):
                self._trigger_risk_stop_locked(info, session=session)
                return

            candle_key = f"{symbol}|{interval}|{candle_time}"
            if candle_key == session.processed_candle:
                if not session.duplicate_notified:
                    self._log_locked(
                        "rejection",
                        f"Candle {candle_time} was already evaluated; duplicates cannot create another order.",
                        symbol=symbol,
                        interval=interval,
                        candle_time=candle_time,
                        source=session.last_price_source,
                        provider_status=session.provider_status,
                        provider_error=session.provider_error,
                    )
                    session.duplicate_notified = True
                return
            session.processed_candle = candle_key
            session.duplicate_notified = False
            session.failure_streak = 0

            self._evaluate_exits_locked(
                analysis, evidence, latest_close, candle_time, session.last_price_source
            )
            info = self._sync_metrics_locked()
            if info and self._ownership_uncertain_locked(session, info["snapshot"]):
                return
            if info and self._risk_limit_reached_locked(info):
                self._trigger_risk_stop_locked(info, session=session)
                return

            decision = evaluate_signal(analysis, evidence, latest_close)
            if decision.action != "buy":
                session.rejections += 1
                self._log_locked(
                    "rejection",
                    f"No simulated entry on candle {candle_time}: the strategy scored "
                    f"{decision.score}/{TOTAL_SIGNAL_CHECKS} checks.",
                    symbol=symbol,
                    interval=interval,
                    candle_time=candle_time,
                    source=session.last_price_source,
                    provider_status=session.provider_status,
                    provider_error=session.provider_error,
                    reasons=decision.reasons or [_FRESHNESS_NOTE],
                )
                return

            self._open_entry_locked(decision, candle_time, session.last_price_source)

    def _handle_data_failure(
        self,
        detail: str,
        worker: _Worker,
        *,
        source: str = "none",
        provider_status: str = "unavailable",
        provider_error: str | None = None,
    ) -> None:
        with self._lock:
            if self._session is not worker.session or self._status != "Running":
                return
            session = worker.session
            session.failure_streak += 1
            session.provider_status = provider_status
            session.provider_error = provider_error
            self._log_locked(
                "rejection",
                "Market data or analysis was unavailable; no simulated order was submitted.",
                symbol=session.symbol,
                interval=session.interval,
                source=source,
                provider_status=provider_status,
                provider_error=provider_error,
                reasons=[detail, "The bot avoids trading on missing, stale, or invalid data."],
            )
            if session.failure_streak >= MAX_CONSECUTIVE_DATA_FAILURES:
                self._pause_locked(
                    "Market-data failures reached the safety threshold. Stop the bot, then "
                    "start it manually after a confirmed live data source is available again.",
                    session=session,
                )

    # ------------------------------------------------------------------
    # Locked helpers
    # ------------------------------------------------------------------
    def _risk_limit_reached_locked(self, info: dict[str, Any]) -> bool:
        session = self._session
        if session is None:
            return False
        pnl = _finite(info.get("pnl"))  # bot-attributable P/L only
        return pnl is not None and pnl <= -session.max_session_loss + 1e-9

    def _sync_metrics_locked(self) -> dict[str, Any] | None:
        session = self._session
        if session is None:
            return None
        snapshot = self.account.snapshot()
        metrics = self._bot_metrics_locked(session, snapshot)
        fingerprint = _account_fingerprint(snapshot)
        current_epoch = int(snapshot.get("account_epoch", 1))
        metrics["reset_detected"] = (
            session.expected_fingerprint is not None
            and fingerprint != session.expected_fingerprint
            and (
                current_epoch != session.account_epoch
                or self._looks_like_reset_locked(snapshot, session)
            )
        )
        metrics["snapshot"] = snapshot
        return metrics

    @staticmethod
    def _looks_like_reset_locked(
        snapshot: dict[str, Any], session: _Session
    ) -> bool:
        """Recognise a cleared/replaced account without pausing on manual trades."""
        return (
            not snapshot["positions"]
            and not snapshot["trades"]
            and abs(float(snapshot["cash"]) - float(snapshot["starting_balance"])) < 1e-6
            and abs(float(snapshot["total_realized_pnl"])) < 1e-6
        )

    def _bot_metrics_locked(
        self, session: _Session, snapshot: dict[str, Any]
    ) -> dict[str, Any]:
        """Return whole-account display metrics plus bot-attributable session P/L."""
        positions = {str(item["symbol"]): item for item in snapshot["positions"]}
        mark = session.last_price
        use_mark = mark is not None and mark > 0

        bot_unrealized = 0.0
        for symbol, quantity in session.owned.items():
            qty = float(quantity)
            if qty <= 0:
                continue
            total_cost = float(session.owned_cost.get(symbol, 0.0))
            average_cost = total_cost / qty
            price = _finite(mark) if symbol == session.symbol and use_mark else None
            if price is None:
                position = positions.get(symbol)
                price = _finite(position["last_price"]) if position else None
            if price is None:
                price = average_cost
            bot_unrealized += (price - average_cost) * qty

        account_unrealized = 0.0
        holdings_value = 0.0
        for item in snapshot["positions"]:
            qty = float(item["quantity"])
            average = float(item["average_entry_price"])
            price = (
                _finite(mark)
                if str(item["symbol"]) == session.symbol and use_mark
                else _finite(item["last_price"])
            )
            if price is None:
                price = average
            account_unrealized += (price - average) * qty
            holdings_value += qty * price

        cash = float(snapshot["cash"])
        equity = cash + holdings_value
        realized = float(snapshot["total_realized_pnl"]) - float(session.starting_realized)
        account_pnl = realized + account_unrealized
        bot_realized = float(session.bot_realized)
        bot_pnl = bot_realized + bot_unrealized

        session.current_cash = cash
        session.current_equity = equity
        session.realized_pnl = bot_realized
        session.unrealized_pnl = bot_unrealized
        session.session_pnl = bot_pnl
        return {
            "snapshot": snapshot,
            "cash": cash,
            "equity": equity,
            "realized": bot_realized,
            "unrealized": bot_unrealized,
            "pnl": bot_pnl,
            "account_pnl": account_pnl,
            "account_realized": realized,
            "account_unrealized": account_unrealized,
        }

    def _handle_external_change_locked(
        self, reason: str, *, session: _Session | None = None
    ) -> None:
        active = session or self._session
        if active is None:
            return
        if self._session is active and self._status in ACTIVE_STATUSES:
            self._pause_locked(reason, session=active)
        # Re-baseline even when stopped so repeated status calls stay valid.
        try:
            snapshot = self.account.snapshot()
            active.expected_fingerprint = _account_fingerprint(snapshot)
            active.account_epoch = int(snapshot.get("account_epoch", 1))
        except (sqlite3.Error, OSError, RuntimeError):
            pass

    def _ownership_uncertain_locked(
        self, session: _Session, snapshot: dict[str, Any]
    ) -> bool:
        """Pause instead of guessing when fungible account quantity is ambiguous."""
        positions = {str(item["symbol"]): item for item in snapshot["positions"]}
        for symbol, quantity in session.owned.items():
            qty = float(quantity)
            if qty <= 0:
                continue
            position = positions.get(symbol)
            available = float(position["quantity"]) if position else 0.0
            if available + 1e-9 < qty:
                self._pause_locked(
                    "Bot ownership could not be reliably established for "
                    f"{symbol}; the bot stopped safely instead of guessing which "
                    "virtual quantity was manually changed.",
                    session=session,
                )
                return True
        return False

    def _archive_locked(self) -> None:
        session = self._session
        if session is None or session.archived:
            return
        # Archive the final marked metrics, not the values from the last poll.
        # A risk stop can close positions immediately before archiving.
        try:
            self._sync_metrics_locked()
        except (sqlite3.Error, OSError, RuntimeError):
            pass
        archived = copy.deepcopy(replace(session))
        archived.archived = True
        self._sessions.append(archived)
        if len(self._sessions) > MAX_SESSION_RECORDS:
            del self._sessions[: len(self._sessions) - MAX_SESSION_RECORDS]

    def _pause_locked(self, reason: str, *, session: _Session | None = None) -> None:
        active = session or self._session
        if active is None or self._session is not active or self._status not in ACTIVE_STATUSES:
            return
        active.status = "Paused"
        active.stopped_at = self._utc_now()
        active.stop_reason = reason
        self._status = "Paused"
        if self._worker is not None:
            self._worker.event.set()
        self._archive_locked()
        self._log_locked(
            "error",
            "Bot paused: " + reason,
            symbol=active.symbol,
            interval=active.interval,
            source=active.last_price_source,
            provider_status=active.provider_status,
            provider_error=active.provider_error,
            reasons=[BOT_DISCLAIMER],
        )

    def _apply_source_policy_locked(
        self,
        session: _Session,
        *,
        source: str,
        provider_status: str,
        provider_error: str | None,
    ) -> bool:
        """Establish or change the session data source; pause on any change.

        The first observation establishes the source. A later change is treated
        as unexpected, logged as a ``source`` activity, and pauses new entries.
        Positions, ownership, and the configured loss limit are left untouched;
        only an explicit stop/start cycle can resume entries.
        """
        current = session.source if session.source in {"live", "demo"} else "none"
        incoming = source if source in {"live", "demo"} else "none"
        reason = provider_error or "The data source changed unexpectedly."

        if current == "none":
            session.source = incoming
            session.last_source_change = self._utc_now()
            if incoming == "none":
                self._log_locked(
                    "source",
                    "No usable market-data source was available; the bot will not enter.",
                    symbol=session.symbol,
                    interval=session.interval,
                    provider_status=provider_status,
                    provider_error=provider_error,
                    reasons=[BOT_DISCLAIMER],
                )
                return True
            source_label = (
                "live public data" if incoming == "live" else "demo/simulated data"
            )
            self._log_locked(
                "source",
                f"Market-data source established: {source_label}.",
                symbol=session.symbol,
                interval=session.interval,
                source=incoming,
                provider_status=provider_status,
                provider_error=provider_error,
                reasons=[BOT_DISCLAIMER],
            )
            if provider_status == "fallback":
                self._pause_locked(
                    "Public market data was unavailable when the bot started; demo fallback "
                    f"was used ({reason}). Stop the bot, then start it manually after a "
                    "confirmed live source is available. No virtual position was opened.",
                    session=session,
                )
                return False
            return True

        if incoming == current:
            return True

        session.source = incoming
        session.last_source_change = self._utc_now()
        self._log_locked(
            "source",
            f"Unexpected market-data source change: {current} -> {incoming}. Reason: {reason}",
            symbol=session.symbol,
            interval=session.interval,
            source=incoming,
            provider_status=provider_status,
            provider_error=provider_error,
            reasons=[
                "New entries require an explicit manual restart after the source is stable.",
                BOT_DISCLAIMER,
            ],
        )
        self._pause_locked(
            f"Unexpected market-data source change ({current} -> {incoming}): {reason} "
            "New entries are paused. Existing virtual positions and the "
            f"${session.max_session_loss:.2f} session loss limit are unchanged. Stop the bot, "
            "then start it manually to resume.",
            session=session,
        )
        return False

    def _trigger_risk_stop_locked(
        self, info: dict[str, Any], *, session: _Session | None = None
    ) -> None:
        active = session or self._session
        if active is None or self._session is not active or self._status not in ACTIVE_STATUSES:
            return
        pnl = _finite(info.get("pnl")) or 0.0
        if self._ownership_uncertain_locked(active, info["snapshot"]):
            return
        closed = 0
        if active.stop_policy == "close_positions":
            for symbol, owned_quantity in list(active.owned.items()):
                try:
                    snapshot = self.account.snapshot()
                    position = next(
                        (item for item in snapshot["positions"] if item["symbol"] == symbol),
                        None,
                    )
                    if position is None:
                        raise BotValidationError(
                            f"No virtual position remains for bot-managed {symbol}."
                        )
                    quantity = min(float(owned_quantity), float(position["quantity"]))
                    if quantity <= 0:
                        raise BotValidationError(
                            f"Bot-managed quantity for {symbol} is no longer available."
                        )
                    mark = (
                        active.last_price
                        if active.symbol == symbol and active.last_price
                        else float(position["last_price"])
                    )
                    self._validate_sell_locked(symbol, quantity, mark)
                    before_id = active.high_trade_id or 0
                    self.account.sell(symbol, quantity, mark)
                    realized = self._reduce_bot_position_locked(active, symbol, quantity, mark)
                    new_trades = self._capture_new_trades_locked(before_id)
                    for trade in new_trades:
                        record = self._make_trade_record_locked(
                            trade,
                            explanation=(
                                f"Risk-limit exit: marked bot-attributable P/L {pnl:+.2f} reached "
                                f"the ${active.max_session_loss:.2f} limit. The bot closed only "
                                f"its own {quantity:,.6f} virtual {symbol}; realized bot P/L "
                                f"on this exit was {realized:+.2f}."
                            ),
                            candle_time=active.last_candle_time,
                        )
                        active.exits.append(record)
                        self._log_locked(
                            "exit",
                            f"Risk-limit exit recorded for {symbol}.",
                            symbol=symbol,
                            interval=active.interval,
                            candle_time=active.last_candle_time,
                            source=active.last_price_source,
                            reasons=[record.explanation, BOT_DISCLAIMER],
                        )
                        closed += 1
                except (
                    PaperTradingError,
                    MarketDataError,
                    BotValidationError,
                    sqlite3.Error,
                    OSError,
                    RuntimeError,
                ) as error:
                    self._log_locked(
                        "rejection",
                        f"Could not close bot-managed {symbol} at the risk limit: {error}",
                        symbol=symbol,
                        interval=active.interval,
                        source=active.last_price_source,
                    )

        # Refresh marked metrics after any risk-limit exits so the reason and the
        # archived session both reflect the final bot-attributable position state.
        try:
            final_info = self._sync_metrics_locked()
            final_pnl = _finite(final_info.get("pnl")) if final_info else None
            if final_pnl is not None:
                pnl = final_pnl
        except (sqlite3.Error, OSError, RuntimeError):
            pass
        reason = (
            f"Maximum session loss of ${active.max_session_loss:.2f} reached at marked "
            f"bot-attributable P/L {pnl:+.2f}. The bot stopped new entries and requires a "
            f"manual restart. Close policy: {active.stop_policy}; "
            f"bot-managed positions closed: {closed}."
        )
        active.status = "Risk Limit Reached"
        active.stopped_at = self._utc_now()
        active.stop_reason = reason
        self._status = "Risk Limit Reached"
        if self._worker is not None:
            self._worker.event.set()
        self._archive_locked()
        self._log_locked(
            "risk",
            reason,
            symbol=active.symbol,
            interval=active.interval,
            source=active.last_price_source,
            reasons=[
                "A loss limit is not a guarantee; gaps and simulation assumptions can affect results.",
                BOT_DISCLAIMER,
            ],
        )

    def _reduce_bot_position_locked(
        self, session: _Session, symbol: str, quantity: float, fill_price: float
    ) -> float:
        """Remove bot-owned quantity and return bot-attributable realized P/L."""
        qty = float(quantity)
        total = float(session.owned.get(symbol, 0.0))
        cost = float(session.owned_cost.get(symbol, 0.0))
        if qty <= 0 or total + 1e-9 < qty:
            raise BotValidationError(
                f"Bot-owned quantity for {symbol} is insufficient for this simulated sell."
            )
        average_cost = cost / total if total > 0 else 0.0
        removed_cost = average_cost * qty
        realized = float(fill_price) * qty - removed_cost
        remaining = max(0.0, total - qty)
        if remaining <= 1e-9:
            session.owned.pop(symbol, None)
            session.owned_cost.pop(symbol, None)
        else:
            session.owned[symbol] = remaining
            session.owned_cost[symbol] = max(0.0, cost - removed_cost)
        session.bot_realized += realized
        return realized

    def _mark_expected_locked(self, session: _Session | None) -> None:
        if session is None:
            return
        try:
            snapshot = self.account.snapshot()
            session.expected_fingerprint = _account_fingerprint(snapshot)
            session.account_epoch = int(snapshot.get("account_epoch", 1))
        except (sqlite3.Error, OSError, RuntimeError):
            pass

    def _high_trade_id(self) -> int:
        return max(
            (int(item["id"]) for item in self.account.snapshot()["trades"]), default=0
        )

    def _validate_sell_locked(self, symbol: str, quantity: float, price: float) -> None:
        amount = _finite(quantity)
        fill = _finite(price)
        if amount is None or amount <= 0 or amount > 1_000_000:
            raise BotValidationError("Simulated sell quantity failed bot validation.")
        if fill is None or fill <= 0:
            raise BotValidationError("Simulated sell price failed bot validation.")
        snapshot = self.account.snapshot()
        position = next((item for item in snapshot["positions"] if item["symbol"] == symbol), None)
        if position is None or float(position["quantity"]) + 1e-9 < amount:
            raise BotValidationError("The virtual position is too small for this simulated sell.")

    def _capture_new_trades_locked(self, before_id: int) -> list[dict[str, Any]]:
        snapshot = self.account.snapshot()
        fresh = [item for item in snapshot["trades"] if int(item["id"]) > int(before_id)]
        if fresh and self._session is not None:
            self._session.high_trade_id = max(
                self._session.high_trade_id or 0,
                max(int(item["id"]) for item in fresh),
            )
        # The fingerprint is re-baselined only after our own successful order.
        self._mark_expected_locked(self._session)
        return fresh

    def _make_trade_record_locked(
        self,
        trade: dict[str, Any],
        *,
        explanation: str,
        candle_time: str | None,
    ) -> BotTradeRecord:
        record = BotTradeRecord(
            id=self._next_trade_record_id,
            time=str(trade["time"]),
            symbol=str(trade["symbol"]),
            side=str(trade["side"]),  # type: ignore[arg-type]
            quantity=float(trade["quantity"]),
            price=float(trade["price"]),
            realized_pnl=(
                None if trade.get("realized_pnl") is None else float(trade["realized_pnl"])
            ),
            explanation=explanation,
            candle_time=candle_time,
        )
        self._next_trade_record_id += 1
        return record

    def _evaluate_exits_locked(
        self,
        analysis: dict[str, Any],
        evidence: list[Any],
        latest_close: float,
        candle_time: str,
        source: str,
    ) -> None:
        session = self._session
        if session is None or not session.owned:
            return
        if self._ownership_uncertain_locked(session, self.account.snapshot()):
            return
        reasons = evaluate_exit_signal(analysis, evidence, latest_close)
        if not reasons:
            return
        for symbol, owned_quantity in list(session.owned.items()):
            if session.entry_candle.get(symbol) == candle_time:
                continue  # never reverse a trade on the same candle as entry
            if symbol != session.symbol:
                continue
            try:
                self._validate_sell_locked(symbol, owned_quantity, latest_close)
                before_id = session.high_trade_id or 0
                self.account.sell(symbol, owned_quantity, latest_close)
                realized = self._reduce_bot_position_locked(
                    session, symbol, owned_quantity, latest_close
                )
                fresh = self._capture_new_trades_locked(before_id)
                for trade in fresh:
                    explanation = (
                        "Exit recorded because "
                        + "; ".join(reasons)
                        + f" Bot-attributable realized P/L was {realized:+.2f}. "
                        + BOT_DISCLAIMER
                    )
                    record = self._make_trade_record_locked(
                        trade, explanation=explanation, candle_time=candle_time
                    )
                    session.exits.append(record)
                    self._log_locked(
                        "exit",
                        f"Simulated exit recorded for {symbol}.",
                        symbol=symbol,
                        interval=session.interval,
                        candle_time=candle_time,
                        source=source,
                        reasons=[*reasons, BOT_DISCLAIMER],
                    )
                session.owned.pop(symbol, None)
                session.entry_candle.pop(symbol, None)
            except (PaperTradingError, MarketDataError, BotValidationError, sqlite3.Error, OSError, RuntimeError) as error:
                self._log_locked(
                    "rejection",
                    f"Simulated exit for {symbol} was rejected: {error}",
                    symbol=symbol,
                    interval=session.interval,
                    candle_time=candle_time,
                    source=source,
                )

    def _open_entry_locked(
        self,
        decision: SignalDecision,
        candle_time: str,
        source: str,
    ) -> None:
        session = self._session
        if session is None:
            return
        snapshot = self.account.snapshot()
        symbol = session.symbol
        price = session.last_price
        cash = float(snapshot["cash"])

        if len(session.owned) >= MAX_OPEN_POSITIONS:
            self._reject_entry_locked(
                "The maximum number of open bot positions was reached.",
                candle_time,
                source,
            )
            return
        if len(session.entries) >= MAX_ENTRIES_PER_SESSION:
            self._reject_entry_locked(
                "The maximum number of entries for this session was reached.",
                candle_time,
                source,
            )
            return
        if any(item["symbol"] == symbol for item in snapshot["positions"]):
            self._reject_entry_locked(
                f"A virtual position in {symbol} is already open, so overlap was avoided.",
                candle_time,
                source,
            )
            return
        if session.last_entry_clock is not None and self._clock() - session.last_entry_clock < COOLDOWN_SECONDS:
            self._reject_entry_locked(
                f"The {COOLDOWN_SECONDS:.0f}-second cooldown between entries is active.",
                candle_time,
                source,
            )
            return

        fill_price = _finite(price)
        if fill_price is None or fill_price <= 0:
            self._reject_entry_locked(
                "The latest close was invalid, so no simulated buy was validated.",
                candle_time,
                source,
            )
            return
        quantity = round(TARGET_NOTIONAL / fill_price, 6)
        cost = quantity * fill_price
        if quantity <= 0 or quantity > 1_000_000 or cost > cash:
            self._reject_entry_locked(
                "The simulated buy failed quantity/cash validation before submission.",
                candle_time,
                source,
            )
            return

        before_id = session.high_trade_id or 0
        try:
            self.account.buy(symbol, quantity, fill_price)
        except (
            PaperTradingError,
            MarketDataError,
            sqlite3.Error,
            OSError,
            RuntimeError,
        ) as error:
            self._reject_entry_locked(
                f"The simulated buy was rejected: {_safe_detail(error)}",
                candle_time,
                source,
            )
            return

        capture_failed = False
        try:
            fresh = self._capture_new_trades_locked(before_id)
        except (sqlite3.Error, OSError, RuntimeError) as error:
            capture_failed = True
            # The virtual order may already exist. Reconcile from the persisted
            # account so the bot does not lose ownership of a real paper position.
            try:
                snapshot_after = self.account.snapshot()
                fresh = [
                    item
                    for item in snapshot_after["trades"]
                    if int(item["id"]) > before_id
                ]
                self._mark_expected_locked(session)
            except (sqlite3.Error, OSError, RuntimeError):
                fresh = []
            if not any(
                str(item.get("symbol")) == symbol and str(item.get("side")) == "buy"
                for item in fresh
            ):
                self._pause_locked(
                    "The simulated buy was recorded but its trade record could not be "
                    "verified; the bot stopped safely instead of losing position "
                    f"accounting. Validation detail: {_safe_detail(error)}",
                    session=session,
                )
                return

        buy_trades = [
            trade for trade in fresh
            if str(trade.get("symbol")) == symbol and str(trade.get("side")) == "buy"
        ]
        if not buy_trades:
            self._pause_locked(
                "The simulated buy completed but the bot could not identify its trade "
                "record; new entries are paused to protect virtual position accounting.",
                session=session,
            )
            return

        # Record ownership before building the activity log. If history logging
        # fails, the bot can still manage the paper position and its risk limit.
        session.owned[symbol] = quantity
        session.owned_cost[symbol] = session.owned_cost.get(symbol, 0.0) + cost
        session.entry_candle[symbol] = candle_time
        session.last_entry_clock = self._clock()
        session.last_entry_time = self._utc_now()
        if capture_failed:
            self._log_locked(
                "entry",
                "The simulated buy was verified from the persisted account after trade "
                "capture was temporarily unavailable.",
                symbol=symbol,
                interval=session.interval,
                candle_time=candle_time,
                source=source,
            )
        session.high_trade_id = max(
            session.high_trade_id or 0,
            max(int(trade["id"]) for trade in buy_trades),
        )

        explanation = (
            f"Entry recorded after {decision.score}/{TOTAL_SIGNAL_CHECKS} deterministic checks agreed: "
            + "; ".join(decision.checks)
            + " Fills use the latest selected-chart close with no fees or slippage. "
            + BOT_DISCLAIMER
        )
        try:
            for trade in buy_trades:
                record = self._make_trade_record_locked(
                    trade, explanation=explanation, candle_time=candle_time
                )
                session.entries.append(record)
                self._log_locked(
                    "entry",
                    f"Simulated buy recorded for {symbol} at ${fill_price:,.2f}.",
                    symbol=symbol,
                    interval=session.interval,
                    candle_time=candle_time,
                    source=source,
                    reasons=[*decision.checks, BOT_DISCLAIMER],
                )
        except (TypeError, ValueError, KeyError, RuntimeError) as error:
            self._log_locked(
                "error",
                "The simulated buy was recorded, but bot activity history is incomplete: "
                + _safe_detail(error),
                symbol=symbol,
                interval=session.interval,
                candle_time=candle_time,
                source=source,
            )
            self._pause_locked(
                "The bot stopped after a virtual entry because its activity history "
                "could not be completed. The paper position remains tracked for risk.",
                session=session,
            )

    def _reject_entry_locked(self, reason: str, candle_time: str, source: str) -> None:
        session = self._session
        if session is None:
            return
        session.rejections += 1
        self._log_locked(
            "rejection",
            reason,
            symbol=session.symbol,
            interval=session.interval,
            candle_time=candle_time,
            source=source,
            reasons=[_FRESHNESS_NOTE, BOT_DISCLAIMER],
        )

    def _log_locked(
        self,
        activity_type: str,
        message: str,
        *,
        symbol: str | None = None,
        interval: str | None = None,
        candle_time: str | None = None,
        source: str = "none",
        provider_status: str = "none",
        provider_error: str | None = None,
        reasons: list[str] | None = None,
    ) -> None:
        normalized_source = source if source in {"live", "demo"} else "none"
        normalized_status = (
            provider_status
            if provider_status in {"ok", "fallback", "unavailable", "none"}
            else "none"
        )
        entry = BotActivity(
            id=self._next_activity_id,
            time=self._utc_now(),
            type=activity_type,  # type: ignore[arg-type]
            message=message,
            symbol=symbol,
            interval=interval,
            candle_time=candle_time,
            source=normalized_source,  # type: ignore[arg-type]
            provider_status=normalized_status,  # type: ignore[arg-type]
            provider_error=_safe_detail(provider_error) if provider_error else None,
            reasons=[str(item) for item in (reasons or [])],
        ).model_dump()
        self._next_activity_id += 1
        self._activity.append(entry)
        if len(self._activity) > MAX_ACTIVITY_RECORDS:
            del self._activity[: len(self._activity) - MAX_ACTIVITY_RECORDS]

    def _session_record_locked(self, session: _Session) -> BotSessionRecord:
        return BotSessionRecord(
            id=session.id,
            status=session.status,  # type: ignore[arg-type]
            symbol=session.symbol,
            interval=session.interval,
            range=session.range,
            source=session.source,  # type: ignore[arg-type]
            started_at=session.started_at,
            stopped_at=session.stopped_at,
            starting_balance=session.starting_equity,
            starting_equity=session.starting_equity,
            current_cash=session.current_cash,
            current_equity=session.current_equity,
            session_pnl=session.session_pnl,
            realized_pnl=session.realized_pnl,
            unrealized_pnl=session.unrealized_pnl,
            max_session_loss=session.max_session_loss,
            stop_policy=session.stop_policy,  # type: ignore[arg-type]
            stop_reason=session.stop_reason,
            entries=len(session.entries),
            exits=len(session.exits),
            rejections=session.rejections,
            last_price=session.last_price,
            last_candle_time=session.last_candle_time,
            provider_status=session.provider_status,  # type: ignore[arg-type]
            provider_error=session.provider_error,
            last_source_change=session.last_source_change,
            latest_candle_complete=session.latest_candle_complete,
        )

    def _response_locked(self, info: dict[str, Any] | None = None) -> BotStatusResponse:
        if info is None:
            info = self._sync_metrics_locked()
        account_snapshot = (
            info["snapshot"]
            if info and "snapshot" in info
            else self.account.snapshot()
        )
        account = PaperAccountResponse(**account_snapshot)
        session = self._session
        activity = [BotActivity(**item) for item in self._activity[-40:]]
        account_realized = (
            float(account_snapshot["total_realized_pnl"])
        )
        account_unrealized = sum(
            float(item["unrealized_pnl"]) for item in account_snapshot["positions"]
        )
        return BotStatusResponse(
            status=self._status,
            settings=BotSettings(
                max_session_loss=self._settings.max_session_loss,
                stop_policy=self._settings.stop_policy,  # type: ignore[arg-type]
            ),
            session=self._session_record_locked(session) if session else None,
            account=account,
            current_symbol=session.symbol if session else None,
            current_interval=session.interval if session else None,
            current_range=session.range if session else None,
            starting_balance=session.starting_equity if session else None,
            current_equity=(
                float(info["equity"])
                if info and "equity" in info
                else float(account_snapshot["total_equity"])
            ),
            session_pnl=info["pnl"] if info and "pnl" in info else None,
            realized_pnl=info["realized"] if info and "realized" in info else None,
            unrealized_pnl=info["unrealized"] if info and "unrealized" in info else None,
            account_pnl=(
                float(info["account_pnl"])
                if info and "account_pnl" in info
                else account_realized + account_unrealized
            ),
            account_realized_pnl=(
                float(info["account_realized"])
                if info and "account_realized" in info
                else account_realized
            ),
            account_unrealized_pnl=(
                float(info["account_unrealized"])
                if info and "account_unrealized" in info
                else account_unrealized
            ),
            open_positions=account.positions,
            completed_trades=session.exits if session else [],
            activity=activity,
            stop_reason=session.stop_reason if session else None,
            data_source=session.source if session else "none",  # type: ignore[arg-type]
            provider_status=session.provider_status if session else "none",  # type: ignore[arg-type]
            provider_error=session.provider_error if session else None,
            last_source_change=session.last_source_change if session else None,
            latest_candle_complete=session.latest_candle_complete if session else None,
            risk_notes=list(BOT_RISK_NOTES),
            disclaimer=BOT_DISCLAIMER,
        )


def _validate_loss_limit(value: Any) -> float:
    number = _finite(value)
    rounded = None if number is None else round(number, 2)
    if rounded not in ALLOWED_LOSS_LIMITS:
        raise BotValidationError(
            "Maximum session loss must be one of $1.00, $1.25, or $1.50 virtual dollars."
        )
    return float(rounded)


def _validate_stop_policy(value: Any) -> str:
    policy = str(value)
    if policy not in ("close_positions", "keep_positions"):
        raise BotValidationError(
            "Stop policy must be 'close_positions' or 'keep_positions'."
        )
    return policy


# One in-process bot. Creating it does not touch the persisted virtual account.
bot = AutomatedPaperTradingService()
