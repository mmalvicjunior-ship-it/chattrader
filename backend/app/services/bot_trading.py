"""Deterministic educational automated paper trading.

This service is a thin coordinator around the existing market-data service,
analysis engine, and persistent virtual paper account. It never connects to a
broker, never uses real money, and never bypasses ``PaperTradingAccount`` order
validation.

Strategy summary (all decisions are rule based and repeatable):
* Long-only entries on the selected symbol/timeframe.
* Require at least 30 valid, reasonably fresh candles.
* Hard blockers: a bearish pattern in the latest three candles, high volatility,
  a non-uptrend classification, or insufficient indicator values. Mixed
  (conflicting) evidence is a score deduction that withholds the agreement
  confirmation, not an automatic veto.
* A bullish entry needs at least 7 of 9 transparent checks to agree.
* Fill price is the latest close of the selected chart; fees and slippage are
  not simulated.
* One open bot position, 4 entries per session, one entry per symbol, and a
  60-second cooldown between entries.
* One evaluation per candle; repeated processing of the same candle cannot
  create another order.
* Automatic per-position stop-loss/take-profit on completed closes: stop
  −1.0% and target +2.0% from the entry fill (2R on the $100 notional). The
  stop sits inside every session loss limit ($1.00–$1.50), so a completed
  candle through the level exits as a stop-loss first; a candle that gaps
  through it exits at that candle's close. The marked loss limit still
  applies independently via the live mark between candles.
* A marked-to-market loss limit based only on bot-attributable P/L (default
  $1.50) pauses new entries, requires a manual restart, and can close only
  bot-managed virtual quantity. Manual paper-trading P/L never hides bot losses
  or triggers the bot stop.
* Lifecycle state (session, settings, activity, processed candle, bot-owned
  quantities) is persisted beside the paper ledger, so START survives browser
  close and a backend restart recovers the same session without duplicating
  trades. For the separate-worker deployment (``run_bot_worker.py`` with
  ``BOT_EXECUTION_MODE=external`` on the API), a durable per-account lease
  plus compare-and-swap saves guarantee exactly one worker owns an account;
  the legacy in-process mode still requires a single backend process.
* Bounded self-correction: two consecutive losing bot exits tighten the entry
  threshold by one check and pause new entries for a few candles while the
  strategy keeps reassessing completed candles. A profitable exit relaxes the
  level by one. Corrections only ever tighten within the existing controls;
  the loss limit and risk stop are never loosened or bypassed.

The loss limit is an educational control, not a guarantee: gaps, delayed data,
and the no-slippage simulation can produce different results in real markets.
"""

from __future__ import annotations

import copy
import math
import os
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
    latest_candle_is_stale,
    normalize_provider,
    normalize_symbol,
    validate_interval,
    validate_range,
)
from app.integrations.provider_registry import get_provider, resolve_market_symbol
from app.models.schemas import (
    BotActivity,
    BotHistoryResponse,
    BotSignalRecord,
    BotSessionRecord,
    BotSettings,
    BotStatus,
    BotStatusResponse,
    BotStopPolicy,
    BotTradeRecord,
    PaperAccountResponse,
)
from app.services.analysis_service import build_analysis
from app.services.database import PostgresError
from app.services.evidence_service import build_evidence_items
from app.services.paper_storage import (
    acquire_bot_lease,
    load_bot_state_record,
    release_bot_lease,
    renew_bot_lease,
    save_bot_state,
    utc_now,
)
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
# Per-position price exits evaluated on completed-candle closes only. The
# 1.0% stop-loss ($1.00 on the $100 target notional) sits at or inside every
# selectable session loss limit ($1.00–$1.50), so a completed close through
# the level exits as a stop-loss before the marked loss limit needs to act;
# the 2.0% take-profit is a symmetric 2R target. A candle gapping through a
# level exits at that candle's close (no slippage is simulated and the fill
# is never pretended to be the level price itself).
STOP_LOSS_PCT = 0.01
TAKE_PROFIT_PCT = 0.02
MAX_ACTIVITY_RECORDS = 120
MAX_SESSION_RECORDS = 20
MAX_CONSECUTIVE_DATA_FAILURES = 2
MIN_SIGNAL_SCORE = 7
TOTAL_SIGNAL_CHECKS = 9
BOT_SHUTDOWN_JOIN_SECONDS = 20.0

# Separate-worker coordination. A worker process that owns an account's bot
# holds a durable lease (bot_state.owner_id, schema v5) so exactly one worker
# can trade for that account; payload saves are compare-and-swap on
# state_version so a stale writer cannot overwrite a newer STOP intent. The
# API process runs with BOT_EXECUTION_MODE=external: it only writes durable
# START/STOP/settings intent and never spawns the trading thread.
BOT_LEASE_TTL_SECONDS = 30.0
BOT_LEASE_RENEW_SECONDS = 10.0


def _env_manages_worker_thread() -> bool:
    return (os.getenv("BOT_EXECUTION_MODE") or "").strip().lower() != "external"

# Bounded self-correction. Two consecutive losing bot exits trigger one level
# of tightening (entry threshold +1 check, capped at the available checks)
# plus a short candle-count pause on new entries. Levels are capped and only
# ever tighten; the session loss limit is never changed by a correction.
MAX_CORRECTION_LEVEL = 2
CORRECTION_LOSS_STREAK_TRIGGER = 2
CORRECTION_PAUSE_CANDLES = {1: 2, 2: 3}

# Timestamps from a public provider can differ slightly from the local clock.
# A candle newer than this tolerance is rejected as future-dated instead of
# being treated as a valid completed bar. The same tolerance is used by the
# conservative candle-completion check in the market-data layer.
BOT_CLOCK_SKEW_TOLERANCE = CANDLE_COMPLETION_TOLERANCE

ACTIVE_STATUSES = frozenset({"Starting", "Running", "Paused"})
STOPPABLE_STATUSES = frozenset(
    {
        "Starting",
        "Running",
        "Paused",
        "Risk Limit Reached",
        "Stopping",
        "Error",
    }
)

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
    "Automatic stop-loss (−1.0%) and take-profit (+2.0%) exits apply on completed-candle closes; a gap through a level fills at the candle close.",
    "Bot state is persisted with the virtual account and recovered after a backend restart. In the separate-worker deployment a durable per-account lease ensures only one worker trades for an account.",
]

_FRESHNESS_NOTE = (
    "No trade is placed when candles are missing, stale, invalid, or when the indicator "
    "history is too short. Mixed or low-confidence signals are explained and scored; they "
    "withhold confirmation rather than overriding the documented safety blockers."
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
    hard_blockers: list[str]
    informational_signals: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    available_checks: int = TOTAL_SIGNAL_CHECKS
    required_score: int = MIN_SIGNAL_SCORE
    volume_status: str = "unknown"
    decision_reason: str = ""

    @property
    def blockers(self) -> list[str]:
        """Backward-compatible alias for the safety vetoes."""
        return self.hard_blockers

    @property
    def reasons(self) -> list[str]:
        return [
            *self.hard_blockers,
            *self.informational_signals,
            *self.checks,
            *self.notes,
        ]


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
    provider: str = "deriv"
    status: str = "Starting"
    source: str = "none"
    stopped_at: str | None = None
    stop_reason: str | None = None
    error: str | None = None
    current_cash: float | None = None
    current_equity: float | None = None
    realized_pnl: float | None = None
    unrealized_pnl: float | None = None
    session_pnl: float | None = None
    last_price: float | None = None
    last_price_source: str = "none"
    last_candle_time: str | None = None
    last_evaluated_at: str | None = None
    last_signal: BotSignalRecord | None = None
    recent_signals: list[BotSignalRecord] = field(default_factory=list)
    # Separate read-only live mark for unrealized P/L and risk display. Entry and
    # exit decisions continue to use completed candles only.
    last_mark_price: float | None = None
    last_mark_source: str = "none"
    last_mark_at: str | None = None
    last_mark_candle_time: str | None = None
    last_mark_error: str | None = None
    provider_status: str = "none"
    provider_error: str | None = None
    last_source_change: str | None = None
    latest_candle_complete: bool | None = None
    processed_candle: str | None = None
    duplicate_notified: bool = False
    failure_streak: int = 0
    # A provider outage pauses entries but keeps the worker retrying. When a
    # genuinely fresh, validated frame arrives the same session resumes Running
    # without requiring a manual stop/start.
    data_paused: bool = False
    # A deliberate user pause: evaluation stays blocked (including the
    # data-pause auto-resume) until the user resumes or stops. Persisted
    # additively; older payloads without it default to False.
    manual_paused: bool = False
    high_trade_id: int | None = None
    last_entry_clock: float | None = None
    last_entry_time: str | None = None
    rejections: int = 0
    # Bounded self-correction state (persisted with the session).
    correction_level: int = 0
    consecutive_losing_exits: int = 0
    correction_pause_candles_remaining: int = 0
    last_correction_reason: str | None = None
    owned: dict[str, float] = field(default_factory=dict)
    owned_cost: dict[str, float] = field(default_factory=dict)
    # Per-symbol automatic price exits set at entry (−1.0% / +2.0% by default)
    # and cleared when the bot position fully closes. Persisted additively;
    # older payloads without them default to {} and simply never trigger.
    stop_loss: dict[str, float] = field(default_factory=dict)
    take_profit: dict[str, float] = field(default_factory=dict)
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
    if latest_candle_is_stale(frame, interval, now=reference, skew=skew):
        raise BotValidationError("The latest candle appears stale; no simulated order was submitted.")


def evaluate_signal(
    analysis: dict[str, Any],
    evidence: list[Any],
    latest_close: float,
    *,
    required_score_bonus: int = 0,
) -> SignalDecision:
    """Apply the documented, deterministic entry rules to one analysis result.

    Safety vetoes (hard blockers) force HOLD even when the numeric score is
    high. Every other failed check is an informational score deduction; it is
    reported transparently but does not pretend to be a safety stop.
    """
    checks: list[str] = []
    hard_blockers: list[str] = []
    informational: list[str] = []
    notes: list[str] = []

    trend = str(_field(analysis.get("trend"), "direction", "sideways"))
    if trend == "uptrend":
        checks.append("Trend classification is an uptrend in past data.")
    else:
        hard_blockers.append(f"Trend is {trend}, not an uptrend.")

    ma_series = analysis.get("moving_averages") or {}
    ma_names = list(ma_series)[:2]
    short_ma = _last_value(ma_series[ma_names[0]]) if len(ma_names) == 2 else None
    long_ma = _last_value(ma_series[ma_names[1]]) if len(ma_names) == 2 else None
    if short_ma is None or long_ma is None:
        hard_blockers.append("Moving-average readings are unavailable.")
    else:
        if latest_close > short_ma:
            checks.append("Latest close is above the short moving average.")
        else:
            informational.append(
                "Latest close is not above the short moving average."
            )
        if short_ma > long_ma:
            checks.append("Short moving average is above the long moving average.")
        else:
            informational.append(
                "Short moving average is not above the long moving average."
            )

    rsi_value = _last_value(analysis.get("rsi"))
    if rsi_value is None:
        hard_blockers.append("RSI is unavailable.")
    elif 45.0 <= rsi_value <= 65.0:
        checks.append(f"RSI is {rsi_value:.1f}, inside the 45-65 range.")
    else:
        informational.append(f"RSI is {rsi_value:.1f}, outside the 45-65 range.")

    histogram = _last_value((analysis.get("macd") or {}).get("histogram"))
    if histogram is None:
        hard_blockers.append("MACD histogram is unavailable.")
    elif histogram > 0:
        checks.append("MACD histogram is positive in the latest reading.")
    else:
        informational.append("MACD histogram is not positive.")

    volume = analysis.get("volume") or {}
    volume_observation = str(_field(volume, "observation", "") or "").lower()
    volume_text = f"{volume_observation} {_field(volume, 'price_relation', '')}".lower()
    volume_unavailable = volume_observation == "unavailable" or (
        _field(volume, "relative_volume") is None
        and _field(volume, "volume_ma") is None
        and volume_observation not in {"above_average", "unusually_high", "normal", "below_average", "unusually_low"}
    )
    volume_status = "unknown"
    if volume_unavailable:
        # Some genuine public feeds (for example Deriv's synthetic indices)
        # publish zero volume. Missing volume must not be treated as a failed
        # confirmation forever; it is excluded from the denominator instead of
        # being fabricated or silently counted against the strategy.
        volume_status = "unavailable"
        notes.append(
            "Volume is unavailable from this provider, so volume confirmation was "
            "excluded from the score denominator and pass threshold. It is not "
            "treated as confirmed and no volume value was invented."
        )
    elif volume_observation in ("above_average", "unusually_high") and "rose" in volume_text:
        volume_status = "confirmed"
        checks.append("Volume was above average while price rose in past data.")
    else:
        volume_status = "not_confirmed"
        informational.append(
            "Volume was available but did not confirm a price rise with "
            "above-average volume."
        )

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
        hard_blockers.append(
            f"Bearish candle pattern present: {', '.join(bearish_patterns)}."
        )
    elif bullish_patterns:
        checks.append(f"Bullish candle pattern observed: {', '.join(bullish_patterns)}.")
    else:
        checks.append("No bearish candle pattern appeared in the latest three candles.")

    volatility = str(_field(analysis.get("volatility"), "classification", "insufficient"))
    if volatility in ("low", "moderate"):
        checks.append(f"Volatility is classified as {volatility} for this interval.")
    else:
        hard_blockers.append(
            f"Volatility is {volatility}; uncertain conditions are skipped."
        )

    evidence_categories = [_field(item, "category") for item in (evidence or [])]
    bullish_count = evidence_categories.count("bullish")
    bearish_count = evidence_categories.count("bearish")
    if "conflicting" in evidence_categories:
        # Mixed evidence is a caution, not an automatic veto. The safety checks
        # above already require an uptrend, aligned averages, positive momentum,
        # a non-bearish candle pattern, and calm volatility. Treating "any
        # bullish and any bearish observation coexist" as a hard stop made valid
        # uptrends structurally impossible to trade on real synthetic-index data
        # (a conflict appears in the overwhelming majority of windows), so the
        # agreement confirmation is withheld and counted as a deduction instead.
        notes.append(
            "Bullish-leaning and bearish-leaning observations coexist, so the "
            "agreement confirmation is withheld. This is a score deduction, not a "
            "hard safety stop; the other safety checks still apply."
        )
        informational.append(
            f"Evidence is mixed ({bullish_count} bullish vs {bearish_count} bearish "
            "observations), so the agreement check was not awarded."
        )
    elif bullish_count < 2:
        informational.append(
            f"Only {bullish_count} bullish evidence item(s) were available."
        )
    else:
        checks.append(f"{bullish_count} bullish evidence items agree without conflict.")

    available_checks = TOTAL_SIGNAL_CHECKS - 1 if volume_unavailable else TOTAL_SIGNAL_CHECKS
    # Keep the documented 7-of-9 proportion without making an unavailable
    # provider field impossible to satisfy. With 8 available checks the
    # threshold is 6; with all 9 it remains 7.
    # Bounded self-correction may raise (never lower) the entry threshold by a
    # capped bonus, so a recovering strategy must clear a stricter bar. The
    # bonus can never exceed the checks actually available.
    bonus = max(0, min(MAX_CORRECTION_LEVEL, int(required_score_bonus or 0)))
    base_required = round(MIN_SIGNAL_SCORE * available_checks / TOTAL_SIGNAL_CHECKS)
    required_score = max(1, min(available_checks, base_required + bonus))
    qualifies = not hard_blockers and len(checks) >= required_score

    if qualifies:
        decision_reason = (
            f"BUY: {len(checks)} of {available_checks} available checks passed "
            f"(minimum {required_score}) and no hard safety blocker is present."
        )
    elif hard_blockers:
        decision_reason = (
            "HOLD: hard safety blocker(s): " + "; ".join(hard_blockers[:3])
        )
        if len(hard_blockers) > 3:
            decision_reason += f"; and {len(hard_blockers) - 3} more"
        if len(checks) < required_score:
            decision_reason += (
                f". The score {len(checks)}/{available_checks} is also below the "
                f"{required_score} required."
            )
    else:
        decision_reason = (
            f"HOLD: score {len(checks)}/{available_checks} is below the required "
            f"{required_score}; no hard safety blocker is present."
        )
        if informational:
            detail = "; ".join(informational[:2])
            more = len(informational) - 2
            decision_reason += f" Main deductions: {detail}"
            decision_reason += f"; and {more} more." if more > 0 else "."
    if volume_unavailable:
        decision_reason += (
            " Volume is unavailable from this provider and was excluded from the "
            "denominator (not treated as confirmed)."
        )
    if bonus:
        decision_reason += (
            f" Self-correction level {bonus} raised the entry threshold by "
            f"{bonus} check(s); the session loss limit is unchanged."
        )
    return SignalDecision(
        action="buy" if qualifies else "hold",
        score=len(checks),
        checks=checks,
        hard_blockers=hard_blockers,
        informational_signals=informational,
        notes=notes,
        available_checks=available_checks,
        required_score=required_score,
        volume_status=volume_status,
        decision_reason=decision_reason,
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


def stop_loss_level(entry_price: float) -> float:
    """Stop-loss price for one bot entry fill (−1.0% by default)."""
    entry = _finite(entry_price)
    if entry is None or entry <= 0:
        raise BotValidationError("Entry price must be positive to set a stop-loss level.")
    return entry * (1.0 - STOP_LOSS_PCT)


def take_profit_level(entry_price: float) -> float:
    """Take-profit price for one bot entry fill (+2.0% by default)."""
    entry = _finite(entry_price)
    if entry is None or entry <= 0:
        raise BotValidationError("Entry price must be positive to set a take-profit level.")
    return entry * (1.0 + TAKE_PROFIT_PCT)


def evaluate_price_exit(
    latest_close: float,
    stop_loss: float | None,
    take_profit: float | None,
) -> str | None:
    """Return the reason to close at this completed close, or ``None``.

    Price levels are hard exits evaluated before indicator-based exits: a
    completed close at/below the stop-loss (or at/above the take-profit)
    closes the position at that close. A gap through a level therefore fills
    at the candle close, never at the (possibly untraded) level itself.
    Missing/invalid levels simply do not trigger; entries made before these
    levels existed keep working via the indicator exits and the loss limit.
    """
    close = _finite(latest_close)
    if close is None or close <= 0:
        return None
    stop = _finite(stop_loss)
    if stop is not None and stop > 0 and close <= stop:
        return (
            f"Stop-loss triggered: latest completed close {close:.6g} is at or "
            f"below the stop-loss {stop:.6g} (−{STOP_LOSS_PCT * 100:.1f}% from "
            "entry). The position was closed at the candle close; a gap "
            "through the level fills at the close, not the level."
        )
    target = _finite(take_profit)
    if target is not None and target > 0 and close >= target:
        return (
            f"Take-profit triggered: latest completed close {close:.6g} is at "
            f"or above the take-profit {target:.6g} (+{TAKE_PROFIT_PCT * 100:.1f}% "
            "from entry). The position was closed at the candle close."
        )
    return None


def _validate_market_selection(provider_id: str, symbol: str) -> None:
    """Reject provider/symbol pairs the registry cannot serve.

    The registry owns the curated symbol universe. Checking it here keeps an
    invalid selection from creating a bot session or background worker that
    would only fail repeatedly during polling.
    """
    if resolve_market_symbol(provider_id, symbol) is not None:
        return
    try:
        descriptor = get_provider(provider_id).descriptor
    except KeyError as error:
        raise BotValidationError(
            f"Provider '{provider_id}' is not registered. Choose a supported provider."
        ) from error
    supported = list(descriptor.supported_symbols)
    examples = ", ".join(supported[:6]) if supported else "none"
    suffix = "..." if len(supported) > 6 else ""
    raise BotValidationError(
        f"{descriptor.name} ({provider_id}) does not support symbol {symbol}. "
        f"Choose a symbol from this provider's curated market list "
        f"(for example: {examples}{suffix}) or select a provider that supports {symbol}."
    )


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
        worker_id: str | None = None,
        manage_worker_thread: bool | None = None,
    ) -> None:
        """Create a bot service for one paper account.

        ``manage_worker_thread`` defaults to the ``BOT_EXECUTION_MODE`` env
        (external = API-only intent writer, no thread). ``worker_id`` marks a
        dedicated worker process: it must hold the durable per-account lease
        before recovering/trading, and its saves are CAS-guarded. With neither
        (the historical in-process default) behaviour is unchanged.
        """
        self.account = account if account is not None else paper_account
        self._poll_seconds = max(0.01, float(poll_seconds))
        self._stop_join_seconds = max(0.0, float(stop_join_seconds))
        self._clock = clock
        self._utc_now = utc_now_fn
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._worker: _Worker | None = None
        self._status: BotStatus = "Stopped"
        self._error: str | None = None
        self._settings = _Settings()
        self._session: _Session | None = None
        self._sessions: list[_Session] = []
        self._activity: list[dict[str, Any]] = []
        self._next_activity_id = 1
        self._next_session_number = 1
        self._next_trade_record_id = 1
        # Persistence identity mirrors the paper account's own storage scope,
        # so bot state lives beside (and only beside) its owner's ledger.
        self._pg = bool(getattr(self.account, "_pg", False))
        self._bot_user_id = (
            int(getattr(self.account, "user_id", 0) or 0) if self._pg else 0
        )
        self._bot_namespace = str(
            getattr(self.account, "namespace", "paper") or "paper"
        )
        self._bot_db_path = None if self._pg else getattr(self.account, "db_path", None)
        # Set by shutdown(): the thread exits for process teardown but the
        # durable desired state is preserved for recovery on the next start.
        self._shutdown_preserve_desired = False
        self._worker_id = str(worker_id) if worker_id else None
        self._manage_worker_thread = (
            _env_manages_worker_thread()
            if manage_worker_thread is None
            else bool(manage_worker_thread)
        )
        # CAS/lease coordination is active only in the distributed deployment
        # (dedicated worker, or API with BOT_EXECUTION_MODE=external). The
        # legacy single-process path keeps unconditional saves exactly.
        self._coordination = bool(self._worker_id) or not self._manage_worker_thread
        self._lease_owned = False
        self._lease_lost = False
        self._last_lease_renew_monotonic = 0.0
        self._persisted_version = 0
        self._load_persisted_state()

    # ------------------------------------------------------------------
    # Durable bot state (settings, session, activity, dedup markers)
    # ------------------------------------------------------------------
    @staticmethod
    def _jsonable_value(value: Any) -> Any:
        if hasattr(value, "model_dump"):
            return value.model_dump()
        if isinstance(value, dict):
            return {str(k): AutomatedPaperTradingService._jsonable_value(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [AutomatedPaperTradingService._jsonable_value(v) for v in value]
        return value

    @classmethod
    def _session_to_payload(cls, session: _Session) -> dict[str, Any]:
        return {key: cls._jsonable_value(value) for key, value in vars(session).items()}

    @staticmethod
    def _tupleize(value: Any) -> Any:
        if isinstance(value, list):
            return tuple(AutomatedPaperTradingService._tupleize(item) for item in value)
        return value

    @classmethod
    def _session_from_payload(cls, payload: Any) -> _Session | None:
        if not isinstance(payload, dict):
            return None
        allowed = set(_Session.__dataclass_fields__)
        kwargs: dict[str, Any] = {
            key: value for key, value in payload.items() if key in allowed
        }
        if kwargs.get("last_signal") is not None:
            kwargs["last_signal"] = BotSignalRecord(**kwargs["last_signal"])
        for key, model in (("recent_signals", BotSignalRecord), ("entries", BotTradeRecord), ("exits", BotTradeRecord)):
            items = kwargs.get(key) or []
            kwargs[key] = [model(**item) for item in items if isinstance(item, dict)]
        if kwargs.get("expected_fingerprint") is not None:
            kwargs["expected_fingerprint"] = cls._tupleize(kwargs["expected_fingerprint"])
        for key in ("owned", "owned_cost", "stop_loss", "take_profit"):
            raw = kwargs.get(key) or {}
            kwargs[key] = {str(k): float(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
        raw_candle = kwargs.get("entry_candle") or {}
        kwargs["entry_candle"] = (
            {str(k): str(v) for k, v in raw_candle.items()} if isinstance(raw_candle, dict) else {}
        )
        return _Session(**kwargs)

    def _state_payload_locked(self) -> dict[str, Any]:
        return {
            "version": 1,
            "status": self._status,
            "error": self._error,
            "settings": {
                "max_session_loss": self._settings.max_session_loss,
                "stop_policy": self._settings.stop_policy,
            },
            "next_activity_id": self._next_activity_id,
            "next_session_number": self._next_session_number,
            "next_trade_record_id": self._next_trade_record_id,
            "activity": list(self._activity),
            "sessions": [self._session_to_payload(item) for item in self._sessions],
            "session": self._session_to_payload(self._session) if self._session else None,
            "saved_at": self._utc_now(),
        }

    def _reset_state_in_memory(self) -> None:
        self._status = "Stopped"
        self._error = None
        self._settings = _Settings()
        self._session = None
        self._sessions = []
        self._activity = []
        self._next_activity_id = 1
        self._next_session_number = 1
        self._next_trade_record_id = 1

    def _adopt_payload_locked(
        self, payload: dict[str, Any], *, preserve_session_identity: bool = False
    ) -> bool:
        """Replace in-memory state from a durable payload (all-or-nothing)."""
        previous_session = self._session
        try:
            settings = payload.get("settings") or {}
            loss = _finite(settings.get("max_session_loss"))
            if loss is not None and round(loss, 2) in ALLOWED_LOSS_LIMITS:
                new_loss = float(round(loss, 2))
            else:
                new_loss = self._settings.max_session_loss
            new_policy = (
                str(settings["stop_policy"])
                if settings.get("stop_policy") in ("close_positions", "keep_positions")
                else self._settings.stop_policy
            )
            status = payload.get("status")
            new_status: BotStatus = status if isinstance(status, str) else "Stopped"  # type: ignore[assignment]
            activity = payload.get("activity") or []
            new_activity = [dict(item) for item in activity if isinstance(item, dict)][
                -MAX_ACTIVITY_RECORDS:
            ]
            sessions = [
                restored
                for restored in (
                    self._session_from_payload(item)
                    for item in (payload.get("sessions") or [])
                )
                if restored is not None
            ]
            parsed_session = self._session_from_payload(payload.get("session"))
        except Exception:
            self._reset_state_in_memory()
            return False
        self._settings.max_session_loss = new_loss
        self._settings.stop_policy = new_policy
        self._status = new_status
        self._error = payload.get("error")
        self._next_activity_id = max(1, int(payload.get("next_activity_id") or 1))
        self._next_session_number = max(1, int(payload.get("next_session_number") or 1))
        self._next_trade_record_id = max(1, int(payload.get("next_trade_record_id") or 1))
        self._activity = new_activity
        self._sessions = sessions[-MAX_SESSION_RECORDS:]
        if (
            preserve_session_identity
            and previous_session is not None
            and parsed_session is not None
            and parsed_session.id == previous_session.id
        ):
            previous_session.__dict__.update(parsed_session.__dict__)
            self._session = previous_session
        else:
            self._session = parsed_session
        return True

    def _load_record_locked(self) -> dict[str, Any] | None:
        try:
            return load_bot_state_record(
                self._bot_db_path,
                postgres=self._pg,
                user_id=self._bot_user_id,
                namespace=self._bot_namespace,
            )
        except Exception:
            return None

    def _persist_locked(self, *, strict: bool = False) -> bool:
        """Persist durable bot state beside this account's paper ledger.

        Best-effort by default (a storage hiccup must not crash the worker
        loop); ``strict`` re-raises so START can refuse to run unpersisted.
        After ``shutdown()`` persistence is suppressed so process teardown
        never overwrites the durable running state it must preserve. In
        coordination mode the save is a CAS on ``state_version``: on conflict
        the durable record is adopted (a newer STOP intent always wins) and
        nothing stale is written.
        """
        if self._shutdown_preserve_desired or self._lease_lost:
            return False
        if self._worker_id and not self._lease_owned:
            return False
        try:
            if self._coordination:
                saved = save_bot_state(
                    self._state_payload_locked(),
                    self._bot_db_path,
                    postgres=self._pg,
                    user_id=self._bot_user_id,
                    namespace=self._bot_namespace,
                    expected_version=self._persisted_version,
                )
                if saved:
                    self._persisted_version += 1
                    return True
                self._handle_persist_conflict_locked()
                return False
            save_bot_state(
                self._state_payload_locked(),
                self._bot_db_path,
                postgres=self._pg,
                user_id=self._bot_user_id,
                namespace=self._bot_namespace,
            )
        except Exception:
            if strict:
                raise
            return False
        return True

    def _handle_persist_conflict_locked(self) -> None:
        """Adopt the durable record after a CAS conflict; signal a worker stop."""
        record = self._load_record_locked()
        if record is None or record.get("payload") is None:
            return
        self._persisted_version = int(record.get("state_version") or 0)
        payload = record["payload"]
        if self._adopt_payload_locked(payload, preserve_session_identity=True):
            if self._worker is not None:
                self._worker.event.set()

    # ------------------------------------------------------------------
    # Durable lease + cross-process authority (separate worker deployment)
    # ------------------------------------------------------------------
    @property
    def lease_owned(self) -> bool:
        return bool(self._lease_owned)

    @property
    def worker_id(self) -> str | None:
        return self._worker_id

    @property
    def manages_worker_thread(self) -> bool:
        return bool(self._manage_worker_thread)

    def _acquire_lease_locked(self) -> bool:
        if not self._worker_id:
            return True
        try:
            acquired = acquire_bot_lease(
                self._bot_db_path,
                owner_id=self._worker_id,
                ttl_seconds=BOT_LEASE_TTL_SECONDS,
                postgres=self._pg,
                user_id=self._bot_user_id,
                namespace=self._bot_namespace,
            )
        except Exception:
            return False
        if acquired:
            self._lease_owned = True
            self._lease_lost = False
            self._last_lease_renew_monotonic = time.monotonic()
        return acquired

    def _renew_lease_locked(self, *, force: bool = False) -> bool:
        if not self._worker_id:
            return True
        if self._lease_lost or not self._lease_owned:
            return False
        now = time.monotonic()
        if not force and now - self._last_lease_renew_monotonic < BOT_LEASE_RENEW_SECONDS:
            return True
        try:
            renewed = renew_bot_lease(
                self._bot_db_path,
                owner_id=self._worker_id,
                ttl_seconds=BOT_LEASE_TTL_SECONDS,
                postgres=self._pg,
                user_id=self._bot_user_id,
                namespace=self._bot_namespace,
            )
        except Exception:
            renewed = False
        if renewed:
            self._last_lease_renew_monotonic = now
            return True
        self._lease_owned = False
        self._lease_lost = True
        if self._worker is not None:
            self._worker.event.set()
        return False

    def release_lease(self) -> None:
        """Release the durable lease if this service still owns it."""
        with self._lock:
            if self._worker_id and self._lease_owned:
                try:
                    release_bot_lease(
                        self._bot_db_path,
                        owner_id=self._worker_id,
                        postgres=self._pg,
                        user_id=self._bot_user_id,
                        namespace=self._bot_namespace,
                    )
                except Exception:
                    pass
                self._lease_owned = False

    def _lease_is_live(self, record: dict[str, Any] | None) -> bool:
        if not record or not record.get("owner_id") or not record.get("lease_expires_at"):
            return False
        try:
            expires = datetime.fromisoformat(
                str(record["lease_expires_at"]).replace("Z", "+00:00")
            )
        except ValueError:
            return False
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        return expires >= datetime.now(timezone.utc)

    def _check_durable_authority_locked(self, candle_time: str | None = None) -> bool:
        """Verify (worker mode) this worker may still trade for this session.

        Reloads the durable record: a STOP written by the API, a different
        session, an already-processed candle from another owner, or a lost
        lease all abort the order before any paper fill is submitted. A
        durable ``Stopping`` is finalised to ``Stopped`` by the lease owner.
        """
        if not self._worker_id:
            return True
        if self._lease_lost or not self._lease_owned:
            return False
        record = self._load_record_locked()
        if record is None or record.get("payload") is None:
            self._lease_lost = True
            self._lease_owned = False
            return False
        payload = record["payload"]
        self._persisted_version = int(record.get("state_version") or 0)
        durable_status = payload.get("status")
        durable_session = payload.get("session") or {}
        durable_session_id = durable_session.get("id") if isinstance(durable_session, dict) else None
        current_id = self._session.id if self._session is not None else None
        if durable_status == "Stopping" and durable_session_id == current_id:
            self._adopt_payload_locked(payload, preserve_session_identity=True)
            self._status = "Stopped"
            if self._session is not None:
                self._session.status = "Stopped"
                self._session.stopped_at = self._session.stopped_at or self._utc_now()
                self._session.stop_reason = self._session.stop_reason or "Manual stop"
                self._archive_locked()
            persisted = self._persist_locked()
            attempts = 0
            while (
                not persisted
                and attempts < 4
                and self._lease_owned
                and not self._lease_lost
            ):
                attempts += 1
                # A CAS conflict adopts the latest durable record (see
                # _handle_persist_conflict_locked): the API may have
                # re-persisted "Stopping" after this worker loaded it, so
                # the finalize write lost. Re-apply the finalization only
                # while that same stop intent still stands for this session;
                # a terminal or superseded record is never overwritten.
                if self._session is None or self._session.id != current_id:
                    break
                if self._status != "Stopping":
                    break
                self._status = "Stopped"
                self._session.status = "Stopped"
                self._session.stopped_at = (
                    self._session.stopped_at or self._utc_now()
                )
                self._session.stop_reason = (
                    self._session.stop_reason or "Manual stop"
                )
                if not any(item.id == current_id for item in self._sessions):
                    self._archive_locked()
                persisted = self._persist_locked()
            if self._worker is not None:
                self._worker.event.set()
            return False
        if durable_status not in ACTIVE_STATUSES or durable_session_id != current_id:
            self._adopt_payload_locked(payload, preserve_session_identity=True)
            if self._worker is not None:
                self._worker.event.set()
            return False
        if (
            isinstance(durable_session, dict)
            and bool(durable_session.get("manual_paused", False))
            != bool(self._session.manual_paused if self._session else False)
        ):
            # A manual pause/resume persisted by the API process: adopt it
            # (preserving the worker's session object) and block this cycle
            # so no order can slip through on stale in-memory state. The
            # loop stays alive while manually paused and re-evaluates only
            # after a durable resume.
            self._adopt_payload_locked(payload, preserve_session_identity=True)
            return False
        if (
            candle_time is not None
            and isinstance(durable_session, dict)
            and durable_session.get("processed_candle") == candle_time
            and durable_session.get("processed_candle")
            != (self._session.processed_candle if self._session else None)
        ):
            # Another owner already processed/took this candle; adopt its
            # counters so this candle is never evaluated twice.
            self._adopt_payload_locked(payload, preserve_session_identity=True)
            return False
        return self._renew_lease_locked(force=True)

    def _refresh_from_storage_locked(self) -> None:
        """External (API) mode: adopt the worker's latest durable record."""
        if self._manage_worker_thread:
            return
        record = self._load_record_locked()
        if record is None or record.get("payload") is None:
            if record is not None:
                self._persisted_version = int(record.get("state_version") or 0)
            return
        self._persisted_version = int(record.get("state_version") or 0)
        self._adopt_payload_locked(record["payload"])

    def _load_persisted_state(self) -> None:
        record = self._load_record_locked()
        if record is None:
            return
        self._persisted_version = int(record.get("state_version") or 0)
        payload = record.get("payload")
        if not payload:
            return
        if not self._adopt_payload_locked(payload):
            self._persisted_version = int(record.get("state_version") or 0)
            return
        if not self._manage_worker_thread:
            # API/external mode never spawns recovery work; the dedicated
            # worker owns (and finalises) the session lifecycle.
            return
        with self._lock:
            if self._worker_id and self._status in (
                ACTIVE_STATUSES | {"Stopping"}
            ):
                if not self._acquire_lease_locked():
                    # Another worker holds this account. Trade nothing and
                    # persist nothing; the supervisor retries after expiry.
                    return
            self._recover_after_restart()

    def _restore_entry_cooldown_after_restart(self, session: _Session) -> None:
        """Re-anchor the monotonic entry cooldown to wall-clock time."""
        if session.last_entry_clock is None:
            return
        raw = session.last_entry_time
        if not raw:
            session.last_entry_clock = None
            return
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            session.last_entry_clock = None
            return
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        elapsed = (datetime.now(timezone.utc) - parsed).total_seconds()
        if elapsed >= COOLDOWN_SECONDS:
            session.last_entry_clock = None
        elif elapsed <= 0:
            session.last_entry_clock = self._clock()
        else:
            session.last_entry_clock = self._clock() - elapsed

    def _create_worker_locked(self, session: _Session, *, start_thread: bool = True) -> _Worker:
        worker = _Worker(event=threading.Event(), session=session)
        worker.thread = threading.Thread(
            target=self._run_loop,
            args=(worker,),
            name=f"educational-paper-bot-{session.id}",
            daemon=True,
        )
        self._worker = worker
        if start_thread:
            worker.thread.start()
        return worker

    def _recover_after_restart(self) -> None:
        """Resume a durably active session exactly once, after reconciliation.

        Runs when a fresh service instance loads persisted state (backend
        restart, new process, or first request after a recycle). Stopped and
        terminal sessions stay stopped; a session interrupted mid-stop is
        finalised as Stopped. Active sessions are reconciled against the
        persisted paper account first: a reset/replaced account, uncertain
        bot ownership, or an already-breached loss limit pauses/stops safely
        instead of resuming.
        """
        session = self._session
        if session is None:
            if self._status in ACTIVE_STATUSES or self._status == "Stopping":
                self._status = "Stopped"
            return
        if self._status == "Stopping":
            self._status = "Stopped"
            session.status = "Stopped"
            session.stopped_at = session.stopped_at or self._utc_now()
            session.stop_reason = session.stop_reason or "Manual stop"
            self._archive_locked()
            self._persist_locked()
            return
        if self._status not in ACTIVE_STATUSES:
            session.status = self._status
            return
        session.status = self._status
        self._restore_entry_cooldown_after_restart(session)
        try:
            info = self._sync_metrics_locked()
        except Exception:
            return
        if info is None:
            return
        if info.get("reset_detected"):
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
        self._create_worker_locked(session)
        self._log_locked(
            "start",
            "Bot recovered after a backend restart; the persisted session resumed "
            "without duplicating any simulated order.",
            symbol=session.symbol,
            interval=session.interval,
            source=session.last_price_source,
            provider_status=session.provider_status,
            provider_error=session.provider_error,
        )
        self._persist_locked()

    # ------------------------------------------------------------------
    # Public lifecycle API
    # ------------------------------------------------------------------
    def _reconcile_worker_locked(self) -> None:
        """Resolve transient lifecycle states when the worker thread has exited.

        This keeps a page refresh from showing a permanent Starting or Stopping
        badge after the process or the background loop has already finished.
        """
        if self._shutdown_preserve_desired:
            return
        worker = self._worker
        if worker is None or worker.thread is None or worker.thread.is_alive():
            return
        if self._status == "Stopping":
            self._status = "Stopped"
            if self._session is not None:
                self._session.status = "Stopped"
                self._session.stopped_at = self._session.stopped_at or self._utc_now()
                self._archive_locked()
            self._persist_locked()
        elif self._status == "Starting":
            self._error_locked(
                "The bot worker exited before the session became ready. No further "
                "virtual order was submitted.",
                session=worker.session,
            )

    def status(self) -> BotStatusResponse:
        with self._lock:
            self._refresh_from_storage_locked()
            self._reconcile_worker_locked()
            info = self._sync_metrics_locked()
            if info and info.get("reset_detected") and not self._shutdown_preserve_desired:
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
            self._refresh_from_storage_locked()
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
            self._refresh_from_storage_locked()
            if max_session_loss is None:
                normalized_loss = self._settings.max_session_loss
            if stop_policy is None:
                normalized_policy = self._settings.stop_policy
            if self._status in ACTIVE_STATUSES or self._status == "Stopping":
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
            self._persist_locked()
            return self._response_locked()

    def start(
        self,
        *,
        symbol: str,
        interval: str = "1d",
        range_: str = "6mo",
        provider: str = "deriv",
        max_session_loss: float | None = None,
        stop_policy: str | None = None,
    ) -> BotStatusResponse:
        ticker = normalize_symbol(symbol)
        selected_interval = validate_interval(interval)
        selected_range = validate_range(range_)
        selected_provider = normalize_provider(provider)
        _validate_market_selection(selected_provider, ticker)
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
                # An explicit START after process teardown is a user action,
                # not teardown: durable state may be written again.
                self._shutdown_preserve_desired = False
                self._refresh_from_storage_locked()
                if max_session_loss is None:
                    loss_limit = self._settings.max_session_loss
                if stop_policy is None:
                    policy = self._settings.stop_policy
                current = self._session

                def selection_matches(session: _Session) -> bool:
                    return (
                        session.symbol == ticker
                        and session.interval == selected_interval
                        and session.range == selected_range
                        and session.provider == selected_provider
                        and float(session.max_session_loss) == float(loss_limit)
                        and session.stop_policy == policy
                    )

                worker_alive = bool(
                    self._worker is not None
                    and self._worker.thread is not None
                    and self._worker.thread.is_alive()
                )
                if worker_alive:
                    if (
                        self._status in ACTIVE_STATUSES
                        and current is not None
                        and selection_matches(current)
                    ):
                        # Idempotent retry (double click, retried request, or a
                        # retry after the first response timed out): the same
                        # session and worker keep running; nothing is created.
                        return self._response_locked(self._sync_metrics_locked())
                    raise BotStateError(
                        "A bot session is already active or its previous worker is still "
                        "stopping. Wait for it to exit before starting another session."
                    )
                if self._status in ACTIVE_STATUSES:
                    if current is not None and selection_matches(current):
                        if not self._manage_worker_thread:
                            # External API mode: the dedicated worker owns the
                            # thread; a retry of the same START is a no-op.
                            return self._response_locked(self._sync_metrics_locked())
                        # Same selection, but the worker thread is gone (for
                        # example after a restart that found this instance):
                        # resume the existing session instead of creating one.
                        self._restore_entry_cooldown_after_restart(current)
                        self._create_worker_locked(current)
                        self._log_locked(
                            "start",
                            "Duplicate Start Bot request matched the active persisted "
                            "session; the existing session resumed instead of creating "
                            "a duplicate.",
                            symbol=current.symbol,
                            interval=current.interval,
                        )
                        self._persist_locked()
                        return self._response_locked(self._sync_metrics_locked())
                    raise BotStateError(
                        f"The bot is already {self._status.lower()}. Stop it before starting a new session."
                    )
                if self._status == "Stopping":
                    raise BotStateError(
                        "A bot session is already active or its previous worker is still "
                        "stopping. Wait for it to exit before starting another session."
                    )
                if self._status in {"Risk Limit Reached", "Error"}:
                    previous_status = self._status
                    self._archive_locked()
                    self._log_locked(
                        "start",
                        (
                            "Manual restart requested after a risk-limit stop."
                            if previous_status == "Risk Limit Reached"
                            else "Manual restart requested after a bot error."
                        )
                        + " The previous session was preserved in history and the loss "
                        "counter now starts from the current virtual equity.",
                    )

                if self._worker_id and not self._lease_owned:
                    if not self._acquire_lease_locked():
                        raise BotStateError(
                            "Another bot worker currently owns this account's session. "
                            "Wait for its lease to expire before starting."
                        )

                previous_settings = (
                    self._settings.max_session_loss,
                    self._settings.stop_policy,
                )
                self._error = None
                self._settings.max_session_loss = loss_limit
                self._settings.stop_policy = policy
                snapshot = self.account.snapshot()
                session = _Session(
                    id=f"bot-session-{self._next_session_number}",
                    symbol=ticker,
                    interval=selected_interval,
                    range=selected_range,
                    provider=selected_provider,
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
                worker = (
                    self._create_worker_locked(session, start_thread=False)
                    if self._manage_worker_thread
                    else None
                )
                self._log_locked(
                    "start",
                    f"Start Bot requested for {ticker} on {selected_interval} via "
                    f"{selected_provider} public market data; session baseline equity "
                    f"${session.starting_equity:,.2f}.",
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
                try:
                    # Persist the durable Starting state before the worker can
                    # act, so a restart recovers this session instead of
                    # losing it. Refuse to run unpersisted.
                    persisted = self._persist_locked(strict=True)
                    if not persisted:
                        raise BotStateError(
                            "Bot state changed concurrently; refresh status and retry Start Bot."
                        )
                except Exception:
                    if self._session is session:
                        self._worker = None
                        self._session = None
                        self._status = "Stopped"
                        self._settings.max_session_loss, self._settings.stop_policy = previous_settings
                    raise
                if worker is not None:
                    assert worker.thread is not None
                    worker.thread.start()
                info = self._sync_metrics_locked()
                return self._response_locked(info)

    def stop(self) -> BotStatusResponse:
        with self._lifecycle_lock:
            worker: _Worker | None = None
            external_deferred_stop = False
            with self._lock:
                # An explicit STOP is a user decision: durable state is written.
                self._shutdown_preserve_desired = False
                self._refresh_from_storage_locked()
                if not self._manage_worker_thread and self._session is not None:
                    # A live lease means a dedicated worker owns the session:
                    # persist Stopping intent only and let that worker
                    # finalise (it re-checks durable authority before orders).
                    external_deferred_stop = self._lease_is_live(self._load_record_locked())
                stoppable = self._status in STOPPABLE_STATUSES
                if not stoppable and self._session is None:
                    self._log_locked(
                        "stop", "Stop Bot was clicked, but the bot was already stopped."
                    )
                    self._persist_locked()
                    return self._response_locked()

                previous_status = self._status
                worker = self._worker
                if worker is not None:
                    worker.event.set()
                thread_alive = bool(
                    worker is not None
                    and worker.thread is not None
                    and worker.thread is not threading.current_thread()
                    and worker.thread.is_alive()
                )
                self._status = (
                    "Stopping" if thread_alive or external_deferred_stop else "Stopped"
                )
                self._error = None
                session = self._session
                if session is not None:
                    self._sync_metrics_locked()
                    session.status = self._status
                    session.manual_paused = False
                    session.stopped_at = self._utc_now()
                    session.stop_reason = "Manual stop"
                    session.error = None
                if previous_status != "Stopping":
                    self._log_locked(
                        "stop",
                        "Stop Bot confirmed. The background loop will exit and no further "
                        "virtual orders will be submitted.",
                        symbol=session.symbol if session else None,
                        interval=session.interval if session else None,
                    )
                if not thread_alive and not external_deferred_stop and session is not None:
                    self._archive_locked()
                # Persist the stop intent (Stopping, then Stopped below) so a
                # restart cannot resurrect a session the user stopped. In
                # coordination mode a CAS loss means the worker saved progress
                # first: re-apply the intent on the adopted durable record
                # (bounded) unless that record already reached a terminal stop.
                persisted = self._persist_locked()
                attempts = 0
                while (
                    not persisted
                    and attempts < 4
                    and self._coordination
                    and self._status not in {"Stopped", "Risk Limit Reached", "Error"}
                ):
                    attempts += 1
                    self._status = (
                        "Stopping"
                        if thread_alive or external_deferred_stop
                        else "Stopped"
                    )
                    self._error = None
                    if self._session is not None:
                        self._session.status = self._status
                        self._session.manual_paused = False
                        self._session.stopped_at = self._utc_now()
                        self._session.stop_reason = "Manual stop"
                        self._session.error = None
                    if (
                        not thread_alive
                        and not external_deferred_stop
                        and self._session is not None
                    ):
                        self._archive_locked()
                    persisted = self._persist_locked()

            if (
                worker is not None
                and worker.thread is not None
                and worker.thread is not threading.current_thread()
                and worker.thread.is_alive()
            ):
                worker.thread.join(timeout=self._stop_join_seconds)

            with self._lock:
                still_alive = bool(
                    worker is not None
                    and worker.thread is not None
                    and worker.thread is not threading.current_thread()
                    and worker.thread.is_alive()
                )
                if (
                    self._status == "Stopping"
                    and not still_alive
                    and not external_deferred_stop
                ):
                    self._status = "Stopped"
                    if self._session is not None:
                        self._session.status = "Stopped"
                        self._archive_locked()
                elif self._status == "Stopping" and still_alive:
                    message = (
                        "The bot is still stopping; its background loop has not exited yet. "
                        "No new virtual order will be submitted."
                    )
                    if self._error != message:
                        self._error = message
                        if self._session is not None:
                            self._session.error = message
                        self._log_locked("error", message)
                self._persist_locked()
            return self.status()

    def pause(self) -> BotStatusResponse:
        """Manually pause the active session without stopping it.

        The session (and its processed-candle dedupe) is preserved: the
        worker loop stays alive but evaluation — including the data-pause
        auto-resume — is blocked until resume() or stop(). Pausing an
        already manually paused session is idempotent.
        """
        with self._lifecycle_lock:
            with self._lock:
                self._shutdown_preserve_desired = False
                self._refresh_from_storage_locked()
                session = self._session
                if session is None or self._status not in ACTIVE_STATUSES:
                    raise BotStateError(
                        "The bot is not running, so it cannot be paused. "
                        "Start the bot first; pausing only works for an active session."
                    )
                if session.manual_paused:
                    return self._response_locked(self._sync_metrics_locked())
                session.manual_paused = True
                self._status = "Paused"
                session.status = "Paused"
                session.stopped_at = None
                session.stop_reason = "Paused manually by user"
                self._log_locked(
                    "pause",
                    "Bot paused manually by user. No further simulated orders will "
                    "be submitted until you resume or stop the bot.",
                    symbol=session.symbol,
                    interval=session.interval,
                    source=session.last_price_source,
                    provider_status=session.provider_status,
                    provider_error=session.provider_error,
                    reasons=[BOT_DISCLAIMER],
                )
                persisted = self._persist_locked()
                attempts = 0
                while not persisted and attempts < 4 and self._coordination:
                    attempts += 1
                    # A CAS conflict adopts the durable record; re-apply the
                    # pause intent on that record (same session) and retry.
                    if (
                        self._session is not session
                        and self._session is not None
                        and self._session.id == session.id
                    ):
                        session = self._session
                    if session is None or self._status not in ACTIVE_STATUSES:
                        break
                    session.manual_paused = True
                    self._status = "Paused"
                    session.status = "Paused"
                    session.stopped_at = None
                    session.stop_reason = "Paused manually by user"
                    persisted = self._persist_locked()
                if (
                    persisted
                    and self._worker is not None
                    and self._worker.session is session
                    and self._status in ACTIVE_STATUSES
                ):
                    # Undo a stop-event set by a persist-conflict adoption;
                    # a genuine stop intent would have left ACTIVE_STATUSES.
                    self._worker.event.clear()
                return self._response_locked(self._sync_metrics_locked())

    def resume(self) -> BotStatusResponse:
        """Resume a manually paused session (same session, no duplicates).

        Clearing the flag re-enables evaluation; the processed-candle
        dedupe in the durable session prevents re-trading a candle that
        was already evaluated before the pause. If the worker thread has
        exited, a new worker is created for this same session.
        """
        with self._lifecycle_lock:
            with self._lock:
                self._shutdown_preserve_desired = False
                self._refresh_from_storage_locked()
                session = self._session
                if session is None or self._status not in ACTIVE_STATUSES:
                    raise BotStateError(
                        "The bot is not running, so there is nothing to resume. "
                        "Start the bot first."
                    )
                if not session.manual_paused:
                    # Idempotent (double click / retry). A data-only pause
                    # still auto-resumes when fresh data returns.
                    return self._response_locked(self._sync_metrics_locked())

                def apply_resume(target: _Session) -> None:
                    target.manual_paused = False
                    if target.data_paused:
                        self._status = "Paused"
                        target.status = "Paused"
                        target.stopped_at = None
                        target.stop_reason = (
                            "Waiting for fresh, confirmed market data."
                        )
                    else:
                        self._status = "Running"
                        target.status = "Running"
                        target.stopped_at = None
                        target.stop_reason = None

                apply_resume(session)
                self._log_locked(
                    "resume",
                    "Bot resumed manually by user. Evaluation continues for the "
                    "same session; already-processed candles are not traded again.",
                    symbol=session.symbol,
                    interval=session.interval,
                    source=session.last_price_source,
                    provider_status=session.provider_status,
                    provider_error=session.provider_error,
                    reasons=[BOT_DISCLAIMER],
                )
                persisted = self._persist_locked()
                attempts = 0
                while not persisted and attempts < 4 and self._coordination:
                    attempts += 1
                    if (
                        self._session is not None
                        and self._session.id == session.id
                    ):
                        session = self._session
                    if session is None or self._status not in ACTIVE_STATUSES:
                        break
                    if not session.manual_paused:
                        persisted = self._persist_locked()
                        break
                    apply_resume(session)
                    persisted = self._persist_locked()
                if (
                    persisted
                    and self._worker is not None
                    and self._worker.session is session
                    and self._status in ACTIVE_STATUSES
                ):
                    self._worker.event.clear()
                # Recreate the worker for this same session if its thread
                # exited while paused (e.g. after a restart reconcile).
                if self._manage_worker_thread and self._status in ACTIVE_STATUSES:
                    worker_alive = bool(
                        self._worker is not None
                        and self._worker.thread is not None
                        and self._worker.thread.is_alive()
                        and not self._worker.event.is_set()
                    )
                    if not worker_alive:
                        if self._worker_id and not self._lease_owned:
                            if not self._acquire_lease_locked():
                                raise BotStateError(
                                    "Another bot worker currently owns this account's "
                                    "session. Wait for its lease to expire before resuming."
                                )
                        self._restore_entry_cooldown_after_restart(session)
                        self._create_worker_locked(session)
                        self._persist_locked()
                return self._response_locked(self._sync_metrics_locked())

    def shutdown(self) -> BotStatusResponse:
        """Stop the thread for process teardown, preserving durable intent.

        Unlike an explicit STOP, shutdown does not persist a stopped state:
        if the session was active, its persisted Starting/Running/Paused
        state remains intact so the next backend process recovers the same
        session (after reconciliation) instead of silently losing the bot.
        """
        with self._lifecycle_lock:
            worker: _Worker | None = None
            with self._lock:
                self._shutdown_preserve_desired = True
                worker = self._worker
                if worker is not None:
                    worker.event.set()
                if self._status in ACTIVE_STATUSES or self._status == "Stopping":
                    # In-memory reporting only; the durable session status is
                    # deliberately left untouched for restart recovery.
                    self._status = "Stopped"
            if (
                worker is not None
                and worker.thread is not None
                and worker.thread is not threading.current_thread()
            ):
                worker.thread.join(
                    timeout=max(self._stop_join_seconds, BOT_SHUTDOWN_JOIN_SECONDS)
                )
            with self._lock:
                still_alive = bool(
                    worker is not None
                    and worker.thread is not None
                    and worker.thread is not threading.current_thread()
                    and worker.thread.is_alive()
                )
                if still_alive:
                    self._status = "Stopping"
                    self._error = (
                        "The bot worker did not exit during backend shutdown; its "
                        "persisted active state was preserved for restart recovery."
                    )
                elif self._worker_id and self._lease_owned:
                    # Thread is gone: hand the account back immediately instead
                    # of waiting for lease expiry. Durable active state is
                    # untouched, so the next worker recovers the same session.
                    try:
                        release_bot_lease(
                            self._bot_db_path,
                            owner_id=self._worker_id,
                            postgres=self._pg,
                            user_id=self._bot_user_id,
                            namespace=self._bot_namespace,
                        )
                    except Exception:
                        pass
                    self._lease_owned = False
                return self._response_locked(self._sync_metrics_locked())

    # ------------------------------------------------------------------
    # Background loop and evaluation
    # ------------------------------------------------------------------
    def _sync_manual_pause_locked(self, session: _Session) -> None:
        """Sync a durable manual pause/resume into the owning worker.

        The API process persists pause/resume intent; the dedicated worker
        owns the thread. Each loop iteration the worker re-reads the durable
        record and applies only the pause flag (and the matching status), so
        a resume is honoured without adopting unrelated worker progress.
        """
        if not self._worker_id or self._session is not session:
            return
        record = self._load_record_locked()
        if record is None or record.get("payload") is None:
            return
        payload = record["payload"]
        durable_session = payload.get("session") or {}
        if not isinstance(durable_session, dict) or durable_session.get("id") != session.id:
            return
        durable_manual = bool(durable_session.get("manual_paused", False))
        if durable_manual == bool(session.manual_paused):
            return
        self._persisted_version = int(record.get("state_version") or 0)
        session.manual_paused = durable_manual
        if durable_manual:
            self._status = "Paused"
            session.status = "Paused"
            session.stopped_at = None
            session.stop_reason = (
                str(durable_session.get("stop_reason") or "Paused manually by user")
            )
        elif session.data_paused:
            self._status = "Paused"
            session.status = "Paused"
        else:
            durable_status = payload.get("status")
            self._status = durable_status if durable_status in {"Starting", "Running"} else "Running"  # type: ignore[assignment]
            session.status = self._status
            session.stopped_at = None
            session.stop_reason = None

    def _run_loop(self, worker: _Worker) -> None:
        with self._lock:
            if self._session is not worker.session or worker.event.is_set():
                return
            self._log_locked(
                "start",
                "Bot is starting and validating fresh market data before it reports Running.",
                symbol=worker.session.symbol,
                interval=worker.session.interval,
            )
        try:
            while not worker.event.is_set():
                if self._worker_id:
                    with self._lock:
                        if not self._renew_lease_locked():
                            break
                        self._sync_manual_pause_locked(worker.session)
                self.evaluate_once(worker)
                with self._lock:
                    if self._session is not worker.session:
                        break
                    # A manual pause keeps the loop alive (evaluation is
                    # blocked inside evaluate_once) so a durable/API resume
                    # is picked up on the next poll without a new session.
                    if worker.session.manual_paused:
                        manually_paused = True
                    else:
                        manually_paused = False
                    if not manually_paused and not self._evaluation_allowed_locked(
                        worker.session
                    ):
                        break
                if worker.event.wait(self._poll_seconds):
                    break
        except Exception as error:  # keep the loop bounded and explain failures
            with self._lock:
                if self._session is worker.session and self._status in ACTIVE_STATUSES:
                    # Record the full, sanitized exception detail (for a
                    # PostgreSQL UndefinedTable this names the missing table and
                    # the failing SQL operation) instead of only its class name.
                    # The bot still stops instead of retrying indefinitely.
                    self._error_locked(
                        f"Unexpected bot error: {type(error).__name__}: "
                        f"{_safe_detail(error)}. "
                        "The bot stopped instead of retrying indefinitely.",
                        session=worker.session,
                    )
        # If the loop is exiting while a durable "Stopping" intent still
        # stands for this session (e.g. a CAS conflict adopted it and set
        # the stop event), finalize it now so the session is never left
        # stuck in "Stopping" until the next supervisor scan. The check
        # re-reads durable state and only finalizes that same intent.
        with self._lock:
            if self._status == "Stopping" and self._session is worker.session:
                self._check_durable_authority_locked()
        # A stop request already finalized the session; never resurrect it here.

    def evaluate_once(self, worker: _Worker | None = None) -> None:
        """Run one bounded analysis/evaluation cycle for one specific worker."""
        with self._lock:
            if worker is None:
                worker = self._worker
            if worker is None or self._session is not worker.session:
                return
            if not self._evaluation_allowed_locked(worker.session):
                return
            if not self._check_durable_authority_locked():
                return
            session = worker.session
            symbol = session.symbol
            interval = session.interval
            range_ = session.range

        # Refresh unrealized P/L and the risk mark independently from the
        # completed-candle evaluation. This never creates, closes, or scores an
        # entry; it only updates the displayed/risk mark while a position is open.
        self._refresh_live_mark(worker)

        try:
            data = get_ohlcv(
                symbol,
                interval,
                range_,
                allow_demo=True,
                provider=session.provider,
            )
            provider_status = _provider_status_value(data)
            provider_error = _safe_detail(getattr(data, "provider_error", None))
            frame = data.frame

            with self._lock:
                if (
                    self._session is not worker.session
                    or not self._evaluation_allowed_locked(worker.session)
                ):
                    return
                session = worker.session
                # Re-verify lease + durable intent after the provider fetch:
                # a STOP persisted meanwhile must prevent any order below.
                if not self._check_durable_authority_locked():
                    return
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
            if (
                self._session is not worker.session
                or not self._evaluation_allowed_locked(worker.session)
            ):
                return
            session = worker.session
            session.last_price = latest_close
            session.last_price_source = str(getattr(data, "source", "none"))
            session.last_candle_time = candle_time
            session.last_evaluated_at = self._utc_now()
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
            # No risk-limit trigger here: completed-candle exits (stop-loss /
            # take-profit / indicator) run below in this same cycle and only
            # reduce exposure, so they must not be pre-empted on the very
            # candle that triggers them. The loss limit is re-checked right
            # after exits (and before any entry) and still latches the session.

            resumed_from_data_pause = False
            if self._status == "Paused" and session.data_paused and not session.manual_paused:
                resumed_from_data_pause = True
                session.data_paused = False
                session.status = "Running"
                session.stopped_at = None
                session.stop_reason = None
                self._status = "Running"
                self._log_locked(
                    "start",
                    "Fresh completed market data returned; the bot automatically resumed "
                    "Running without submitting any order while data was unavailable.",
                    symbol=symbol,
                    interval=interval,
                    candle_time=candle_time,
                    source=session.last_price_source,
                    provider_status=session.provider_status,
                    provider_error=session.provider_error,
                )

            candle_key = f"{symbol}|{session.provider}|{interval}|{candle_time}"
            if candle_key == session.processed_candle:
                # Silently ignore repeated evaluation of the same candle — one
                # visible strategy decision per candle is sufficient. No rejection
                # row is logged so the activity feed does not show misleading
                # "duplicate rejected" events for the same candle.
                if resumed_from_data_pause:
                    self._persist_locked()
                return
            session.processed_candle = candle_key
            session.failure_streak = 0

            # Bounded self-correction pause is counted in completed candles,
            # not wall-clock time, so it behaves identically after a restart.
            correction_blocking = session.correction_pause_candles_remaining > 0
            if correction_blocking:
                session.correction_pause_candles_remaining -= 1
                if session.correction_pause_candles_remaining == 0:
                    self._log_locked(
                        "correction",
                        "Self-correction pause complete after reassessing completed "
                        f"candles; automatic resumption from the next candle at "
                        f"correction level {session.correction_level} (entry threshold "
                        f"+{session.correction_level} check(s)). The maximum session "
                        "loss is unchanged.",
                        symbol=symbol,
                        interval=interval,
                        candle_time=candle_time,
                        source=session.last_price_source,
                        provider_status=session.provider_status,
                        provider_error=session.provider_error,
                        reasons=[session.last_correction_reason or "Correction pause elapsed.", BOT_DISCLAIMER],
                    )

            self._evaluate_exits_locked(
                analysis, evidence, latest_close, candle_time, session.last_price_source
            )
            info = self._sync_metrics_locked()
            if info and self._ownership_uncertain_locked(session, info["snapshot"]):
                self._persist_locked()
                return
            if info and self._risk_limit_reached_locked(info):
                self._trigger_risk_stop_locked(info, session=session)
                return

            # A correction triggered by this candle's exit also blocks entry
            # on this candle, not just the following ones.
            entry_blocked_by_correction = (
                correction_blocking or session.correction_pause_candles_remaining > 0
            )
            decision = evaluate_signal(
                analysis,
                evidence,
                latest_close,
                required_score_bonus=session.correction_level,
            )
            signal_record = BotSignalRecord(
                action=decision.action,
                score=decision.score,
                available_checks=decision.available_checks,
                required_score=decision.required_score,
                evaluated_at=session.last_evaluated_at,
                candle_time=candle_time,
                reasons=decision.reasons,
                checks=decision.checks,
                blockers=decision.hard_blockers,
                hard_blockers=decision.hard_blockers,
                informational_signals=decision.informational_signals,
                notes=decision.notes,
                volume_status=decision.volume_status,
                decision_reason=decision.decision_reason,
                price=latest_close,
                provider=session.provider,
                provider_status=session.provider_status,  # type: ignore[arg-type]
                candle_complete=latest_complete,
                order_result=(
                    "No order: the evaluated signal did not meet the entry rules."
                    if decision.action != "buy"
                    else (
                        "No order: new entries are paused by bounded self-correction "
                        "while completed candles are reassessed; exits continue."
                        if entry_blocked_by_correction
                        else "Entry rules passed; execution validation started."
                    )
                ),
            )
            session.last_signal = signal_record
            session.recent_signals.append(signal_record)
            del session.recent_signals[:-10]
            if self._status == "Starting":
                self._status = "Running"
                session.status = "Running"
                self._log_locked(
                    "start",
                    "Fresh completed market data passed validation; the bot is Running.",
                    symbol=symbol,
                    interval=interval,
                    candle_time=candle_time,
                    source=session.last_price_source,
                    provider_status=session.provider_status,
                    provider_error=session.provider_error,
                )
            # Exactly one strategy-decision row per candle. BUY decisions are
            # followed by a separate execution ("entry") row only when an order
            # is actually recorded. HOLD decisions keep all of their explanation
            # in this single row instead of emitting a second "rejection" row for
            # the same candle.
            hold_suffix = (
                ""
                if decision.action == "buy"
                else f" No simulated entry. {decision.decision_reason}"
            )
            self._log_locked(
                "analysis",
                f"Evaluated candle {candle_time}: {decision.action.upper()} with "
                f"{decision.score}/{decision.available_checks} available checks "
                f"(entry requires {decision.required_score}).{hold_suffix}",
                symbol=symbol,
                interval=interval,
                candle_time=candle_time,
                source=session.last_price_source,
                provider_status=session.provider_status,
                provider_error=session.provider_error,
                reasons=decision.reasons or [_FRESHNESS_NOTE],
            )
            if decision.action != "buy":
                session.rejections += 1
                self._persist_locked()
                return

            if entry_blocked_by_correction:
                session.rejections += 1
                self._log_locked(
                    "correction",
                    "A qualifying signal was withheld because new entries are paused "
                    "by bounded self-correction; the bot keeps reassessing completed "
                    "candles and exits remain active.",
                    symbol=symbol,
                    interval=interval,
                    candle_time=candle_time,
                    source=session.last_price_source,
                    provider_status=session.provider_status,
                    provider_error=session.provider_error,
                    reasons=[session.last_correction_reason or "Self-correction pause.", BOT_DISCLAIMER],
                )
                self._persist_locked()
                return

            self._open_entry_locked(decision, candle_time, session.last_price_source)
            self._persist_locked()

    def _refresh_live_mark(self, worker: _Worker) -> None:
        """Best-effort live mark for P/L/risk, separate from candle decisions.

        The mark is read-only and never causes a trade. A failed refresh is
        recorded honestly and the previous mark remains until a newer one is
        available. Completed-candle entry/exit rules are untouched.
        """
        with self._lock:
            session = worker.session
            if (
                self._session is not session
                or not session.owned
                or not self._evaluation_allowed_locked(session)
            ):
                return
            symbol = session.symbol
            provider = session.provider

        try:
            data = get_ohlcv(
                symbol,
                "1m",
                "1d",
                allow_demo=False,
                provider=provider,
            )
            source = str(getattr(data, "source", "none") or "none")
            status = _provider_status_value(data)
            price = _finite(getattr(data, "latest_close", None))
            if source != "live" or status != "ok" or price is None or price <= 0:
                raise BotValidationError(
                    "A confirmed live public price mark was not available."
                )
            candle_time = getattr(data, "latest_candle_at_iso", None)
        except Exception as error:
            with self._lock:
                if self._session is worker.session and session.owned:
                    session.last_mark_error = _safe_detail(error)
            return

        with self._lock:
            if (
                self._session is not worker.session
                or not self._evaluation_allowed_locked(worker.session)
            ):
                return
            session = worker.session
            session.last_mark_price = float(price)
            session.last_mark_source = "live"
            session.last_mark_at = self._utc_now()
            session.last_mark_candle_time = (
                str(candle_time) if candle_time else None
            )
            session.last_mark_error = None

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
            if (
                self._session is not worker.session
                or self._status not in {"Starting", "Running"}
            ):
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
                # Mark the session as data-paused so entries are suppressed, but do
                # not stop the worker. The loop keeps retrying, and the first fresh
                # completed frame automatically resumes Running.
                session.data_paused = True
                session.status = "Paused"
                self._status = "Paused"
                self._log_locked(
                    "error",
                    "Bot paused on repeated market-data failures; it will resume "
                    "automatically when fresh validated data returns.",
                    symbol=session.symbol,
                    interval=session.interval,
                    source=session.last_price_source,
                    provider_status=session.provider_status,
                    provider_error=session.provider_error,
                    reasons=["No virtual order was submitted during the outage.", BOT_DISCLAIMER],
                )
                # The data-paused state is durable: a restart resumes the
                # retry loop for this same session instead of losing it.
                self._persist_locked()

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
        # Prefer the separately refreshed live mark, which updates between
        # completed candles, then fall back to the latest evaluated close.
        live_mark = _finite(session.last_mark_price)
        mark = live_mark if live_mark is not None and live_mark > 0 else session.last_price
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
        except (sqlite3.Error, PostgresError, OSError, RuntimeError):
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
        except (sqlite3.Error, PostgresError, OSError, RuntimeError):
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
        self._persist_locked()

    def _error_locked(self, reason: str, *, session: _Session | None = None) -> None:
        """Stop an active session after an unexpected engine failure.

        Data-quality and source-change pauses remain ``Paused`` with their detailed
        reasons; only failures in the bot's own loop become the explicit ``Error``
        lifecycle state. No retry or virtual order is attempted after this.
        """
        active = session or self._session
        if active is None or self._session is not active or self._status not in ACTIVE_STATUSES:
            return
        active.status = "Error"
        active.error = reason
        active.stopped_at = self._utc_now()
        active.stop_reason = reason
        self._status = "Error"
        self._error = reason
        if self._worker is not None:
            self._worker.event.set()
        self._archive_locked()
        self._log_locked(
            "error",
            "Bot error: " + reason,
            symbol=active.symbol,
            interval=active.interval,
            source=active.last_price_source,
            provider_status=active.provider_status,
            provider_error=active.provider_error,
            reasons=["No further virtual order will be submitted.", BOT_DISCLAIMER],
        )
        self._persist_locked()

    def _pause_for_data_recovery_locked(
        self, reason: str, *, session: _Session
    ) -> None:
        """Pause trading while keeping the worker available for fresh-data recovery."""
        if self._session is not session or self._status not in ACTIVE_STATUSES:
            return
        if session.manual_paused:
            return
        was_paused = session.data_paused
        previous_reason = session.stop_reason
        session.data_paused = True
        session.status = "Paused"
        session.stopped_at = None
        session.stop_reason = reason
        self._status = "Paused"
        if not was_paused or previous_reason != reason:
            self._persist_locked()
        if not was_paused:
            self._log_locked(
                "error",
                "Bot paused while waiting for fresh, confirmed market data; it will "
                "resume automatically when validation succeeds.",
                symbol=session.symbol,
                interval=session.interval,
                source=session.last_price_source,
                provider_status=session.provider_status,
                provider_error=session.provider_error,
                reasons=[reason, "No virtual order is submitted while data is unavailable.", BOT_DISCLAIMER],
            )

    def _apply_source_policy_locked(
        self,
        session: _Session,
        *,
        source: str,
        provider_status: str,
        provider_error: str | None,
    ) -> bool:
        """Allow entries only on the selected provider's confirmed live data.

        A fallback or source interruption pauses entries but leaves the worker
        retrying. Recovery is accepted only from live, non-fallback data and the
        frame still passes the ordinary freshness and completeness checks.
        """
        current = session.source if session.source in {"live", "demo"} else "none"
        incoming = source if source in {"live", "demo"} else "none"

        if incoming == "live" and provider_status == "ok":
            if current != "live":
                session.source = "live"
                session.last_source_change = self._utc_now()
                message = (
                    "Market-data source established: live public data."
                    if current == "none"
                    else "Fresh live public market data returned after a fallback."
                )
                self._log_locked(
                    "source",
                    message,
                    symbol=session.symbol,
                    interval=session.interval,
                    source="live",
                    provider_status=provider_status,
                    provider_error=provider_error,
                    reasons=[BOT_DISCLAIMER],
                )
            return True

        reason = provider_error or (
            "The selected provider is not returning confirmed live market data."
        )
        if incoming != current:
            session.source = incoming
            session.last_source_change = self._utc_now()
            self._log_locked(
                "source",
                f"Market-data source changed: {current} -> {incoming}. "
                f"Entries are paused until fresh live data returns. Reason: {reason}",
                symbol=session.symbol,
                interval=session.interval,
                source=incoming,
                provider_status=provider_status,
                provider_error=provider_error,
                reasons=[BOT_DISCLAIMER],
            )
        self._pause_for_data_recovery_locked(reason, session=session)
        return False

    def _evaluation_allowed_locked(self, session: _Session | None = None) -> bool:
        """Return whether the current lifecycle state may evaluate again.

        A data-paused session keeps retrying so the first fresh completed frame
        can auto-resume Running. Deliberate lifecycle, ownership, risk, and engine
        error pauses do not retry. Stopped and Error always end evaluation.
        """
        active = session or self._session
        if active is None:
            return False
        if active.manual_paused:
            return False
        if self._status in {"Starting", "Running"}:
            return True
        return self._status == "Paused" and session is not None and session.data_paused

    def _trigger_risk_stop_locked(
        self, info: dict[str, Any], *, session: _Session | None = None
    ) -> None:
        active = session or self._session
        if active is None or self._session is not active or self._status not in ACTIVE_STATUSES:
            return
        pnl = _finite(info.get("pnl")) or 0.0
        if not self._check_durable_authority_locked():
            return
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
                    mark = None
                    if active.symbol == symbol:
                        mark = _finite(active.last_mark_price)
                        if mark is None or mark <= 0:
                            mark = _finite(active.last_price)
                    if mark is None or mark <= 0:
                        mark = float(position["last_price"])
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
                    PostgresError,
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
        except (sqlite3.Error, PostgresError, OSError, RuntimeError):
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
        self._persist_locked()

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
        if symbol not in session.owned:
            # Fully closed (indicator, price-level, or risk-limit exit): the
            # automatic price levels for this symbol no longer apply.
            session.stop_loss.pop(symbol, None)
            session.take_profit.pop(symbol, None)
        session.bot_realized += realized
        return realized

    def _mark_expected_locked(self, session: _Session | None) -> None:
        if session is None:
            return
        try:
            snapshot = self.account.snapshot()
            session.expected_fingerprint = _account_fingerprint(snapshot)
            session.account_epoch = int(snapshot.get("account_epoch", 1))
        except (sqlite3.Error, PostgresError, OSError, RuntimeError):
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

    def _record_bot_exit_performance_locked(
        self,
        session: _Session,
        realized: float,
        candle_time: str,
        source: str,
    ) -> None:
        """Bounded self-correction from bot-attributable exit performance.

        Two consecutive losing bot exits raise the correction level by one
        (capped): the entry threshold is tightened by that many checks and
        new entries pause for a few completed candles while the existing
        strategy keeps reassessing fresh candles. A profitable exit relaxes
        the level by one. The session loss limit, position caps, cooldown,
        and risk stop are never loosened, and losses are never chased with
        larger size.
        """
        if self._session is not session or self._status not in ACTIVE_STATUSES:
            return
        if realized < -1e-9:
            session.consecutive_losing_exits += 1
            if session.consecutive_losing_exits < CORRECTION_LOSS_STREAK_TRIGGER:
                return
            streak = session.consecutive_losing_exits
            session.consecutive_losing_exits = 0
            new_level = min(MAX_CORRECTION_LEVEL, session.correction_level + 1)
            session.correction_level = new_level
            pause = CORRECTION_PAUSE_CANDLES.get(new_level, 3)
            session.correction_pause_candles_remaining = max(
                session.correction_pause_candles_remaining, pause
            )
            session.last_correction_reason = (
                f"Self-correction level {new_level}: {streak} consecutive losing bot "
                f"exits (latest {realized:+.2f} virtual dollars). The entry threshold "
                f"is tightened by {new_level} check(s) and new entries are paused for "
                f"{pause} following candle(s) while completed candles are reassessed. "
                f"The maximum session loss remains ${session.max_session_loss:.2f} "
                "and position size is unchanged; losses are not chased."
            )
            self._log_locked(
                "correction",
                session.last_correction_reason,
                symbol=session.symbol,
                interval=session.interval,
                candle_time=candle_time,
                source=source,
                provider_status=session.provider_status,
                provider_error=session.provider_error,
                reasons=[BOT_DISCLAIMER],
            )
            return
        session.consecutive_losing_exits = 0
        if realized > 1e-9 and session.correction_level > 0:
            previous_level = session.correction_level
            session.correction_level -= 1
            session.last_correction_reason = (
                f"Recovery: a profitable bot exit ({realized:+.2f} virtual dollars) "
                f"reduced self-correction level {previous_level} to "
                f"{session.correction_level}; the entry threshold bonus is now "
                f"+{session.correction_level} check(s). The maximum session loss "
                "is unchanged."
            )
            self._log_locked(
                "correction",
                session.last_correction_reason,
                symbol=session.symbol,
                interval=session.interval,
                candle_time=candle_time,
                source=source,
                provider_status=session.provider_status,
                provider_error=session.provider_error,
                reasons=[BOT_DISCLAIMER],
            )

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
        if not self._check_durable_authority_locked(candle_time):
            return
        if self._ownership_uncertain_locked(session, self.account.snapshot()):
            return
        indicator_reasons = evaluate_exit_signal(analysis, evidence, latest_close)
        for symbol, owned_quantity in list(session.owned.items()):
            if session.entry_candle.get(symbol) == candle_time:
                continue  # never reverse a trade on the same candle as entry
            if symbol != session.symbol:
                continue
            # Automatic price exits are hard levels: a completed close beyond
            # the stop-loss/take-profit closes first, ahead of the softer
            # indicator-based reasons (which still apply inside the levels).
            price_reason = evaluate_price_exit(
                latest_close,
                session.stop_loss.get(symbol),
                session.take_profit.get(symbol),
            )
            reasons = [price_reason] if price_reason else indicator_reasons
            if not reasons:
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
                self._record_bot_exit_performance_locked(
                    session, realized, candle_time, source
                )
                session.owned.pop(symbol, None)
                session.entry_candle.pop(symbol, None)
            except (PaperTradingError, MarketDataError, BotValidationError, sqlite3.Error, PostgresError, OSError, RuntimeError) as error:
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
        if not self._check_durable_authority_locked(candle_time):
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
            PostgresError,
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
        except (sqlite3.Error, PostgresError, OSError, RuntimeError) as error:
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
            except (sqlite3.Error, PostgresError, OSError, RuntimeError):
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
        session.stop_loss[symbol] = stop_loss_level(fill_price)
        session.take_profit[symbol] = take_profit_level(fill_price)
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
            f"Entry recorded after {decision.score}/{decision.available_checks} available "
            f"deterministic checks agreed (entry threshold {decision.required_score}): "
            + "; ".join(decision.checks)
            + (
                " " + " ".join(decision.notes)
                if decision.notes
                else ""
            )
            + f" Automatic stop-loss ${session.stop_loss[symbol]:,.6f} "
            f"(−{STOP_LOSS_PCT * 100:.1f}%) and take-profit "
            f"${session.take_profit[symbol]:,.6f} (+{TAKE_PROFIT_PCT * 100:.1f}%) "
            "apply on completed-candle closes."
            + " Fills use the latest selected-chart close with no fees or slippage. "
            + BOT_DISCLAIMER
        )
        if session.last_signal is not None and session.last_signal.candle_time == candle_time:
            session.last_signal.order_result = (
                f"Simulated buy recorded for {symbol} at ${fill_price:,.2f}."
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
                    reasons=[
                        *decision.checks,
                        (
                            f"Stop-loss ${session.stop_loss[symbol]:,.6f} "
                            f"(−{STOP_LOSS_PCT * 100:.1f}%); take-profit "
                            f"${session.take_profit[symbol]:,.6f} "
                            f"(+{TAKE_PROFIT_PCT * 100:.1f}%) on completed closes."
                        ),
                        BOT_DISCLAIMER,
                    ],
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
        if session.last_signal is not None and session.last_signal.candle_time == candle_time:
            session.last_signal.order_result = f"Entry rejected: {reason}"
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
            provider=session.provider,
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
            error=session.error,
            entries=len(session.entries),
            exits=len(session.exits),
            rejections=session.rejections,
            last_price=session.last_price,
            last_candle_time=session.last_candle_time,
            last_evaluated_at=session.last_evaluated_at,
            last_signal=session.last_signal,
            recent_signals=list(session.recent_signals[-10:]),
            last_mark_price=session.last_mark_price,
            last_mark_source=session.last_mark_source,
            last_mark_at=session.last_mark_at,
            last_mark_candle_time=session.last_mark_candle_time,
            last_mark_error=session.last_mark_error,
            provider_status=session.provider_status,  # type: ignore[arg-type]
            provider_error=session.provider_error,
            last_source_change=session.last_source_change,
            latest_candle_complete=session.latest_candle_complete,
            manual_paused=bool(session.manual_paused),
            correction_level=session.correction_level,
            consecutive_losing_exits=session.consecutive_losing_exits,
            correction_pause_candles_remaining=session.correction_pause_candles_remaining,
            last_correction_reason=session.last_correction_reason,
            stop_loss_price=session.stop_loss.get(session.symbol),
            take_profit_price=session.take_profit.get(session.symbol),
        )

    def _marked_account_snapshot_locked(
        self, session: _Session, info: dict[str, Any]
    ) -> dict[str, Any]:
        """Return the account snapshot marked with the bot's evaluated price.

        Bot status is polled between account refreshes. Returning the raw
        last-fill snapshot made the browser paint stale equity and P/L over the
        marked values it had just fetched. Reusing the same price the bot already
        uses for risk decisions keeps the account view internally consistent
        without an extra provider request on every poll.
        """
        snapshot = copy.deepcopy(info["snapshot"])
        positions = snapshot.get("positions") or []
        live_mark = _finite(session.last_mark_price)
        mark = (
            live_mark
            if live_mark is not None and live_mark > 0
            else _finite(session.last_price)
        )
        if not positions or mark is None or mark <= 0:
            return snapshot

        using_live_mark = live_mark is not None and live_mark > 0
        mark_source = (
            session.last_mark_source
            if using_live_mark and session.last_mark_source in {"live", "demo"}
            else session.last_price_source
            if session.last_price_source in {"live", "demo"}
            else "last_fill"
        )
        mark_timestamp = (
            session.last_mark_candle_time or session.last_mark_at
            if using_live_mark
            else session.last_candle_time
        )
        total_unrealized = 0.0
        holdings_value = 0.0
        marked_bot_position = False
        for item in positions:
            quantity = float(item["quantity"])
            average = float(item["average_entry_price"])
            if str(item["symbol"]) == session.symbol:
                price = mark
                item["current_price"] = round(mark, 6)
                item["current_price_source"] = mark_source
                item["valuation_status"] = "bot_mark"
                item["valuation_timestamp"] = mark_timestamp
                item["price_note"] = (
                    "Marked with the bot's latest successful live price refresh; "
                    "it is not a tick-by-tick quote. Entry and exit checks still "
                    "use completed candles only."
                )
                marked_bot_position = True
            else:
                price = _finite(item.get("current_price"))
                if price is None:
                    price = _finite(item.get("last_price"))
                if price is None:
                    price = average
            item["market_value"] = round(quantity * price, 6)
            item["unrealized_pnl"] = round(quantity * (price - average), 6)
            total_unrealized += quantity * (price - average)
            holdings_value += quantity * price

        snapshot["total_equity"] = round(float(snapshot["cash"]) + holdings_value, 6)
        snapshot["total_unrealized_pnl"] = round(total_unrealized, 6)
        snapshot["total_pnl"] = round(
            float(snapshot["total_realized_pnl"]) + total_unrealized, 6
        )
        snapshot["unavailable_position_count"] = 0
        snapshot["valuation_available"] = True
        if marked_bot_position:
            snapshot["valuation_status"] = "bot_mark"
            snapshot["valuation_source"] = mark_source
            snapshot["valuation_provider"] = session.provider
            snapshot["valuation_timestamp"] = mark_timestamp
            snapshot["valuation_note"] = (
                "Open positions are marked with the bot's latest successful live "
                "price refresh for P/L and risk display. Entry and exit decisions "
                "continue to use completed candles only."
            )
        performance = snapshot.get("performance")
        if isinstance(performance, dict):
            performance["unrealized_pnl"] = round(total_unrealized, 6)
            curve = performance.get("equity_curve") or []
            if curve and curve[-1].get("label") == "current":
                curve[-1]["equity"] = snapshot["total_equity"]
                curve[-1]["unrealized_pnl"] = round(total_unrealized, 6)
        return snapshot

    def _response_locked(self, info: dict[str, Any] | None = None) -> BotStatusResponse:
        if info is None:
            info = self._sync_metrics_locked()
        session_for_marks = self._session
        if info and "snapshot" in info and session_for_marks is not None:
            account_snapshot = self._marked_account_snapshot_locked(
                session_for_marks, info
            )
        else:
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
            current_provider=session.provider if session else None,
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
            error=self._error or (session.error if session else None),
            data_source=session.source if session else "none",  # type: ignore[arg-type]
            provider_status=session.provider_status if session else "none",  # type: ignore[arg-type]
            provider_error=session.provider_error if session else None,
            last_source_change=session.last_source_change if session else None,
            latest_candle_complete=session.latest_candle_complete if session else None,
            manual_paused=bool(session.manual_paused) if session else False,
            recent_signals=list(session.recent_signals[-10:]) if session else [],
            last_mark_price=session.last_mark_price if session else None,
            last_mark_source=session.last_mark_source if session else "none",
            last_mark_at=session.last_mark_at if session else None,
            last_mark_candle_time=session.last_mark_candle_time if session else None,
            last_mark_error=session.last_mark_error if session else None,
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
