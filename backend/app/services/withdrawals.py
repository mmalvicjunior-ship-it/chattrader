"""Withdrawal management: verified balances, destinations, requests and audit.

This ledger is deliberately separate from both customer deposit collection and
paper-trading balances. It never moves money itself, never invents trading
profits, and never accepts PINs, OTPs, card security codes or banking passwords.

Fail-closed by design:

* A withdrawal destination must be pre-registered and verified by the operator
  in ``WITHDRAWAL_DESTINATIONS_JSON`` (masked labels only).
* Card / EcoCash payouts additionally require ``WITHDRAWALS_LIVE_ENABLED=true``
  and an approved provider; bank payouts require ``BANK_WITHDRAWALS_ENABLED=true``.
* Withdrawable funds are computed ONLY from a verified real broker account's
  settled ``balance`` (never ``equity`` or unrealized profit), minus reserved
  in-flight withdrawal requests. Without a verified terminal/account it is 0.
* ``completed`` and ``processing`` require a signed provider webhook carrying
  the exact request reference and verified amount; browser messages are ignored.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import uuid
from typing import Any

from app.integrations.payments import paynow_readiness
from app.services import mt5_automation, mt5_trading as trading
from app.services.paper_storage import connect, utc_now

METHODS = frozenset({"ecocash", "bank", "visa", "mastercard"})
CARD_METHODS = frozenset({"visa", "mastercard"})
STATUSES = (
    "requested", "pending", "approved", "processing", "completed",
    "rejected", "failed",
)
ACTIVE_STATUSES = frozenset({"requested", "pending", "approved", "processing"})
TERMINAL_STATUSES = frozenset({"completed", "rejected", "failed"})
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "requested": {"pending", "rejected"},
    "pending": {"approved", "rejected"},
    "approved": {"processing", "rejected"},
    "processing": {"completed", "failed"},
    "completed": set(),
    "rejected": set(),
    "failed": set(),
}
MAX_AMOUNT_CENTS = 100_000_000
_MIN_CENTS = 100
_MASKED_PATTERN = re.compile(r"^[A-Za-z0-9*#()\-\s]{3,64}$")
_CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")


class WithdrawalError(Exception):
    """Safe, typed withdrawal failure mapped to HTTP by the API layer."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _validation(message: str) -> WithdrawalError:
    return WithdrawalError(422, "validation_failed", message)


def _unavailable(message: str, code: str = "payout_unavailable") -> WithdrawalError:
    return WithdrawalError(503, code, message)


def withdrawal_capabilities() -> dict[str, Any]:
    """Honest, credential-free payout readiness for each supported method."""
    paynow = paynow_readiness()
    live_enabled = (os.getenv("WITHDRAWALS_LIVE_ENABLED") or "").strip().lower() == "true"
    bank_enabled = (os.getenv("BANK_WITHDRAWALS_ENABLED") or "").strip().lower() == "true"
    methods = {}
    for method in sorted(METHODS):
        enabled = (
            bank_enabled if method == "bank"
            else live_enabled and paynow["live_processing_ready"]
        )
        methods[method] = {
            "enabled": enabled,
            "status": "available" if enabled else "coming_soon",
            "requires_verified_destination": True,
            "requires_verified_broker_balance": True,
            "credential_collection": "none",
        }
    return {
        "methods": methods,
        "provider_approval_required": True,
        "paynow_readiness": paynow,
        "note": (
            "Card acceptance does not imply card payouts. Payouts remain disabled "
            "until the operator registers, is approved, and configures a payout "
            "provider. Paper-trading profits and customer deposits are never "
            "withdrawable as owner profit."
        ),
    }


def sync_verified_destinations(
    user_id: int, user_email: str, *, db_path: Any = None, postgres: bool | None = None
) -> None:
    """Load operator-verified masked destinations from server configuration."""
    raw = (os.getenv("WITHDRAWAL_DESTINATIONS_JSON") or "").strip()
    if not raw:
        return
    try:
        entries = json.loads(raw)
    except ValueError:
        return
    if not isinstance(entries, list):
        return
    normalized_email = str(user_email or "").strip().lower()
    stamp = utc_now()
    with connect(db_path, postgres=postgres) as connection:
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("user_email") or "").strip().lower() != normalized_email:
                continue
            method = str(entry.get("method") or "").strip().lower()
            destination = str(entry.get("destination_masked") or "").strip()
            if method not in METHODS or not _MASKED_PATTERN.fullmatch(destination):
                continue
            if not any(char.isdigit() for char in destination):
                continue
            verified = 1 if entry.get("verified") is True else 0
            with connection:
                connection.execute(
                    "INSERT INTO withdrawal_destinations "
                    "(user_id, method, destination_masked, verified, created_at) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(user_id, method) DO UPDATE SET "
                    "destination_masked = excluded.destination_masked, "
                    "verified = excluded.verified",
                    (int(user_id), method, destination, verified, stamp),
                )


def get_verified_destinations(
    user_id: int, *, db_path: Any = None, postgres: bool | None = None
) -> list[dict[str, Any]]:
    with connect(db_path, postgres=postgres) as connection:
        rows = connection.execute(
            "SELECT method, destination_masked, verified, created_at "
            "FROM withdrawal_destinations WHERE user_id = ? AND verified = 1 "
            "ORDER BY method",
            (int(user_id),),
        ).fetchall()
    return [dict(row) for row in (rows or [])]


def withdrawable_balance(
    user_id: int, *, mt5: Any = None, db_path: Any = None, postgres: bool | None = None
) -> dict[str, Any]:
    """Compute withdrawable funds only from a verified LIVE broker account."""
    result: dict[str, Any] = {
        "currency": "",
        "broker_login": None,
        "broker_server": "",
        "balance_cents": 0,
        "equity_cents": 0,
        "unrealized_profit_cents": 0,
        "realized_profit_cents": 0,
        "reserved_cents": 0,
        "withdrawable_cents": 0,
        "source": "verified_broker_balance",
        "verified": False,
        "note": (
            "No verified real broker account is connected. Withdrawable balance "
            "is 0; equity and unrealized profit are never withdrawable."
        ),
    }
    try:
        module = mt5 if mt5 is not None else trading._import_mt5()
        account = trading.read_account(module)
        settings, _ = trading._load_state(user_id, db_path=db_path, postgres=postgres)
        trading.verify_mode(account, settings)
        if settings.mode != trading.LIVE_MODE:
            result["note"] = (
                "A DEMO broker account is connected. Demo balances have no real "
                "withdrawable value; switch to authorized LIVE mode to view "
                "eligible broker funds."
            )
            return result
    except trading.MT5TradingError as error:
        result["note"] = error.message
        result["source"] = "unavailable"
        return result
    except Exception:  # noqa: BLE001 - never expose terminal internals
        result["note"] = "The local MetaTrader 5 terminal could not be verified."
        result["source"] = "unavailable"
        return result

    with connect(db_path, postgres=postgres) as connection:
        row = connection.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) AS reserved "
            "FROM withdrawal_requests WHERE user_id = ? AND status IN "
            "('requested', 'pending', 'approved', 'processing')",
            (int(user_id),),
        ).fetchone()
    reserved = max(0, int(row["reserved"] or 0)) if row else 0
    balance_cents = max(0, int(round(account.balance * 100)))
    equity_cents = int(round(account.equity * 100))
    stats = trading.performance_stats(module, magic=settings.magic, account=account)
    realized_cents = int(round(float(stats.get("net_realized_profit") or 0) * 100))
    withdrawable = max(0, balance_cents - reserved)
    result.update(
        {
            "currency": account.currency,
            "broker_login": account.login,
            "broker_server": account.server,
            "balance_cents": balance_cents,
            "equity_cents": equity_cents,
            "unrealized_profit_cents": equity_cents - balance_cents,
            "realized_profit_cents": realized_cents,
            "reserved_cents": reserved,
            "withdrawable_cents": withdrawable,
            "verified": True,
            "note": (
                "Withdrawable funds derive solely from the verified broker's "
                "settled balance minus reserved withdrawal requests. Unrealized "
                "profit, customer deposits and virtual paper balances are excluded."
            ),
        }
    )
    return result


def _audit(
    connection: Any,
    *,
    request_id: str,
    from_status: str | None,
    to_status: str,
    actor: str,
    note: str,
    provider_event_id: str | None = None,
) -> None:
    connection.execute(
        "INSERT INTO withdrawal_events "
        "(request_id, from_status, to_status, actor, note, provider_event_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (request_id, from_status, to_status, actor, note, provider_event_id, utc_now()),
    )


def _fetch_request(
    connection: Any, *, request_id: str, user_id: int | None = None
) -> dict[str, Any] | None:
    if user_id is None:
        row = connection.execute(
            "SELECT * FROM withdrawal_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
    else:
        row = connection.execute(
            "SELECT * FROM withdrawal_requests WHERE request_id = ? AND user_id = ?",
            (request_id, int(user_id)),
        ).fetchone()
    return dict(row) if row is not None else None


def _public(row: dict[str, Any]) -> dict[str, Any]:
    return {
        key: row.get(key)
        for key in (
            "request_id", "method", "destination_masked", "amount_cents", "currency",
            "status", "broker_login", "broker_server", "verified_balance_cents",
            "provider_reference", "failure_code", "created_at", "updated_at",
        )
    }


def create_withdrawal_request(
    user_id: int,
    user_email: str,
    *,
    method: Any,
    amount_cents: Any,
    currency: Any = "",
    client_request_id: Any = None,
    mt5: Any = None,
    db_path: Any = None,
    postgres: bool | None = None,
) -> dict[str, Any]:
    """Create a requested (unpaid) withdrawal against a verified broker balance."""
    method_text = str(method or "").strip().lower()
    if method_text not in METHODS:
        raise _validation("Unsupported withdrawal method.")
    if isinstance(amount_cents, bool) or not isinstance(amount_cents, int):
        raise _validation("amount_cents must be a positive integer.")
    if amount_cents < _MIN_CENTS or amount_cents > MAX_AMOUNT_CENTS:
        raise _validation("amount_cents is outside the supported withdrawal range.")
    client_text = str(client_request_id or "").strip()
    if not client_text or len(client_text) > 128:
        raise _validation("client_request_id is required (up to 128 characters).")

    caps = withdrawal_capabilities()
    if not caps["methods"][method_text]["enabled"]:
        raise _unavailable(
            "This withdrawal method is not approved or configured by the operator."
        )

    sync_verified_destinations(user_id, user_email, db_path=db_path, postgres=postgres)
    with connect(db_path, postgres=postgres) as connection:
        existing = connection.execute(
            "SELECT * FROM withdrawal_requests WHERE user_id = ? AND client_request_id = ?",
            (int(user_id), client_text),
        ).fetchone()
        if existing is not None:
            item = dict(existing)
            if (
                item["method"] == method_text
                and int(item["amount_cents"]) == amount_cents
                and str(item["currency"]).upper() == str(currency or "").strip().upper()
            ):
                return _public(item)
            raise WithdrawalError(
                409, "duplicate_request_conflict",
                "client_request_id was already used with different withdrawal details.",
            )
        dest = connection.execute(
            "SELECT destination_masked FROM withdrawal_destinations "
            "WHERE user_id = ? AND method = ? AND verified = 1",
            (int(user_id), method_text),
        ).fetchone()
    if dest is None:
        raise WithdrawalError(
            403, "destination_not_verified",
            "No operator-verified withdrawal destination exists for this account.",
        )

    balance = withdrawable_balance(user_id, mt5=mt5, db_path=db_path, postgres=postgres)
    if not balance["verified"]:
        raise _unavailable(
            "A verified LIVE broker account is required before requesting a withdrawal.",
            code="broker_unverified",
        )
    currency_text = str(currency or balance["currency"] or "").strip().upper()
    if not _CURRENCY_PATTERN.fullmatch(currency_text) or currency_text != balance["currency"]:
        raise _validation("Withdrawal currency must match the verified broker account currency.")
    if amount_cents > int(balance["withdrawable_cents"]):
        raise _validation("Requested amount exceeds verified withdrawable broker balance.")

    request_id = "WDR-" + uuid.uuid4().hex
    stamp = utc_now()
    with connect(db_path, postgres=postgres) as connection:
        try:
            with connection:
                connection.execute(
                    "INSERT INTO withdrawal_requests "
                    "(request_id, user_id, client_request_id, method, destination_masked, "
                    "amount_cents, currency, status, broker_login, broker_server, "
                    "verified_balance_cents, provider_reference, failure_code, "
                    "created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'requested', ?, ?, ?, NULL, NULL, ?, ?)",
                    (
                        request_id, int(user_id), client_text, method_text,
                        dest["destination_masked"], amount_cents, currency_text,
                        balance["broker_login"], balance["broker_server"],
                        balance["balance_cents"], stamp, stamp,
                    ),
                )
                _audit(
                    connection, request_id=request_id, from_status=None,
                    to_status="requested", actor="user",
                    note="Requested against verified broker balance; no payout sent.",
                )
        except (sqlite3.IntegrityError,) as error:
            if "unique" not in str(error).lower():
                raise
            raise WithdrawalError(
                409, "duplicate_request_conflict",
                "A duplicate withdrawal request was detected.",
            ) from error
        row = _fetch_request(connection, request_id=request_id, user_id=int(user_id))
    return _public(row or {})


def list_withdrawal_requests(
    user_id: int | None = None, *, limit: int = 100,
    db_path: Any = None, postgres: bool | None = None,
) -> list[dict[str, Any]]:
    bounded = max(1, min(500, int(limit)))
    with connect(db_path, postgres=postgres) as connection:
        if user_id is None:
            rows = connection.execute(
                "SELECT * FROM withdrawal_requests "
                "ORDER BY created_at DESC, request_id DESC LIMIT ?",
                (bounded,),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT * FROM withdrawal_requests WHERE user_id = ? "
                "ORDER BY created_at DESC, request_id DESC LIMIT ?",
                (int(user_id), bounded),
            ).fetchall()
    return [_public(dict(row)) for row in (rows or [])]


def withdrawal_audit_history(
    request_id: str, *, user_id: int | None = None,
    db_path: Any = None, postgres: bool | None = None,
) -> list[dict[str, Any]]:
    with connect(db_path, postgres=postgres) as connection:
        if user_id is not None:
            row = _fetch_request(connection, request_id=request_id, user_id=int(user_id))
            if row is None:
                return []
        rows = connection.execute(
            "SELECT from_status, to_status, actor, note, provider_event_id, created_at "
            "FROM withdrawal_events WHERE request_id = ? ORDER BY id",
            (request_id,),
        ).fetchall()
    return [dict(row) for row in (rows or [])]


def transition_withdrawal(
    request_id: str,
    to_status: str,
    *,
    actor: str,
    note: str,
    provider_reference: str | None = None,
    provider_event_id: str | None = None,
    amount_cents: int | None = None,
    db_path: Any = None,
    postgres: bool | None = None,
) -> dict[str, Any]:
    """Enforce the withdrawal state machine; provider statuses need signed proof."""
    target = str(to_status or "").strip().lower()
    if target not in STATUSES:
        raise _validation("Unsupported withdrawal status.")
    provider_only = target in {"processing", "completed", "failed"}
    if provider_only and actor != "provider_webhook":
        raise WithdrawalError(
            403, "provider_confirmation_required",
            "Only a signed provider confirmation can record processing or completion.",
        )
    with connect(db_path, postgres=postgres) as connection:
        row = _fetch_request(connection, request_id=request_id)
        if row is None:
            raise WithdrawalError(404, "withdrawal_not_found", "Withdrawal request not found.")
        current = str(row["status"])
        if target not in ALLOWED_TRANSITIONS[current]:
            raise WithdrawalError(
                409, "invalid_status_transition",
                f"Cannot move a {current} withdrawal to {target}.",
            )
        if provider_only:
            if amount_cents is not None and int(amount_cents) != int(row["amount_cents"]):
                raise WithdrawalError(
                    409, "amount_mismatch",
                    "Provider confirmation amount does not match the withdrawal request.",
                )
        with connection:
            connection.execute(
                "UPDATE withdrawal_requests SET status = ?, provider_reference = COALESCE(?, provider_reference), "
                "failure_code = ?, updated_at = ? WHERE request_id = ?",
                (
                    target,
                    provider_reference or None,
                    "provider_failed" if target == "failed" else None,
                    utc_now(),
                    request_id,
                ),
            )
            _audit(
                connection, request_id=request_id, from_status=current,
                to_status=target, actor=actor, note=note,
                provider_event_id=provider_event_id,
            )
        updated = _fetch_request(connection, request_id=request_id)
    return _public(updated or {})


def verify_webhook_signature(
    raw_body: bytes, timestamp: Any, signature: Any, secret: str
) -> bool:
    """HMAC-SHA256 over ``timestamp + '.' + raw_body`` with a freshness window."""
    if not secret:
        return False
    try:
        stamp = int(str(timestamp or "").strip())
    except (TypeError, ValueError):
        return False
    if abs(int(__import__("time").time()) - stamp) > 300:
        return False
    expected = hmac.new(
        secret.encode("utf-8"),
        f"{stamp}.".encode("utf-8") + raw_body,
        hashlib.sha256,
    ).hexdigest()
    provided = str(signature or "").strip().lower()
    return hmac.compare_digest(expected, provided)
