"""Shared payment transaction ledger (EcoCash + credit/debit card).

Safety model (enforced here, not just in the UI):

* Modes come only from operator environment configuration (EcoCash via
  ``get_payment_config``, cards via ``get_card_payment_config``). Both default
  to ``unavailable`` (fail-closed); ``sandbox`` enables mock providers for
  development/tests; ``live`` is recognised but **never activated** by this
  codebase — creating a transaction raises ``provider_unavailable``.
* Card payments are designed for an authorised gateway's hosted checkout or
  secure tokenised components: this service never receives, stores or logs
  raw card numbers, expiry dates or CVVs, and the live card adapter stays
  inert until a real gateway contract supplies its verified endpoints.
* These functions never read or write paper-trading accounts. Payment
  transactions live in their own tables, so no callback or frontend message
  can credit, debit, or otherwise move a (virtual) paper balance.
* State machine: ``pending`` -> ``successful`` | ``failed`` | ``cancelled``.
  Terminal states are immutable; duplicate confirmations are idempotent
  replays, conflicting ones are rejected.
* Provider callbacks are trusted only after an HMAC-SHA256 signature check
  over ``timestamp + "." + raw_body`` with a constant-time comparison and a
  timestamp tolerance window. Without a configured callback secret the
  callback endpoint fails closed (503) and changes nothing.
* Audit events record reference/status/actor only — never secrets, amounts
  are kept out of log lines, and no raw callback payload is stored.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import sqlite3
import time
import urllib.parse
import uuid
from typing import Any

from app.integrations.payments import (
    PaymentProviderConfig,
    get_card_payment_config,
    get_payment_config,
)
from app.integrations.paynow import (
    PaynowError,
    amount_to_cents,
    map_paynow_status,
    sandbox_client,
    verify_paynow_message,
)
from app.services.paper_storage import connect, utc_now

logger = logging.getLogger(__name__)

ECOCASH_PROVIDER_ID = "ecocash"
CARD_PROVIDER_ID = "card_gateway"
PROVIDER_ID = ECOCASH_PROVIDER_ID  # backwards-compatible alias (EcoCash default)
PROVIDER_METHODS = {
    ECOCASH_PROVIDER_ID: "ecocash",
    CARD_PROVIDER_ID: "card",
}
METHOD_PROVIDERS = {method: provider for provider, method in PROVIDER_METHODS.items()}
REFERENCE_PREFIXES = {
    ECOCASH_PROVIDER_ID: "ECO",
    CARD_PROVIDER_ID: "CRD",
}
CARD_PROVIDER_ALIASES = {"card", "card_gateway", "cards", "visa_mastercard"}
KINDS = {"deposit", "withdrawal"}
STATUSES = {"pending", "successful", "failed", "cancelled"}
TERMINAL_STATUSES = {"successful", "failed", "cancelled"}
REFUND_STATUSES = {"none", "pending", "successful", "failed"}
SETTLEMENT_STATUSES = {"unsettled", "settled", "rejected"}
CALLBACK_TOLERANCE_SECONDS = 300
SELECTED_METHODS = frozenset(
    {"ecocash", "visa", "mastercard", "onemoney", "telecash", "paynow"}
)
SELECTED_METHOD_PROVIDERS = {
    "ecocash": ECOCASH_PROVIDER_ID,
    "onemoney": ECOCASH_PROVIDER_ID,
    "telecash": ECOCASH_PROVIDER_ID,
    "paynow": ECOCASH_PROVIDER_ID,
    "visa": CARD_PROVIDER_ID,
    "mastercard": CARD_PROVIDER_ID,
}

_COLUMNS = (
    "provider", "payment_method", "reference", "user_id", "kind", "amount_cents",
    "currency", "status", "mode", "client_reference", "provider_event_id",
    "failure_code", "refund_status", "merchant_owner_user_id",
    "provider_payment_id", "browser_url", "poll_url", "initiation_status",
    "last_provider_status", "last_status_check_at", "created_at", "updated_at",
    "selected_method", "settlement_status", "customer_email",
)
# The poll URL, customer email and merchant owner id are deliberately private
# server-side state: customers see only their own row's safe hosted browser URL
# and initiation/status labels, never another user's data or the owner's
# merchant association.
_PUBLIC_FIELDS = (
    "provider", "payment_method", "selected_method", "reference", "kind",
    "amount_cents", "currency", "status", "refund_status", "mode",
    "client_reference", "failure_code", "provider_payment_id",
    "initiation_status", "last_provider_status", "last_status_check_at",
    "settlement_status", "created_at", "updated_at",
)


class PaymentError(Exception):
    """Safe, typed payment failure mapped to HTTP by the API layer."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _validation(message: str) -> PaymentError:
    return PaymentError(422, "validation_failed", message)


def _not_found() -> PaymentError:
    return PaymentError(404, "transaction_not_found", "Payment transaction not found.")


def _unavailable(config: PaymentProviderConfig) -> PaymentError:
    if config.mode == "live" and not config.configured:
        return PaymentError(
            503, "provider_not_configured",
            "Payment provider is not configured by the operator.",
        )
    return PaymentError(
        503, "provider_unavailable",
        "Payments are unavailable. No live payment processing is active.",
    )


def _normalize_provider_method(
    provider_id: Any = None, payment_method: Any = None
) -> tuple[str, str]:
    """Resolve (provider_id, payment_method), rejecting mismatched pairs."""
    provider_text = str(provider_id).strip().lower() if provider_id is not None else ""
    method_text = str(payment_method).strip().lower() if payment_method is not None else ""
    if provider_text in CARD_PROVIDER_ALIASES:
        provider_text = CARD_PROVIDER_ID
    if provider_text and provider_text not in PROVIDER_METHODS:
        raise _validation("Unsupported payment provider.")
    if method_text and method_text not in METHOD_PROVIDERS:
        raise _validation("Unsupported payment method.")
    if provider_text and method_text and PROVIDER_METHODS[provider_text] != method_text:
        raise _validation("Payment provider does not match payment method.")
    if not provider_text and method_text:
        provider_text = METHOD_PROVIDERS[method_text]
    if not provider_text:
        provider_text = ECOCASH_PROVIDER_ID
    return provider_text, PROVIDER_METHODS[provider_text]


def _resolve_config(
    provider_id: str, config: PaymentProviderConfig | None = None
) -> PaymentProviderConfig:
    if config is not None:
        return config
    if provider_id == CARD_PROVIDER_ID:
        return get_card_payment_config()
    return get_payment_config()


# ---------------------------------------------------------------------------
# Provider interface
# ---------------------------------------------------------------------------

class PaymentProvider:
    """Minimal provider contract every payment mode must satisfy."""

    provider_id = ECOCASH_PROVIDER_ID

    def __init__(self, config: PaymentProviderConfig) -> None:
        self.config = config

    @property
    def payment_method(self) -> str:
        return PROVIDER_METHODS.get(self.provider_id, self.config.payment_method)

    def create_transaction(self, **kwargs: Any) -> dict[str, Any]:
        raise _unavailable(self.config)

    def verify_callback(self, raw_body: bytes, timestamp: Any, signature: Any) -> bool:
        return verify_callback_signature(
            raw_body, timestamp, signature, self.config.callback_secret
        )


class SandboxEcoCashProvider(PaymentProvider):
    """EcoCash mock provider: creates pending rows only."""

    provider_id = ECOCASH_PROVIDER_ID

    def create_transaction(self, **kwargs: Any) -> dict[str, Any]:
        return _create_pending(config=self.config, **kwargs)


class SandboxCardGatewayProvider(PaymentProvider):
    """Card mock provider modelling the gateway hosted-checkout lifecycle.

    Creates pending rows only. In a live integration this is where the server
    would create a hosted-checkout session with the authorised gateway (via
    its verified API) and redirect the customer there; card details would
    never touch Chattrader. The mock therefore never accepts card fields.
    """

    provider_id = CARD_PROVIDER_ID

    def create_transaction(self, **kwargs: Any) -> dict[str, Any]:
        return _create_pending(config=self.config, **kwargs)


class UnavailableEcoCashProvider(PaymentProvider):
    """EcoCash default fail-closed provider (mode=unavailable)."""

    provider_id = ECOCASH_PROVIDER_ID


class UnavailableCardGatewayProvider(PaymentProvider):
    """Card default fail-closed provider (mode=unavailable)."""

    provider_id = CARD_PROVIDER_ID


class LiveEcoCashProvider(PaymentProvider):
    """Live credentials may exist, but live processing stays inert here.

    A future authorised integration must replace this class with a verified
    provider client; creating transactions remains unavailable until then.
    """

    provider_id = ECOCASH_PROVIDER_ID

    def create_transaction(self, **kwargs: Any) -> dict[str, Any]:
        raise _unavailable(self.config)


class LiveCardGatewayProvider(PaymentProvider):
    """Authorised-gateway placeholder: recognised, never activated here.

    A future merchant-approved integration must replace this class with the
    gateway's verified hosted-checkout/tokenised client (its official sandbox
    first) before any live card transaction can be created.
    """

    provider_id = CARD_PROVIDER_ID

    def create_transaction(self, **kwargs: Any) -> dict[str, Any]:
        raise _unavailable(self.config)


_SANDBOX_PROVIDERS = {
    ECOCASH_PROVIDER_ID: SandboxEcoCashProvider,
    CARD_PROVIDER_ID: SandboxCardGatewayProvider,
}
_LIVE_PROVIDERS = {
    ECOCASH_PROVIDER_ID: LiveEcoCashProvider,
    CARD_PROVIDER_ID: LiveCardGatewayProvider,
}
_UNAVAILABLE_PROVIDERS = {
    ECOCASH_PROVIDER_ID: UnavailableEcoCashProvider,
    CARD_PROVIDER_ID: UnavailableCardGatewayProvider,
}


def get_payment_provider(
    config: PaymentProviderConfig | None = None,
    provider_id: str = ECOCASH_PROVIDER_ID,
) -> PaymentProvider:
    # An explicitly supplied config determines its own provider identity.
    requested = (getattr(config, "provider_id", "") if config is not None else "") or provider_id
    config_provider, _method = _normalize_provider_method(provider_id=requested)
    resolved = config or _resolve_config(config_provider)
    if resolved.mode == "sandbox":
        return _SANDBOX_PROVIDERS[config_provider](resolved)
    if resolved.mode == "live":
        return _LIVE_PROVIDERS[config_provider](resolved)
    return _UNAVAILABLE_PROVIDERS[config_provider](resolved)


# ---------------------------------------------------------------------------
# Row helpers
# ---------------------------------------------------------------------------

def _to_dict(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    if isinstance(row, dict):
        return dict(row)
    try:
        return {key: row[key] for key in row.keys()}
    except Exception:
        return {column: row[index] for index, column in enumerate(_COLUMNS) if index < len(row)}


def _public(row: dict[str, Any]) -> dict[str, Any]:
    payload = {field: row.get(field) for field in _PUBLIC_FIELDS}
    payload["customer_user_id"] = row.get("user_id")
    payload["checkout_url"] = row.get("browser_url") or None
    return payload


def _is_unique_violation(error: Exception) -> bool:
    if isinstance(error, sqlite3.IntegrityError):
        return True
    text = f"{type(error).__name__} {error}".lower()
    return "unique" in text or "duplicate" in text


def _fetch(
    connection: Any, *, provider: str | None, reference: str, user_id: int | None = None
) -> dict[str, Any] | None:
    # References carry a provider prefix (ECO-/CRD-) and are globally unique,
    # so owner-scoped lookups may omit the provider filter.
    query = f"SELECT {', '.join(_COLUMNS)} FROM payment_transactions WHERE reference = ?"
    params: list[Any] = [reference]
    if provider:
        query = (
            f"SELECT {', '.join(_COLUMNS)} FROM payment_transactions "
            "WHERE provider = ? AND reference = ?"
        )
        params = [provider, reference]
    if user_id is not None:
        query += " AND user_id = ?"
        params.append(int(user_id))
    return _to_dict(connection.execute(query, tuple(params)).fetchone())


def _fetch_by_event(
    connection: Any, *, provider: str, provider_event_id: str
) -> dict[str, Any] | None:
    query = (
        f"SELECT {', '.join(_COLUMNS)} FROM payment_transactions "
        "WHERE provider = ? AND provider_event_id = ?"
    )
    return _to_dict(connection.execute(query, (provider, provider_event_id)).fetchone())


def _fetch_by_client_reference(
    connection: Any, *, user_id: int, client_reference: str
) -> dict[str, Any] | None:
    query = (
        f"SELECT {', '.join(_COLUMNS)} FROM payment_transactions "
        "WHERE user_id = ? AND client_reference = ?"
    )
    return _to_dict(connection.execute(query, (int(user_id), client_reference)).fetchone())


def _audit(
    connection: Any, *, reference: str, event_type: str,
    from_status: str | None, to_status: str | None, actor: str,
    provider: str = ECOCASH_PROVIDER_ID,
) -> None:
    connection.execute(
        "INSERT INTO payment_events "
        "(provider, reference, event_type, from_status, to_status, actor, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (provider, reference, event_type, from_status, to_status, actor, utc_now()),
    )
    logger.info(
        "payment provider=%s event=%s reference=%s from=%s to=%s actor=%s",
        provider, event_type, reference, from_status, to_status, actor,
    )


def _validate_create(
    *, kind: Any, amount_cents: Any, currency: Any, client_reference: Any,
    provider_id: Any = None, payment_method: Any = None,
) -> tuple[str, str, str, int, str, str | None]:
    provider_text, method_text = _normalize_provider_method(provider_id, payment_method)
    if kind not in KINDS:
        raise _validation("kind must be deposit or withdrawal.")
    if method_text == "card" and kind != "deposit":
        raise _validation(
            "Card payments are deposits via gateway checkout; refunds are tracked separately."
        )
    if isinstance(amount_cents, bool) or not isinstance(amount_cents, int):
        raise _validation("amount_cents must be a positive integer.")
    if amount_cents <= 0 or amount_cents > 100_000_000:
        raise _validation("amount_cents is out of the supported range.")
    currency_text = "" if currency is None else str(currency).strip().upper()
    if method_text == "card" and not currency_text:
        raise _validation("currency is required for card payments.")
    if currency_text and not re.fullmatch(r"[A-Z]{3}", currency_text):
        raise _validation("currency must be a three-letter code.")
    client_text = None
    if client_reference is not None:
        client_text = str(client_reference).strip() or None
        if client_text is not None and len(client_text) > 128:
            raise _validation("client_reference is too long.")
    return provider_text, method_text, str(kind), int(amount_cents), currency_text, client_text


def _validate_selected_method(selected_method: Any, provider_text: str) -> str | None:
    if selected_method is None or selected_method == "":
        return None
    text = str(selected_method).strip().lower()
    if text not in SELECTED_METHODS:
        raise _validation("Unsupported selected payment method.")
    if SELECTED_METHOD_PROVIDERS[text] != provider_text:
        raise _validation("Selected payment method does not match the payment provider.")
    return text


def _create_pending(
    *, config: PaymentProviderConfig, user_id: int, kind: str, amount_cents: int,
    currency: str, client_reference: str | None,
    provider_id: Any = None, payment_method: Any = None,
    merchant_owner_user_id: int | None = None,
    selected_method: Any = None, customer_email: Any = None,
    db_path: Any = None, postgres: bool | None = None,
) -> dict[str, Any]:
    provider_text, method_text = _normalize_provider_method(
        provider_id if provider_id is not None else config.provider_id,
        payment_method if payment_method is not None else config.payment_method,
    )
    selected_text = _validate_selected_method(selected_method, provider_text)
    email_text = str(customer_email or "").strip()[:254] or None
    prefix = REFERENCE_PREFIXES[provider_text]
    with connect(db_path, postgres=postgres) as connection:
        if client_reference:
            existing = _fetch_by_client_reference(
                connection, user_id=int(user_id), client_reference=client_reference
            )
            if existing is not None:
                if (
                    existing.get("provider") == provider_text
                    and existing.get("payment_method", method_text) == method_text
                    and existing["kind"] == kind
                    and int(existing["amount_cents"]) == amount_cents
                    and (existing["currency"] or "") == currency
                ):
                    return _public(existing)
                raise PaymentError(
                    409, "duplicate_reference_conflict",
                    "client_reference was already used with different details.",
                )
        for _attempt in range(3):
            reference = f"{prefix}-{uuid.uuid4().hex}"
            stamp = utc_now()
            record = {
                "provider": provider_text,
                "payment_method": method_text,
                "reference": reference,
                "user_id": int(user_id),
                "kind": kind,
                "amount_cents": int(amount_cents),
                "currency": currency,
                "status": "pending",
                "mode": "sandbox",
                "client_reference": client_reference,
                "provider_event_id": None,
                "failure_code": None,
                "refund_status": "none",
                "merchant_owner_user_id": (
                    int(merchant_owner_user_id) if merchant_owner_user_id is not None else None
                ),
                "provider_payment_id": None,
                "browser_url": None,
                "poll_url": None,
                "initiation_status": "not_initiated",
                "last_provider_status": None,
                "last_status_check_at": None,
                "created_at": stamp,
                "updated_at": stamp,
                "selected_method": selected_text,
                "settlement_status": "unsettled",
                "customer_email": email_text,
            }
            columns = ", ".join(_COLUMNS)
            placeholders = ", ".join("?" for _ in _COLUMNS)
            try:
                with connection:
                    connection.execute(
                        f"INSERT INTO payment_transactions ({columns}) VALUES ({placeholders})",
                        tuple(record[column] for column in _COLUMNS),
                    )
                    _audit(
                        connection, reference=reference, event_type="created",
                        from_status=None, to_status="pending", actor="user",
                        provider=provider_text,
                    )
                row = _fetch(connection, provider=provider_text, reference=reference, user_id=int(user_id))
                if row is not None:
                    return _public(row)
            except Exception as error:  # unique races: idempotent replay or retry
                if not _is_unique_violation(error):
                    raise
                if client_reference:
                    existing = _fetch_by_client_reference(
                        connection, user_id=int(user_id), client_reference=client_reference
                    )
                    if existing is not None and existing.get("provider") == provider_text:
                        return _public(existing)
                continue
    raise PaymentError(409, "duplicate_reference_conflict", "Could not allocate a transaction reference.")


def create_payment_transaction(
    *, user_id: int, kind: Any, amount_cents: Any, currency: Any = "",
    client_reference: Any = None, config: PaymentProviderConfig | None = None,
    provider_id: Any = None, payment_method: Any = None,
    merchant_owner_user_id: int | None = None,
    selected_method: Any = None, customer_email: Any = None,
    db_path: Any = None, postgres: bool | None = None,
) -> dict[str, Any]:
    """Create a pending transaction through the selected provider.

    Only sandbox providers can create rows today; unavailable/live modes raise
    a typed 503. Successful creation never moves any balance. ``provider_id``
    defaults to EcoCash; ``payment_method`` (``ecocash``/``card``) selects the
    provider when ``provider_id`` is omitted.
    """
    provider_text, method_text, kind_text, amount, currency_text, client_text = _validate_create(
        kind=kind, amount_cents=amount_cents, currency=currency,
        client_reference=client_reference,
        provider_id=provider_id, payment_method=payment_method,
    )
    provider = get_payment_provider(config, provider_id=provider_text)
    return provider.create_transaction(
        user_id=int(user_id), kind=kind_text, amount_cents=amount,
        currency=currency_text, client_reference=client_text,
        provider_id=provider_text, payment_method=method_text,
        merchant_owner_user_id=merchant_owner_user_id,
        selected_method=selected_method, customer_email=customer_email,
        db_path=db_path, postgres=postgres,
    )


def owner_payment_dashboard(
    *, limit: int = 200, db_path: Any = None, postgres: bool | None = None
) -> dict[str, Any]:
    """Owner-only settlement report over the shared payment ledger.

    Exposes safe business fields only (reference, customer email, date, amount,
    currency, selected method, provider verification status, settlement status).
    Never reads paper-trading balances or any provider secret, poll URL or token.
    """
    bounded = max(1, min(500, int(limit)))
    with connect(db_path, postgres=postgres) as connection:
        rows = connection.execute(
            "SELECT * FROM payment_transactions "
            "ORDER BY created_at DESC, reference DESC LIMIT ?",
            (bounded,),
        ).fetchall()
    items = [_to_dict(row) or {} for row in (rows or [])]
    totals_by_currency: dict[str, dict[str, int]] = {}
    totals_by_status: dict[str, int] = {}
    by_method: dict[str, dict[str, int]] = {}
    for item in items:
        currency = str(item.get("currency") or "USD")
        status = str(item.get("status") or "pending")
        method = str(item.get("selected_method") or item.get("payment_method") or "unknown")
        amount = int(item.get("amount_cents") or 0)
        if item.get("kind") == "deposit" and status == "successful":
            bucket = totals_by_currency.setdefault(
                currency, {"deposited_cents": 0, "deposit_count": 0, "settled_cents": 0}
            )
            bucket["deposited_cents"] += amount
            bucket["deposit_count"] += 1
            if item.get("settlement_status") == "settled":
                bucket["settled_cents"] += amount
        totals_by_status[status] = totals_by_status.get(status, 0) + 1
        method_bucket = by_method.setdefault(method, {"count": 0, "verified_cents": 0})
        method_bucket["count"] += 1
        if status == "successful":
            method_bucket["verified_cents"] += amount
    transactions = [
        {
            "reference": item.get("reference"),
            "customer_email": item.get("customer_email"),
            "customer_user_id": item.get("user_id"),
            "kind": item.get("kind"),
            "selected_method": item.get("selected_method") or item.get("payment_method"),
            "amount_cents": item.get("amount_cents"),
            "currency": item.get("currency"),
            "status": item.get("status"),
            "provider_verification_status": (
                "verified_by_provider_callback"
                if item.get("status") in {"successful", "failed", "cancelled"}
                and item.get("provider_event_id")
                else "awaiting_provider_verification"
            ),
            "settlement_status": item.get("settlement_status") or "unsettled",
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
        }
        for item in items
    ]
    return {
        "totals_by_currency": totals_by_currency,
        "totals_by_status": totals_by_status,
        "by_method": by_method,
        "transactions": transactions,
        "note": (
            "Provider verification comes only from signed server-side callbacks; "
            "browser redirects never mark a payment successful. Settlement is "
            "recorded only after the operator confirms Paynow settlement into "
            "the registered receiving account."
        ),
    }


def set_payment_settlement_status(
    *, reference: str, settlement_status: Any, db_path: Any = None,
    postgres: bool | None = None,
) -> dict[str, Any]:
    """Owner-only settlement annotation on an already provider-verified deposit."""
    status = str(settlement_status or "").strip().lower()
    if status not in SETTLEMENT_STATUSES:
        raise _validation("Unsupported settlement status.")
    with connect(db_path, postgres=postgres) as connection:
        row = connection.execute(
            "SELECT * FROM payment_transactions WHERE reference = ?", (str(reference),)
        ).fetchone()
        item = _to_dict(row)
        if item is None:
            raise _not_found()
        if item.get("status") != "successful":
            raise PaymentError(
                409, "not_provider_verified",
                "Only provider-verified successful payments can be marked settled.",
            )
        with connection:
            connection.execute(
                "UPDATE payment_transactions SET settlement_status = ?, updated_at = ? "
                "WHERE reference = ?",
                (status, utc_now(), str(reference)),
            )
            _audit(
                connection, reference=str(reference), event_type="settlement_updated",
                from_status=str(item.get("settlement_status") or "unsettled"),
                to_status=status, actor="owner",
                provider=str(item.get("provider") or ECOCASH_PROVIDER_ID),
            )
        updated = connection.execute(
            "SELECT * FROM payment_transactions WHERE reference = ?", (str(reference),)
        ).fetchone()
    return _public(_to_dict(updated) or {})


def list_payment_transactions(
    *, user_id: int, limit: int = 50, provider_id: Any = None,
    payment_method: Any = None, db_path: Any = None, postgres: bool | None = None
) -> list[dict[str, Any]]:
    bounded = max(1, min(200, int(limit)))
    filters: list[str] = []
    params: list[Any] = [int(user_id)]
    if provider_id is not None or payment_method is not None:
        provider_text, method_text = _normalize_provider_method(provider_id, payment_method)
        filters.append("provider = ?")
        params.append(provider_text)
        filters.append("payment_method = ?")
        params.append(method_text)
    where = "WHERE user_id = ?" + (" AND " + " AND ".join(filters) if filters else "")
    with connect(db_path, postgres=postgres) as connection:
        rows = connection.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM payment_transactions "
            f"{where} ORDER BY created_at DESC, reference DESC LIMIT ?",
            (*params, bounded),
        ).fetchall()
    return [_public(_to_dict(row)) for row in (rows or [])]


def get_payment_transaction(
    *, user_id: int, reference: str, db_path: Any = None, postgres: bool | None = None
) -> dict[str, Any] | None:
    with connect(db_path, postgres=postgres) as connection:
        row = _fetch(connection, provider=None, reference=str(reference), user_id=int(user_id))
    return _public(row) if row is not None else None


def _transition_pending(
    connection: Any, *, row: dict[str, Any], to_status: str, actor: str,
    event_type: str, provider_event_id: str | None = None,
    failure_code: str | None = None,
) -> dict[str, Any]:
    if row["status"] == to_status and row["status"] in TERMINAL_STATUSES:
        return _public(row)
    if row["status"] != "pending":
        raise PaymentError(
            409, "invalid_transition",
            "Transaction is already in a terminal state and cannot change.",
        )
    provider_text = str(row.get("provider") or ECOCASH_PROVIDER_ID)
    stamp = utc_now()
    with connection:
        cursor = connection.execute(
            "UPDATE payment_transactions SET status = ?, provider_event_id = ?, "
            "failure_code = ?, updated_at = ? "
            "WHERE provider = ? AND reference = ? AND status = 'pending'",
            (
                to_status, provider_event_id, failure_code, stamp,
                provider_text, row["reference"],
            ),
        )
        if getattr(cursor, "rowcount", 0) != 1:
            raise PaymentError(409, "invalid_transition", "Transaction state changed concurrently.")
        _audit(
            connection, reference=str(row["reference"]), event_type=event_type,
            from_status="pending", to_status=to_status, actor=actor,
            provider=provider_text,
        )
    updated = _fetch(connection, provider=provider_text, reference=str(row["reference"]))
    if updated is None:  # pragma: no cover - row was just updated
        raise _not_found()
    return _public(updated)


def _owned_pending(
    connection: Any, *, user_id: int, reference: str
) -> dict[str, Any]:
    row = _fetch(
        connection, provider=None, reference=str(reference), user_id=int(user_id)
    )
    if row is None:
        raise _not_found()
    return row


def cancel_payment_transaction(
    *, user_id: int, reference: str, db_path: Any = None, postgres: bool | None = None
) -> dict[str, Any]:
    with connect(db_path, postgres=postgres) as connection:
        row = _owned_pending(connection, user_id=int(user_id), reference=reference)
        return _transition_pending(
            connection, row=row, to_status="cancelled", actor="user",
            event_type="cancelled",
        )


def confirm_sandbox_transaction(
    *, user_id: int, reference: str, outcome: Any,
    config: PaymentProviderConfig | None = None,
    db_path: Any = None, postgres: bool | None = None,
) -> dict[str, Any]:
    """Apply a mock provider outcome. Sandbox only; never moves balances.

    Outcomes: ``successful``, ``failed`` and ``cancelled``; cards also accept
    ``declined`` (recorded as ``failed`` with failure_code ``card_declined``),
    mirroring a gateway decline without ever handling card details here.
    """
    with connect(db_path, postgres=postgres) as connection:
        row = _owned_pending(connection, user_id=int(user_id), reference=reference)
        provider_text = str(row.get("provider") or ECOCASH_PROVIDER_ID)
        resolved = _resolve_config(provider_text, config)
        if not resolved.sandbox_enabled:
            raise PaymentError(503, "provider_unavailable", "Sandbox confirmation is not enabled.")
        outcome_text = str(outcome).strip().lower() if outcome is not None else ""
        if outcome_text == "declined" and provider_text == CARD_PROVIDER_ID:
            to_status, failure_code = "failed", "card_declined"
        elif outcome_text == "successful":
            to_status, failure_code = "successful", None
        elif outcome_text == "failed":
            to_status = "failed"
            failure_code = "card_declined" if provider_text == CARD_PROVIDER_ID else "sandbox_failed"
        elif outcome_text == "cancelled":
            to_status, failure_code = "cancelled", None
        else:
            raise _validation("outcome must be successful, failed or cancelled.")
        return _transition_pending(
            connection, row=row, to_status=to_status, actor="sandbox_mock",
            event_type="sandbox_confirmed", failure_code=failure_code,
        )


def _refund_transition(
    connection: Any, *, row: dict[str, Any], expected_from: str, to_status: str,
    event_type: str, actor: str,
) -> dict[str, Any]:
    provider_text = str(row.get("provider") or ECOCASH_PROVIDER_ID)
    stamp = utc_now()
    with connection:
        cursor = connection.execute(
            "UPDATE payment_transactions SET refund_status = ?, updated_at = ? "
            "WHERE provider = ? AND reference = ? AND refund_status = ?",
            (to_status, stamp, provider_text, row["reference"], expected_from),
        )
        if getattr(cursor, "rowcount", 0) != 1:
            raise PaymentError(409, "invalid_transition", "Refund state changed concurrently.")
        _audit(
            connection, reference=str(row["reference"]), event_type=event_type,
            from_status=expected_from, to_status=to_status, actor=actor,
            provider=provider_text,
        )
    updated = _fetch(connection, provider=provider_text, reference=str(row["reference"]))
    if updated is None:  # pragma: no cover - row was just updated
        raise _not_found()
    return _public(updated)


def request_payment_refund(
    *, user_id: int, reference: str, db_path: Any = None, postgres: bool | None = None
) -> dict[str, Any]:
    """Request a refund for the caller's successful card payment.

    Refund status is tracked separately from payment status: the transaction
    stays ``successful`` while its refund moves none -> pending. Requesting
    again while pending/successful is an idempotent replay.
    """
    with connect(db_path, postgres=postgres) as connection:
        row = _owned_pending(connection, user_id=int(user_id), reference=reference)
        if str(row.get("provider") or "") != CARD_PROVIDER_ID:
            raise PaymentError(409, "refund_not_supported", "Refunds are tracked for card payments only.")
        current = str(row.get("refund_status") or "none")
        if current in {"pending", "successful"}:
            return _public(row)
        if row["status"] != "successful":
            raise PaymentError(409, "invalid_transition", "Only successful payments can be refunded.")
        return _refund_transition(
            connection, row=row, expected_from=current, to_status="pending",
            event_type="refund_requested", actor="user",
        )


def confirm_sandbox_refund(
    *, user_id: int, reference: str, outcome: Any,
    config: PaymentProviderConfig | None = None,
    db_path: Any = None, postgres: bool | None = None,
) -> dict[str, Any]:
    """Apply a mock gateway refund outcome (sandbox cards only)."""
    with connect(db_path, postgres=postgres) as connection:
        row = _owned_pending(connection, user_id=int(user_id), reference=reference)
        if str(row.get("provider") or "") != CARD_PROVIDER_ID:
            raise PaymentError(409, "refund_not_supported", "Refunds are tracked for card payments only.")
        resolved = _resolve_config(CARD_PROVIDER_ID, config)
        if not resolved.sandbox_enabled:
            raise PaymentError(503, "provider_unavailable", "Sandbox refund confirmation is not enabled.")
        outcome_text = str(outcome).strip().lower() if outcome is not None else ""
        if outcome_text not in {"successful", "failed"}:
            raise _validation("outcome must be successful or failed.")
        current = str(row.get("refund_status") or "none")
        if current == outcome_text:
            return _public(row)
        if current != "pending":
            raise PaymentError(409, "invalid_transition", "Refund is not awaiting confirmation.")
        return _refund_transition(
            connection, row=row, expected_from="pending", to_status=outcome_text,
            event_type="sandbox_refund_confirmed", actor="sandbox_mock",
        )


def verify_callback_signature(
    raw_body: bytes, timestamp: Any, signature: Any, secret: str, *,
    now_epoch: int | None = None,
) -> bool:
    """Constant-time HMAC verification with a freshness window."""
    if not secret or timestamp is None or signature is None:
        return False
    try:
        stamp = int(str(timestamp).strip())
    except (TypeError, ValueError):
        return False
    now = int(time.time()) if now_epoch is None else int(now_epoch)
    if abs(now - stamp) > CALLBACK_TOLERANCE_SECONDS:
        return False
    provided = str(signature).strip()
    if provided.lower().startswith("sha256="):
        provided = provided.split("=", 1)[1].strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", provided):
        return False
    expected = hmac.new(
        str(secret).encode("utf-8"),
        f"{stamp}.".encode("utf-8") + bytes(raw_body),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, provided.lower())


def apply_provider_callback(
    raw_body: bytes, timestamp: Any, signature: Any, *,
    provider_id: Any = ECOCASH_PROVIDER_ID,
    config: PaymentProviderConfig | None = None,
    db_path: Any = None, postgres: bool | None = None,
) -> dict[str, Any]:
    """Verify and apply a provider callback. Signature is the trust root.

    The callback is scoped to one provider (EcoCash or the card gateway):
    a transaction reference from the other provider is therefore not found.
    Card callbacks may report ``declined``, normalised to ``failed``.
    """
    provider_text, _method = _normalize_provider_method(provider_id=provider_id)
    resolved = _resolve_config(provider_text, config)
    if not resolved.callback_secret:
        raise PaymentError(
            503, "provider_not_configured",
            "Payment callback verification is not configured.",
        )
    if not verify_callback_signature(raw_body, timestamp, signature, resolved.callback_secret):
        logger.warning("payment callback rejected: invalid signature or stale timestamp")
        raise PaymentError(
            401, "invalid_callback_signature", "Payment callback verification failed."
        )
    try:
        payload = json.loads(bytes(raw_body).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _validation("Callback body must be valid JSON.") from None
    if not isinstance(payload, dict):
        raise _validation("Callback body must be a JSON object.")
    reference = payload.get("reference")
    status = payload.get("status")
    event_id = payload.get("provider_event_id")
    if not isinstance(reference, str) or not reference.strip() or len(reference) > 128:
        raise _validation("Callback reference is missing or invalid.")
    declined = status == "declined" and provider_text == CARD_PROVIDER_ID
    if declined:
        status = "failed"
    if status not in TERMINAL_STATUSES:
        raise _validation("Callback status must be successful, failed or cancelled.")
    if not isinstance(event_id, str) or not event_id.strip() or len(event_id) > 128:
        raise _validation("Callback provider_event_id is missing or invalid.")
    amount = payload.get("amount_cents")
    if amount is not None and (isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0):
        raise _validation("Callback amount_cents is invalid.")

    if status == "failed":
        callback_failure = "card_declined" if declined else "provider_reported_failure"
    else:
        callback_failure = None

    with connect(db_path, postgres=postgres) as connection:
        already = _fetch_by_event(
            connection, provider=provider_text, provider_event_id=event_id
        )
        if already is not None:
            return _public(already)
        row = _fetch(connection, provider=provider_text, reference=reference)
        if row is None:
            raise _not_found()
        if amount is not None and int(row["amount_cents"]) != int(amount):
            raise _validation("Callback amount does not match the transaction.")
        try:
            return _transition_pending(
                connection, row=row, to_status=str(status), actor="provider_callback",
                event_type="provider_callback_applied",
                provider_event_id=event_id,
                failure_code=callback_failure,
            )
        except Exception as error:
            if _is_unique_violation(error):
                existing = _fetch_by_event(
                    connection, provider=provider_text, provider_event_id=event_id
                )
                if existing is not None:
                    return _public(existing)
            raise


# ---------------------------------------------------------------------------
# Sandbox provider initiation, status polling and signed status updates
# ---------------------------------------------------------------------------

# Provider transport failures are always surfaced as typed, credential-free
# errors. No timeout or malformed reply is ever turned into a success.
_PROVIDER_ERROR_MAP = {
    "provider_not_configured": (503, "provider_not_configured"),
    "provider_unavailable": (503, "provider_unavailable"),
    "provider_timeout": (504, "provider_timeout"),
    "provider_error": (502, "provider_error"),
    "provider_rejected": (502, "provider_rejected"),
    "invalid_provider_signature": (502, "invalid_provider_signature"),
    "provider_response_invalid": (502, "provider_response_invalid"),
    "provider_reference_mismatch": (502, "provider_reference_mismatch"),
    "provider_amount_mismatch": (502, "provider_amount_mismatch"),
    "provider_status_unrecognized": (502, "provider_status_unrecognized"),
}


def _provider_error(error: PaynowError) -> PaymentError:
    status_code, code = _PROVIDER_ERROR_MAP.get(error.code, (502, "provider_error"))
    return PaymentError(status_code, code, error.message)


def _provider_event_id(provider_payment_id: str, raw_status: str) -> str:
    """Stable provider event id; repeated polls of one state are idempotent."""
    return f"provider:{provider_payment_id}:{raw_status}"[:128]


def _record_provider_state(
    connection: Any, *, row: dict[str, Any], event_type: str,
    initiation_status: str | None = None,
    provider_payment_id: str | None = None,
    browser_url: str | None = None,
    poll_url: str | None = None,
    last_provider_status: str | None = None,
    last_status_check_at: str | None = None,
) -> None:
    """Persist provider-side metadata only; never touches ledger status."""
    values: dict[str, Any] = {"updated_at": utc_now()}
    for column, value in (
        ("initiation_status", initiation_status),
        ("provider_payment_id", provider_payment_id),
        ("browser_url", browser_url),
        ("poll_url", poll_url),
        ("last_provider_status", last_provider_status),
        ("last_status_check_at", last_status_check_at),
    ):
        if value is not None:
            values[column] = str(value)[:2048] if column in {"browser_url", "poll_url"} else value
    assignments = ", ".join(f"{column} = ?" for column in values)
    provider_text = str(row.get("provider") or ECOCASH_PROVIDER_ID)
    with connection:
        connection.execute(
            f"UPDATE payment_transactions SET {assignments} "
            "WHERE provider = ? AND reference = ?",
            (*values.values(), provider_text, row["reference"]),
        )
        _audit(
            connection, reference=str(row["reference"]), event_type=event_type,
            from_status=None, to_status=None, actor="provider_client",
            provider=provider_text,
        )


def _sandbox_client_ready(
    provider_text: str, config: PaymentProviderConfig | None
) -> PaymentProviderConfig:
    resolved = _resolve_config(provider_text, config)
    if not resolved.sandbox_enabled or not resolved.provider_client_ready:
        raise PaymentError(
            503, "provider_unavailable",
            "Sandbox provider is not available. No live processing is active.",
        )
    return resolved


def initiate_sandbox_transaction(
    *, user_id: int, reference: str, post_fn: Any = None,
    config: PaymentProviderConfig | None = None,
    db_path: Any = None, postgres: bool | None = None,
) -> dict[str, Any]:
    """Start the configured sandbox provider's hosted-checkout flow.

    Only server-side operator configuration supplies the integration id/key
    and return/result URLs. The returned row contains a public hosted browser
    URL; the signed poll URL stays private server-side state. A provider
    timeout/error is recorded as a failed initiation and never as a payment.
    """
    with connect(db_path, postgres=postgres) as connection:
        row = _owned_pending(connection, user_id=int(user_id), reference=reference)
        provider_text = str(row.get("provider") or ECOCASH_PROVIDER_ID)
        resolved = _sandbox_client_ready(provider_text, config)
        if str(row.get("status")) in TERMINAL_STATUSES:
            raise PaymentError(
                409, "invalid_transition",
                "Transaction is already in a terminal state and cannot be initiated.",
            )
        existing_initiation = str(row.get("initiation_status") or "not_initiated")
        # Repeating initiation is idempotent: no second provider request.
        if existing_initiation in {"initiated", "checked"}:
            return _public(row)
        try:
            client = sandbox_client(resolved, post_fn=post_fn)
            result = client.initiate(
                reference=str(row["reference"]),
                amount_cents=int(row["amount_cents"]),
                customer_reference=row.get("client_reference"),
            )
        except PaynowError as error:
            failure = _provider_error(error)
            _record_provider_state(
                connection, row=row, event_type="provider_initiation_failed",
                initiation_status="failed", last_provider_status=error.code,
                last_status_check_at=utc_now(),
            )
            raise failure from error
        _record_provider_state(
            connection, row=row, event_type="provider_initiated",
            initiation_status="initiated",
            provider_payment_id=result.provider_payment_id,
            browser_url=result.browser_url,
            poll_url=result.poll_url,
            last_provider_status=result.provider_status,
        )
        updated = _fetch(
            connection, provider=provider_text, reference=str(row["reference"])
        )
        if updated is None:  # pragma: no cover - row was just updated
            raise _not_found()
        return _public(updated)


def check_sandbox_transaction_status(
    *, user_id: int, reference: str, post_fn: Any = None,
    config: PaymentProviderConfig | None = None,
    db_path: Any = None, postgres: bool | None = None,
) -> dict[str, Any]:
    """Poll the configured sandbox provider for an authenticated status.

    A signed ``pending`` response only refreshes the provider label. A signed
    terminal response is applied through the same state machine as a callback,
    with an idempotent provider event id; conflicting terminal states are 409.
    """
    with connect(db_path, postgres=postgres) as connection:
        row = _owned_pending(connection, user_id=int(user_id), reference=reference)
        provider_text = str(row.get("provider") or ECOCASH_PROVIDER_ID)
        resolved = _sandbox_client_ready(provider_text, config)
        if str(row.get("status")) in TERMINAL_STATUSES:
            return _public(row)
        if str(row.get("initiation_status") or "not_initiated") == "not_initiated":
            raise PaymentError(
                409, "provider_not_initiated",
                "Start the sandbox checkout before checking its status.",
            )
        try:
            client = sandbox_client(resolved, post_fn=post_fn)
            result = client.check_status(
                poll_url=str(row.get("poll_url") or ""),
                expected_reference=str(row["reference"]),
                expected_amount_cents=int(row["amount_cents"]),
                provider_payment_id=row.get("provider_payment_id"),
            )
        except PaynowError as error:
            failure = _provider_error(error)
            _record_provider_state(
                connection, row=row, event_type="provider_status_check_failed",
                initiation_status="checked", last_provider_status=error.code,
                last_status_check_at=utc_now(),
            )
            raise failure from error
        _record_provider_state(
            connection, row=row, event_type="provider_status_checked",
            initiation_status="checked",
            provider_payment_id=result.provider_payment_id or None,
            last_provider_status=result.raw_status,
            last_status_check_at=utc_now(),
        )
        updated = _fetch(
            connection, provider=provider_text, reference=str(row["reference"])
        )
        if updated is None:  # pragma: no cover - row was just updated
            raise _not_found()
        if result.status == "pending":
            return _public(updated)
        event_id = _provider_event_id(result.provider_payment_id, result.raw_status)
        if _fetch_by_event(
            connection, provider=provider_text, provider_event_id=event_id
        ) is not None:
            return _public(updated)
        return _transition_pending(
            connection, row=updated, to_status=result.status,
            actor="provider_status_check", event_type="provider_status_applied",
            provider_event_id=event_id, failure_code=result.failure_code,
        )


def apply_paynow_status_update(
    raw_body: bytes, *, config: PaymentProviderConfig | None = None,
    db_path: Any = None, postgres: bool | None = None,
) -> dict[str, Any]:
    """Verify a Paynow-style form status update and apply it to the ledger.

    The whole form body (including its upper-case SHA-512 hash) is verified
    with the server-side integration key. References carry the provider prefix,
    so a card update cannot move an EcoCash row and vice versa. ``pending``
    updates refresh the provider label; terminal updates use the same enforced
    state machine as the JSON callback endpoint.
    """
    # The verification key is only read from server configuration; a caller
    # cannot select it. The reference prefix decides which configured provider
    # key verifies the signed form body.
    try:
        text = bytes(raw_body).decode("utf-8") if raw_body else ""
    except UnicodeDecodeError:
        text = ""
    reference_hint = ""
    for pair in text.split("&"):
        if pair.startswith("reference="):
            reference_hint = urllib.parse.unquote_plus(pair.split("=", 1)[1]).strip()
            break
    provider_text = (
        CARD_PROVIDER_ID
        if reference_hint.upper().startswith("CRD-")
        else ECOCASH_PROVIDER_ID
    )
    resolved = _sandbox_client_ready(provider_text, config)
    if resolved.sandbox_adapter != "paynow":
        raise PaymentError(
            503, "provider_unavailable",
            "Signed status updates are not enabled for this sandbox adapter.",
        )
    fields = verify_paynow_message(raw_body, resolved.api_key)
    if fields is None:
        logger.warning("paynow status update rejected: invalid signature or body")
        raise PaymentError(
            401, "invalid_callback_signature", "Provider status update could not be verified."
        )
    reference = str(fields.get("reference") or "").strip()
    if not reference or len(reference) > 128:
        raise _validation("Provider status update reference is invalid.")
    expected, _method = _normalize_provider_method(provider_id=provider_text)
    if not reference.upper().startswith(REFERENCE_PREFIXES[expected]):
        raise _validation("Provider status update referenced another payment method.")
    if str(fields.get("status") or "").strip().lower() == "error":
        raise PaymentError(502, "provider_rejected", "Provider rejected the status update.")
    try:
        raw_status = str(fields.get("status") or "").strip()
        status, failure_code = map_paynow_status(raw_status)
        amount_cents = amount_to_cents(fields.get("amount"))
    except PaynowError as error:
        raise _provider_error(error) from error
    provider_payment_id = str(fields.get("paynowreference") or "")[:128]
    event_id = _provider_event_id(provider_payment_id or reference, raw_status)
    with connect(db_path, postgres=postgres) as connection:
        already = _fetch_by_event(
            connection, provider=provider_text, provider_event_id=event_id
        )
        if already is not None:
            return _public(already)
        row = _fetch(connection, provider=provider_text, reference=reference)
        if row is None:
            raise _not_found()
        if int(row["amount_cents"]) != amount_cents:
            raise _validation("Provider amount does not match the transaction.")
        _record_provider_state(
            connection, row=row, event_type="provider_status_update_verified",
            initiation_status="checked",
            provider_payment_id=provider_payment_id or None,
            poll_url=str(row.get("poll_url") or "") or None,
            last_provider_status=raw_status,
            last_status_check_at=utc_now(),
        )
        updated = _fetch(
            connection, provider=provider_text, reference=reference
        )
        if updated is None:  # pragma: no cover - row was just updated
            raise _not_found()
        if status == "pending":
            return _public(updated)
        return _transition_pending(
            connection, row=updated, to_status=status,
            actor="provider_status_update", event_type="provider_status_applied",
            provider_event_id=event_id, failure_code=failure_code,
        )
