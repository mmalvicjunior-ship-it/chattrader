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
from dataclasses import dataclass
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
    (mock provider for development/tests only) or ``live`` (recognised but
    never activated by this codebase). ``configured`` only reports whether the
    operator supplied the required values; the values themselves are never
    serialised into any API response or log line.
    """

    mode: str = "unavailable"
    base_url: str = ""
    merchant_id: str = ""
    callback_secret: str = ""
    provider_id: str = "ecocash"
    payment_method: str = "ecocash"

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.merchant_id and self.callback_secret)

    @property
    def sandbox_enabled(self) -> bool:
        return self.mode == "sandbox"


def _read_mode(env_name: str) -> str:
    mode = (os.getenv(env_name) or "unavailable").strip().lower()
    return mode if mode in {"sandbox", "live"} else "unavailable"


def get_payment_config() -> PaymentProviderConfig:
    """Read EcoCash configuration from the environment (never from requests)."""
    return PaymentProviderConfig(
        mode=_read_mode("PAYMENTS_MODE"),
        base_url=(os.getenv("ECOCASH_BASE_URL") or "").strip(),
        merchant_id=(os.getenv("ECOCASH_MERCHANT_ID") or "").strip(),
        callback_secret=(os.getenv("ECOCASH_CALLBACK_SECRET") or "").strip(),
        provider_id="ecocash",
        payment_method="ecocash",
    )


def get_card_payment_config() -> PaymentProviderConfig:
    """Read card-gateway configuration from the environment (never requests).

    The values identify the operator's authorised gateway account only; the
    future live adapter will call that gateway's own hosted-checkout API.
    Nothing here invents an endpoint: ``base_url`` stays empty until an
    authorised gateway contract supplies it.
    """
    return PaymentProviderConfig(
        mode=_read_mode("CARD_GATEWAY_MODE"),
        base_url=(os.getenv("CARD_GATEWAY_BASE_URL") or "").strip(),
        merchant_id=(os.getenv("CARD_GATEWAY_MERCHANT_ID") or "").strip(),
        callback_secret=(os.getenv("CARD_GATEWAY_CALLBACK_SECRET") or "").strip(),
        provider_id="card_gateway",
        payment_method="card",
    )


# The registry is intentionally a plain list: future providers are added here
# with deposits/withdrawals still disabled until each one is authorised and
# verified through its own integration work.
PAYMENT_PROVIDERS: tuple[PaymentProviderCapability, ...] = (
    ECOCASH_CAPABILITY,
    CARD_GATEWAY_CAPABILITY,
)


def list_payment_capabilities() -> list[dict[str, Any]]:
    """Return every registered payment provider's (disabled) capabilities."""
    return [provider.as_dict() for provider in PAYMENT_PROVIDERS]


def payments_capabilities_response() -> dict[str, Any]:
    """Build the public capabilities payload for the authenticated endpoint."""
    configs = {
        "ecocash": get_payment_config(),
        "card_gateway": get_card_payment_config(),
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
        "card_mode": card_config.mode,
        "card_sandbox_enabled": card_config.sandbox_enabled,
        "card_configured": card_config.configured,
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
        "live_processing_enabled": False,
        "display_label": display_label,
        "note": (
            "Sandbox uses mock ledger entries only; no real payment is taken."
            if config.sandbox_enabled
            else "Real payment collection is disabled. No card details, CVVs or EcoCash PINs are collected here."
        ),
    }


def payment_profile_options() -> list[dict[str, Any]]:
    """Payment options with honest availability/configuration/sandbox labels.

    Visa and Mastercard both use the same card-gateway configuration: the
    network rows expose identical machine-readable status so the owner UI can
    name each network without implying two separate integrations exist.
    """
    ecocash = get_payment_config()
    card = get_card_payment_config()
    return [
        _profile_option(option_id="ecocash", label="EcoCash", config=ecocash),
        _profile_option(option_id="visa", label="Visa", config=card),
        _profile_option(option_id="mastercard", label="Mastercard", config=card),
    ]
