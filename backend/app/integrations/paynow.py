"""Paynow-style sandbox provider client (form POST + signed responses).

This is deliberately an *opt-in sandbox adapter*. The default adapter is a
local mock that contacts nobody; selecting ``paynow`` sends the documented
``initiatetransaction`` form to the operator-configured sandbox URL and polls
the signed ``pollurl`` returned by that host. Live processing is never
activated here.

Security properties enforced in this module:

* Integration ids/keys and return/result URLs come only from server-side
  environment configuration. No credential is accepted from a request, stored
  in the ledger, or included in an API response.
* Every provider message is authenticated with the documented upper-case
  SHA-512 hash over the raw, URL-decoded values followed by the integration
  key. Comparison is constant-time.
* Poll/trace URLs must resolve to the configured sandbox host; a signed but
  off-host redirect cannot be used for server-side requests.
* Timeouts, HTTP errors, provider rejections and malformed replies become
  typed failures. No failure is presented as a successful payment.

The documented Paynow test mode is used only through operator-controlled
sandbox credentials. No test token, phone number or card value is hardcoded
here, and no card number, expiry, CVV or EcoCash PIN is ever sent to Chattrader.
"""

from __future__ import annotations

import hashlib
import hmac
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Callable

from app.integrations.payments import PaymentProviderConfig

MAX_RESPONSE_BYTES = 64 * 1024
PostFn = Callable[[str, bytes, dict[str, str], float], bytes]


class PaynowError(Exception):
    """Typed, credential-free provider failure mapped by the ledger layer."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class InitiationResult:
    provider_payment_id: str
    browser_url: str
    poll_url: str
    provider_status: str
    instructions: str


@dataclass(frozen=True)
class StatusResult:
    reference: str
    provider_payment_id: str
    status: str
    raw_status: str
    amount_cents: int
    failure_code: str | None
    poll_url: str


def paynow_signature(values: list[str], integration_key: str) -> str:
    """Build the documented upper-case SHA-512 message hash."""
    if not integration_key:
        raise PaynowError("provider_not_configured", "Sandbox provider is not configured.")
    joined = "".join(str(value) for value in values) + integration_key
    return hashlib.sha512(joined.encode("utf-8")).hexdigest().upper()


def verify_paynow_message(raw_body: bytes, integration_key: str) -> dict[str, str] | None:
    """Parse and authenticate a raw form-encoded Paynow message.

    Values are URL-decoded before hashing and joined in the order received.
    ``None`` means the signature was absent, malformed, duplicated or invalid.
    """
    if not integration_key:
        return None
    try:
        text = bytes(raw_body).decode("utf-8")
        pairs = urllib.parse.parse_qsl(text, keep_blank_values=True, strict_parsing=True)
    except (UnicodeDecodeError, ValueError):
        return None
    if not pairs:
        return None
    fields: dict[str, str] = {}
    hash_values: list[str] = []
    hash_seen = 0
    for raw_key, raw_value in pairs:
        key = str(raw_key).strip().lower()
        if key == "hash":
            hash_seen += 1
            provided = str(raw_value).strip()
            continue
        if key in fields:
            return None  # duplicate fields make the signed message ambiguous
        fields[key] = str(raw_value)
        hash_values.append(str(raw_value))
    if hash_seen != 1 or not fields:
        return None
    expected = paynow_signature(hash_values, integration_key)
    if not hmac.compare_digest(expected, provided.upper()):
        return None
    fields["hash"] = provided
    return fields


def amount_to_cents(value: Any) -> int:
    """Convert a provider decimal amount to integer cents without float drift."""
    try:
        decimal = Decimal(str(value).strip()).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, AttributeError):
        raise PaynowError("provider_response_invalid", "Provider amount was invalid.") from None
    if decimal <= 0:
        raise PaynowError("provider_response_invalid", "Provider amount was invalid.")
    return int(decimal * 100)


def merchant_trace(reference: str) -> str:
    """Paynow merchanttrace is unique per merchant and at most 32 characters."""
    text = str(reference)
    tail = text.split("-", 1)[-1] if "-" in text else text
    return tail.replace("-", "")[:32]


def map_paynow_status(raw_status: Any) -> tuple[str, str | None]:
    """Map a documented Paynow status to the ledger state machine."""
    status = str(raw_status or "").strip().lower()
    if status in {"paid", "awaiting delivery", "delivered"}:
        return "successful", None
    if status in {"cancelled", "canceled"}:
        return "cancelled", None
    if status == "disputed":
        return "failed", "provider_disputed"
    if status == "refunded":
        return "failed", "provider_refunded"
    if status in {"created", "sent", "notfound"}:
        return "pending", None
    raise PaynowError("provider_status_unrecognized", "Provider status was not recognized.")


def _host(url: str) -> str:
    try:
        host = urllib.parse.urlparse(str(url)).hostname
    except ValueError:
        host = None
    return str(host or "").lower()


def _default_post(url: str, data: bytes, headers: dict[str, str], timeout: float) -> bytes:
    """Small synchronous form client; tests inject a fake with this signature."""
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except (socket.timeout, TimeoutError):
        raise PaynowError("provider_timeout", "Payment provider did not respond in time.") from None
    except urllib.error.HTTPError:
        raise PaynowError("provider_error", "Payment provider returned an error.") from None
    except (urllib.error.URLError, OSError):
        raise PaynowError("provider_unavailable", "Payment provider is unavailable.") from None
    if len(body) > MAX_RESPONSE_BYTES:
        raise PaynowError("provider_response_invalid", "Provider response was too large.")
    return body


class _BaseSandboxClient:
    provider_status = "mock_created"

    def __init__(self, config: PaymentProviderConfig) -> None:
        self.config = config

    def initiate(
        self,
        *,
        reference: str,
        amount_cents: int,
        customer_reference: str | None = None,
    ) -> InitiationResult:
        raise NotImplementedError

    def check_status(
        self,
        *,
        poll_url: str,
        expected_reference: str,
        expected_amount_cents: int,
        provider_payment_id: str | None = None,
    ) -> StatusResult:
        raise NotImplementedError


class MockSandboxClient(_BaseSandboxClient):
    """Honest local mock: creates ledger state, never contacts a provider."""

    provider_status = "mock_pending"

    def initiate(
        self,
        *,
        reference: str,
        amount_cents: int,
        customer_reference: str | None = None,
    ) -> InitiationResult:
        return InitiationResult(
            provider_payment_id=f"mock-{reference[:40]}",
            browser_url="",
            poll_url="",
            provider_status="mock_created",
            instructions=(
                "Sandbox mock only: a pending ledger entry was created. No provider "
                "was contacted, no money moved, and the sandbox controls in your "
                "history are the only way to change its test status."
            ),
        )

    def check_status(
        self,
        *,
        poll_url: str,
        expected_reference: str,
        expected_amount_cents: int,
        provider_payment_id: str | None = None,
    ) -> StatusResult:
        # The mock deliberately never invents a provider success.
        return StatusResult(
            reference=expected_reference,
            provider_payment_id=str(provider_payment_id or ""),
            status="pending",
            raw_status="mock_pending",
            amount_cents=int(expected_amount_cents),
            failure_code=None,
            poll_url="",
        )


class PaynowSandboxClient(_BaseSandboxClient):
    """Documented Paynow sandbox interface with verified form responses."""

    provider_status = "paynow_created"

    def __init__(
        self,
        config: PaymentProviderConfig,
        post_fn: PostFn | None = None,
    ) -> None:
        super().__init__(config)
        if not config.provider_client_ready or config.sandbox_adapter != "paynow":
            raise PaynowError("provider_not_configured", "Sandbox provider is not configured.")
        self._post = post_fn or _default_post
        self._host = _host(config.base_url)

    def _send(self, url: str, fields: list[tuple[str, Any]]) -> dict[str, str]:
        encoded = urllib.parse.urlencode(
            [(key, str(value)) for key, value in fields]
        ).encode("utf-8")
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        body = self._post(url, encoded, headers, float(self.config.timeout_seconds))
        parsed = verify_paynow_message(body, self.config.api_key)
        if parsed is None:
            raise PaynowError("invalid_provider_signature", "Provider response could not be verified.")
        if str(parsed.get("status", "")).strip().lower() == "error":
            raise PaynowError("provider_rejected", "Provider rejected the sandbox request.")
        return parsed

    def _validate_poll_host(self, url: str) -> None:
        parsed = urllib.parse.urlparse(str(url))
        configured = urllib.parse.urlparse(self.config.base_url)
        host = _host(url)
        if parsed.scheme not in {"http", "https"} or not host:
            raise PaynowError("provider_response_invalid", "Provider response URL was not accepted.")
        if self._host and (
            parsed.scheme != (configured.scheme or "https") or host != self._host
        ):
            raise PaynowError("provider_response_invalid", "Provider response URL was not accepted.")

    def initiate(
        self,
        *,
        reference: str,
        amount_cents: int,
        customer_reference: str | None = None,
    ) -> InitiationResult:
        amount = (Decimal(int(amount_cents)) / Decimal(100)).quantize(Decimal("0.01"))
        fields: list[tuple[str, Any]] = [
            ("id", self.config.integration_id),
            ("reference", reference),
            ("amount", f"{amount:.2f}"),
            ("returnurl", self.config.return_url),
            ("resulturl", self.config.result_url),
            ("merchanttrace", merchant_trace(reference)),
            ("status", "Message"),
        ]
        fields.append(
            ("hash", paynow_signature([str(value) for _, value in fields], self.config.api_key))
        )
        response = self._send(self.config.base_url, fields)
        if str(response.get("status", "")).strip().lower() != "ok":
            raise PaynowError("provider_rejected", "Provider did not accept the sandbox request.")
        browser_url = str(response.get("browserurl") or "").strip()
        poll_url = str(response.get("pollurl") or "").strip()
        if not browser_url or not poll_url:
            raise PaynowError("provider_response_invalid", "Provider response was incomplete.")
        self._validate_poll_host(browser_url)
        self._validate_poll_host(poll_url)
        provider_id = str(response.get("paynowreference") or merchant_trace(reference))[:128]
        return InitiationResult(
            provider_payment_id=provider_id,
            browser_url=browser_url,
            poll_url=poll_url,
            provider_status="paynow_created",
            instructions=(
                "Continue in the sandbox provider's hosted page. Card details and "
                "EcoCash approval belong to that page; Chattrader never collects them."
            ),
        )

    def check_status(
        self,
        *,
        poll_url: str,
        expected_reference: str,
        expected_amount_cents: int,
        provider_payment_id: str | None = None,
    ) -> StatusResult:
        self._validate_poll_host(poll_url)
        # A documented status poll is an empty HTTP POST to the signed poll URL.
        response = self._send(poll_url, [])
        reference = str(response.get("reference") or "").strip()
        if reference != expected_reference:
            raise PaynowError("provider_reference_mismatch", "Provider referenced another transaction.")
        amount_cents = amount_to_cents(response.get("amount"))
        if amount_cents != int(expected_amount_cents):
            raise PaynowError("provider_amount_mismatch", "Provider amount did not match the transaction.")
        raw_status = str(response.get("status") or "").strip()
        status, failure_code = map_paynow_status(raw_status)
        provider_id = str(
            response.get("paynowreference") or provider_payment_id or merchant_trace(reference)
        )[:128]
        return StatusResult(
            reference=reference,
            provider_payment_id=provider_id,
            status=status,
            raw_status=raw_status,
            amount_cents=amount_cents,
            failure_code=failure_code,
            poll_url=str(response.get("pollurl") or poll_url),
        )


def sandbox_client(
    config: PaymentProviderConfig,
    *,
    post_fn: PostFn | None = None,
) -> _BaseSandboxClient:
    """Select the configured sandbox adapter (mock by default)."""
    if not config.sandbox_enabled:
        raise PaynowError("provider_unavailable", "Payments are unavailable. No live processing is active.")
    if config.sandbox_adapter == "paynow":
        return PaynowSandboxClient(config, post_fn=post_fn)
    return MockSandboxClient(config)
