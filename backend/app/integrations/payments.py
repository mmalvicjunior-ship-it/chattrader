"""Payment-provider capability registry (prepared, intentionally disabled).

Two payment methods are registered, both in sandbox/unavailable mode only:

* EcoCash (``ecocash``) — provider-callback flow; Chattrader never collects
  an EcoCash PIN, password or one-time code.
* Credit/debit card (``card_gateway``) — Visa/Mastercard through an authorised
  payment gateway's hosted checkout or secure tokenised components; card
  details belong to the gateway, never to Chattrader.

This module is the clean extension point for future, separately authorised
payment-provider integrations: each one must supply its own verified provider
contract, credentials handling, compliance review and explicit approval before
anything in this registry may change state. No payment API is called, no
transfer is initiated, and no payment credential is ever collected by
Chattrader — deposits, withdrawals and transfers stay unavailable, and
paper-trading profits remain virtual and can never be withdrawn.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class PaymentProviderCapability:
    """Static, honest capability metadata for one payment provider."""

    id: str
    name: str
    status: str = "coming_soon"
    deposits_enabled: bool = False
    withdrawals_enabled: bool = False
    credential_collection: str = "none"
    requires_authorized_integration: bool = True
    payment_method: str = ""
    checkout_flow: str = "provider_callback"
    refunds_tracked: bool = False
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "status": self.status,
            "deposits_enabled": self.deposits_enabled,
            "withdrawals_enabled": self.withdrawals_enabled,
            "credential_collection": self.credential_collection,
            "requires_authorized_integration": self.requires_authorized_integration,
            "payment_method": self.payment_method,
            "checkout_flow": self.checkout_flow,
            "refunds_tracked": self.refunds_tracked,
            "note": self.note,
        }


ECOCASH_CAPABILITY = PaymentProviderCapability(
    id="ecocash",
    name="EcoCash",
    status="coming_soon",
    deposits_enabled=False,
    withdrawals_enabled=False,
    credential_collection="none",
    requires_authorized_integration=True,
    payment_method="ecocash",
    checkout_flow="provider_callback",
    refunds_tracked=False,
    note=(
        "Coming soon. Deposits and withdrawals are unavailable and no EcoCash "
        "integration is active. Chattrader never asks for an EcoCash PIN, "
        "password or one-time code. A future integration may only proceed "
        "with a verified, authorised provider contract and separate approval. "
        "Paper-trading profits are virtual and cannot be withdrawn."
    ),
)

CARD_GATEWAY_CAPABILITY = PaymentProviderCapability(
    id="card_gateway",
    name="Credit / debit card",
    status="coming_soon",
    deposits_enabled=False,
    withdrawals_enabled=False,
    credential_collection="none",
    requires_authorized_integration=True,
    payment_method="card",
    checkout_flow="hosted_checkout",
    refunds_tracked=True,
    note=(
        "Coming soon. Visa/Mastercard payments are unavailable until an "
        "authorised payment gateway merchant account is approved and "
        "configured. Card details are entered only in the gateway's hosted "
        "checkout or secure tokenised components — Chattrader never collects "
        "or stores card numbers, expiry dates or CVVs. Server-side gateway "
        "confirmations are verified before any transaction is marked "
        "successful, and refund status is tracked separately from payment "
        "status. Paper-trading profits are virtual and cannot be withdrawn."
    ),
)

@dataclass(frozen=True)
class PaymentProviderConfig:
    """Operator-side payment configuration, sourced only from the environment.

    ``mode`` is one of ``unavailable`` (default, fail-closed), ``sandbox``
    (sandbox provider for development/tests only) or ``live`` (recognised but
    never activated by this codebase). ``configured`` keeps its original
    meaning (operator supplied the legacy callback fields); the newer
    ``provider_client_ready`` flag reports whether a documented sandbox
    provider client can actually be used. Secret values are excluded from
    ``repr`` and are never serialised into an API response or log line.
    """

    mode: str = "unavailable"
    base_url: str = ""
    merchant_id: str = ""
    callback_secret: str = field(default="", repr=False)
    # Paynow-style sandbox interface credentials (server-side only).
    integration_id: str = ""
    api_key: str = field(default="", repr=False)
    return_url: str = ""
    result_url: str = ""
    sandbox_adapter: str = "mock"
    timeout_seconds: float = 5.0
    provider_id: str = "ecocash"
    payment_method: str = "ecocash"

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.merchant_id and self.callback_secret)

    @property
    def sandbox_enabled(self) -> bool:
        return self.mode == "sandbox"

    @property
    def provider_client_ready(self) -> bool:
        """Whether an explicit sandbox provider client can be constructed.

        The mock adapter is always ready in sandbox mode; the Paynow adapter
        additionally needs its integration id/key and return/result URLs.
        """
        if not self.sandbox_enabled:
            return False
        if self.sandbox_adapter == "mock":
            return True
        return bool(
            self.base_url
            and self.integration_id
            and self.api_key
            and self.return_url
            and self.result_url
        )


def _read_mode(env_name: str) -> str:
    mode = (os.getenv(env_name) or "unavailable").strip().lower()
    return mode if mode in {"sandbox", "live"} else "unavailable"


def _read_adapter(env_name: str) -> str:
    adapter = (os.getenv(env_name) or "mock").strip().lower()
    return adapter if adapter in {"mock", "paynow"} else "mock"


def _read_timeout(env_name: str) -> float:
    try:
        value = float((os.getenv(env_name) or "5").strip())
    except (TypeError, ValueError):
        return 5.0
    return min(30.0, max(1.0, value))


def _first_env(*names: str, default: str = "") -> str:
    """Return the first non-empty operator-supplied environment value."""
    for name in names:
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return default


def _first_mode(*names: str) -> str:
    mode = _first_env(*names, default="unavailable").lower()
    return mode if mode in {"sandbox", "live"} else "unavailable"


def _first_adapter(*names: str) -> str:
    adapter = _first_env(*names, default="mock").lower()
    return adapter if adapter in {"mock", "paynow"} else "mock"


def get_payment_config() -> PaymentProviderConfig:
    """Read EcoCash configuration, defaulting to the unified Paynow gateway.

    EcoCash-specific variables take precedence so a direct EcoCash merchant API
    integration can be added later; otherwise the operator's Paynow credentials
    are reused for mobile-money (EcoCash, OneMoney, Telecash) hosted checkout.
    """
    merchant_id = _first_env("ECOCASH_MERCHANT_ID", "PAYNOW_INTEGRATION_ID")
    return PaymentProviderConfig(
        mode=_first_mode("PAYMENTS_MODE", "PAYNOW_MODE"),
        base_url=_first_env("ECOCASH_BASE_URL", "PAYNOW_BASE_URL"),
        merchant_id=merchant_id,
        callback_secret=_first_env("ECOCASH_CALLBACK_SECRET", "PAYNOW_CALLBACK_SECRET"),
        integration_id=_first_env(
            "ECOCASH_INTEGRATION_ID", "ECOCASH_MERCHANT_ID", "PAYNOW_INTEGRATION_ID"
        ),
        api_key=_first_env("ECOCASH_API_KEY", "PAYNOW_INTEGRATION_KEY"),
        return_url=_first_env("ECOCASH_RETURN_URL", "PAYNOW_RETURN_URL"),
        result_url=_first_env("ECOCASH_RESULT_URL", "PAYNOW_RESULT_URL"),
        sandbox_adapter=_first_adapter("ECOCASH_SANDBOX_ADAPTER", "PAYNOW_SANDBOX_ADAPTER"),
        timeout_seconds=(
            _read_timeout("ECOCASH_TIMEOUT_SECONDS")
            if (os.getenv("ECOCASH_TIMEOUT_SECONDS") or "").strip()
            else _read_timeout("PAYNOW_TIMEOUT_SECONDS")
        ),
        provider_id="ecocash",
        payment_method="ecocash",
    )


def get_card_payment_config() -> PaymentProviderConfig:
    """Read card-gateway configuration, defaulting to the unified Paynow gateway.

    Card-specific variables take precedence for a separately authorised hosted
    gateway; otherwise Paynow supplies Visa/Mastercard hosted checkout. No card
    number, expiry or CVV is ever accepted by Chattrader.
    """
    merchant_id = _first_env("CARD_GATEWAY_MERCHANT_ID", "PAYNOW_INTEGRATION_ID")
    return PaymentProviderConfig(
        mode=_first_mode("CARD_GATEWAY_MODE", "PAYMENTS_MODE", "PAYNOW_MODE"),
        base_url=_first_env("CARD_GATEWAY_BASE_URL", "PAYNOW_BASE_URL"),
        merchant_id=merchant_id,
        callback_secret=_first_env(
            "CARD_GATEWAY_CALLBACK_SECRET", "PAYNOW_CALLBACK_SECRET"
        ),
        integration_id=_first_env(
            "CARD_GATEWAY_INTEGRATION_ID",
            "CARD_GATEWAY_MERCHANT_ID",
            "PAYNOW_INTEGRATION_ID",
        ),
        api_key=_first_env("CARD_GATEWAY_API_KEY", "PAYNOW_INTEGRATION_KEY"),
        return_url=_first_env("CARD_GATEWAY_RETURN_URL", "PAYNOW_RETURN_URL"),
        result_url=_first_env("CARD_GATEWAY_RESULT_URL", "PAYNOW_RESULT_URL"),
        sandbox_adapter=_first_adapter(
            "CARD_GATEWAY_SANDBOX_ADAPTER", "PAYNOW_SANDBOX_ADAPTER"
        ),
        timeout_seconds=(
            _read_timeout("CARD_GATEWAY_TIMEOUT_SECONDS")
            if (os.getenv("CARD_GATEWAY_TIMEOUT_SECONDS") or "").strip()
            else _read_timeout("PAYNOW_TIMEOUT_SECONDS")
        ),
        provider_id="card_gateway",
        payment_method="card",
    )


def get_paynow_payment_config() -> PaymentProviderConfig:
    """Read Paynow configuration from the environment (never requests).

    Paynow is the operator's preferred unified gateway for EcoCash, cards
    (Visa/Mastercard) and other supported Zimbabwean methods. A live Paynow
    merchant account must be registered and approved separately; this reader
    only loads operator-supplied configuration and never invents credentials.
    """
    merchant_id = (os.getenv("PAYNOW_INTEGRATION_ID") or "").strip()
    return PaymentProviderConfig(
        mode=_read_mode("PAYNOW_MODE"),
        base_url=(os.getenv("PAYNOW_BASE_URL") or "").strip(),
        merchant_id=merchant_id,
        callback_secret=(os.getenv("PAYNOW_CALLBACK_SECRET") or "").strip(),
        integration_id=(os.getenv("PAYNOW_INTEGRATION_ID") or merchant_id).strip(),
        api_key=(os.getenv("PAYNOW_INTEGRATION_KEY") or "").strip(),
        return_url=(os.getenv("PAYNOW_RETURN_URL") or "").strip(),
        result_url=(os.getenv("PAYNOW_RESULT_URL") or "").strip(),
        sandbox_adapter=_read_adapter("PAYNOW_SANDBOX_ADAPTER"),
        timeout_seconds=_read_timeout("PAYNOW_TIMEOUT_SECONDS"),
        provider_id="paynow",
        payment_method="paynow",
    )


PAYNOW_CAPABILITY = PaymentProviderCapability(
    id="paynow",
    name="Paynow",
    status="coming_soon",
    deposits_enabled=False,
    withdrawals_enabled=False,
    credential_collection="none",
    requires_authorized_integration=True,
    payment_method="paynow",
    checkout_flow="hosted_checkout",
    refunds_tracked=True,
    note=(
        "Coming soon. Paynow-hosted checkout is unavailable until a Paynow "
        "merchant account is registered, approved and configured. Card numbers, "
        "CVVs, EcoCash PINs and OTPs are entered only on the Paynow page — "
        "Chattrader never collects them. Paper-trading profits are virtual and "
        "cannot be withdrawn."
    ),
)

# The registry is intentionally a plain list: future providers are added here
# with deposits/withdrawals still disabled until each one is authorised and
# verified through its own integration work.
PAYMENT_PROVIDERS: tuple[PaymentProviderCapability, ...] = (
    ECOCASH_CAPABILITY,
    CARD_GATEWAY_CAPABILITY,
    PAYNOW_CAPABILITY,
)


def list_payment_capabilities() -> list[dict[str, Any]]:
    """Return every registered payment provider's (disabled) capabilities."""
    return [provider.as_dict() for provider in PAYMENT_PROVIDERS]


def payments_capabilities_response() -> dict[str, Any]:
    """Build the public capabilities payload for the authenticated endpoint."""
    configs = {
        "ecocash": get_payment_config(),
        "card_gateway": get_card_payment_config(),
        "paynow": get_paynow_payment_config(),
    }
    providers: list[dict[str, Any]] = []
    for item in list_payment_capabilities():
        entry = dict(item)
        config = configs.get(str(entry.get("id")))
        if config is not None:
            # Operator configuration is reported as booleans/status only;
            # no configured value is ever included in this payload.
            entry["mode"] = config.mode
            entry["configured"] = config.configured
            entry["sandbox_enabled"] = config.sandbox_enabled
            entry["sandbox_adapter"] = config.sandbox_adapter
            entry["provider_client_ready"] = config.provider_client_ready
            entry["live_processing_enabled"] = False
            entry["callback_verification"] = "hmac_sha256"
            if config.sandbox_enabled:
                entry["status"] = "sandbox"
            elif config.mode == "live":
                entry["status"] = "unavailable"
        providers.append(entry)
    ecocash_config = configs["ecocash"]
    card_config = configs["card_gateway"]
    return {
        "providers": providers,
        "mode": ecocash_config.mode,
        "sandbox_enabled": ecocash_config.sandbox_enabled,
        "sandbox_adapter": ecocash_config.sandbox_adapter,
        "provider_client_ready": ecocash_config.provider_client_ready,
        "card_mode": card_config.mode,
        "card_sandbox_enabled": card_config.sandbox_enabled,
        "card_configured": card_config.configured,
        "card_provider_client_ready": card_config.provider_client_ready,
        "live_processing_enabled": False,
        # Paper trading is a simulation. This block states, in machine-readable
        # form, that its balances are virtual and can never be funded from or
        # paid out to any payment provider.
        "paper_funding": {
            "virtual_only": True,
            "deposits_enabled": False,
            "withdrawals_enabled": False,
            "profits_withdrawable": False,
            "note": (
                "Paper-trading balances and profits are virtual simulation "
                "values. They cannot be deposited, withdrawn or converted to "
                "real money."
            ),
        },
    }


def _profile_option(
    *, option_id: str, label: str, config: PaymentProviderConfig
) -> dict[str, Any]:
    """Build one credential-free profile status row from config booleans only."""
    if config.sandbox_enabled:
        availability = "sandbox"
        display_label = "Sandbox — test only"
    elif config.mode == "live":
        availability = "unavailable"
        display_label = "Unavailable"
    else:
        availability = "coming_soon"
        display_label = "Coming soon"
    return {
        "id": option_id,
        "label": label,
        "availability": availability,
        "configuration_status": (
            "configured" if config.configured else "requires_configuration"
        ),
        "sandbox_enabled": config.sandbox_enabled,
        "sandbox_adapter": config.sandbox_adapter,
        "provider_client_ready": config.provider_client_ready,
        "live_processing_enabled": False,
        "display_label": display_label,
        "note": (
            "Sandbox uses mock ledger entries only; no real payment is taken."
            if config.sandbox_enabled
            else "Real payment collection is disabled. No card details, CVVs or EcoCash PINs are collected here."
        ),
    }


def paynow_readiness() -> dict[str, Any]:
    """Report live Paynow readiness without exposing any credential value.

    Live collection remains fail-closed until the operator has registered and
    been approved by Paynow, supplied every required environment value, and
    explicitly acknowledged approval with ``PAYNOW_LIVE_APPROVED=true``.
    """
    config = get_paynow_payment_config()
    required = (
        "PAYNOW_INTEGRATION_ID",
        "PAYNOW_INTEGRATION_KEY",
        "PAYNOW_CALLBACK_SECRET",
        "PAYNOW_BASE_URL",
        "PAYNOW_RETURN_URL",
        "PAYNOW_RESULT_URL",
    )
    missing = [name for name in required if not (os.getenv(name) or "").strip()]
    approval = (os.getenv("PAYNOW_LIVE_APPROVED") or "").strip().lower() == "true"
    ready = config.mode == "live" and approval and not missing
    return {
        "mode": config.mode,
        "operator_approval_acknowledged": approval,
        "missing_environment_variables": missing,
        "live_processing_ready": ready,
        "live_processing_enabled": False,
        "note": (
            "Live Paynow settlement requires an approved Paynow merchant account, "
            "verified signed status-update webhook, and all required Render secrets. "
            "This API never claims live processing is active."
        ),
    }


def payment_profile_options() -> list[dict[str, Any]]:
    """Payment options with honest availability/configuration/sandbox labels.

    EcoCash, OneMoney, Telecash and Paynow mobile money share the mobile-money
    gateway configuration (direct EcoCash credentials can override it later).
    Visa and Mastercard share the card-gateway configuration; each network row
    exposes identical machine-readable status without implying two separate
    integrations exist. No option claims live processing is active.
    """
    mobile = get_payment_config()
    card = get_card_payment_config()
    paynow = get_paynow_payment_config()
    return [
        _profile_option(option_id="ecocash", label="EcoCash", config=mobile),
        _profile_option(option_id="visa", label="Visa", config=card),
        _profile_option(option_id="mastercard", label="Mastercard", config=card),
        _profile_option(option_id="onemoney", label="OneMoney", config=mobile),
        _profile_option(option_id="telecash", label="Telecash", config=mobile),
        _profile_option(option_id="paynow", label="Paynow", config=paynow),
    ]
