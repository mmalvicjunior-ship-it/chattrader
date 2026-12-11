"""Payment-provider capability registry (prepared, intentionally disabled).

EcoCash is registered here as *coming soon* only. This module is the clean
extension point for a future, separately authorised payment-provider
integration: a future integration must supply its own verified provider
contract, credentials handling, compliance review and explicit approval
before anything in this registry may change state. No payment API is called,
no transfer is initiated, and no payment credential is ever collected by
Chattrader — deposits, withdrawals and transfers stay unavailable, and
paper-trading profits remain virtual and can never be withdrawn.
"""

from __future__ import annotations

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
    note=(
        "Coming soon. Deposits and withdrawals are unavailable and no EcoCash "
        "integration is active. Chattrader never asks for an EcoCash PIN, "
        "password or one-time code. A future integration may only proceed "
        "with a verified, authorised provider contract and separate approval. "
        "Paper-trading profits are virtual and cannot be withdrawn."
    ),
)

# The registry is intentionally a plain list: future providers are added here
# with deposits/withdrawals still disabled until each one is authorised and
# verified through its own integration work.
PAYMENT_PROVIDERS: tuple[PaymentProviderCapability, ...] = (ECOCASH_CAPABILITY,)


def list_payment_capabilities() -> list[dict[str, Any]]:
    """Return every registered payment provider's (disabled) capabilities."""
    return [provider.as_dict() for provider in PAYMENT_PROVIDERS]


def payments_capabilities_response() -> dict[str, Any]:
    """Build the public capabilities payload for the authenticated endpoint."""
    return {
        "providers": list_payment_capabilities(),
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
