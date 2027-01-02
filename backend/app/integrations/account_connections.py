"""Existing-account verification for providers Chattrader can genuinely support.

This layer recognizes an account the user already owns; it never trades,
deposits, withdraws or reads balances:

* ``metatrader-5`` - the locally running terminal's logged-in account is
  recognized through the official ``MetaTrader5`` package. Chattrader never
  asks for or stores an MT5 password; the user logs in inside the terminal.
* ``deriv`` - the current documented REST ``GET /trading/v1/options/accounts``
  call with a user-supplied Deriv API token (trade scope). Only DEMO accounts
  are recognized here; the token is used once in memory, never stored or
  returned. Automated demo trading uses the separate encrypted Deriv DEMO
  trading endpoints.
* ``kraken`` - Kraken's signed private ``Balance`` call with a user-supplied
  read/query-only API key. Balances are discarded in-process; the secret is
  never stored or returned.

Providers that cannot genuinely recognize an account in this build (MT4's
market-data-only bridge, Yahoo's historical-only feed, and every planned
provider) are reported as unsupported so the UI never offers a fake connect
action for them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.data import deriv_client, kraken_client, mt5_client
from app.data.deriv_client import DerivError
from app.data.kraken_client import KrakenError
from app.integrations import provider_registry
from app.services.provider_connections import mask_account_identifier


class AccountConnectionError(Exception):
    """A safe, user-facing account-connection failure (never carries secrets)."""

    def __init__(
        self,
        message: str,
        *,
        state: str = "verification_failed",
        status_code: int = 400,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.state = state
        self.status_code = status_code


@dataclass(frozen=True)
class VerifiedAccount:
    """Masked recognition result; contains no secret and no balance."""

    raw_identifier: str
    masked_identifier: str
    display_name: str
    account_type: str
    currency: str | None
    detail: str
    symbols: list[str]


@dataclass(frozen=True)
class ProviderAccountCapability:
    provider_id: str
    name: str
    supported: bool
    auth_method: str
    detail: str
    secret_fields: tuple[str, ...] = ()
    capabilities: dict[str, bool] = None  # type: ignore[assignment]

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "name": self.name,
            "account_connection_supported": self.supported,
            "auth_method": self.auth_method,
            "detail": self.detail,
            "secret_fields": list(self.secret_fields),
            "capabilities": dict(self.capabilities or {}),
        }


_UNSUPPORTED_DETAIL = {
    "metatrader-4": (
        "The MetaTrader 4 read-only bridge EA publishes market data only; it "
        "deliberately does not publish account identity, so Chattrader cannot "
        "genuinely recognize an MT4 account yet. MT4 market data still works "
        "when the bridge EA is running in your terminal."
    ),
    "yahoo-finance": (
        "Yahoo Finance is a historical market-data source only. It has no "
        "Chattrader trading account to connect, and no account connection is "
        "offered for it."
    ),
}


def list_account_capabilities() -> list[dict[str, Any]]:
    """Account-connection support for every registered provider."""
    results: list[dict[str, Any]] = []
    for descriptor in provider_registry.list_descriptors():
        provider_id = descriptor["id"]
        capabilities = dict(descriptor.get("capabilities") or {})
        if provider_id == "metatrader-5":
            capabilities["account_info"] = True
            results.append(
                ProviderAccountCapability(
                    provider_id=provider_id,
                    name="MetaTrader 5",
                    supported=True,
                    auth_method="local_terminal",
                    detail=(
                        "Uses the account already logged in inside your locally "
                        "running MetaTrader 5 terminal. Chattrader never asks "
                        "for your MT5 password and stores only a masked "
                        "recognition (login suffix, server and company)."
                    ),
                    secret_fields=(),
                    capabilities=capabilities,
                ).as_dict()
            )
        elif provider_id == "deriv":
            capabilities["account_info"] = True
            results.append(
                ProviderAccountCapability(
                    provider_id=provider_id,
                    name="Deriv",
                    supported=True,
                    auth_method="api_token_demo_recognition",
                    detail=(
                        "Paste a Deriv API token (trade scope required by "
                        "Deriv's current REST accounts API; no payments or "
                        "admin scopes). Only active DEMO accounts are "
                        "recognized, and the token is used once in memory and "
                        "discarded — never stored or shown again. For "
                        "automated demo trading, use the encrypted Deriv DEMO "
                        "trading connection; real-money trading is disabled."
                    ),
                    secret_fields=("api_token",),
                    capabilities=capabilities,
                ).as_dict()
            )
        elif provider_id == "kraken":
            capabilities["account_info"] = True
            results.append(
                ProviderAccountCapability(
                    provider_id=provider_id,
                    name="Kraken",
                    supported=True,
                    auth_method="api_key_readonly",
                    detail=(
                        "Paste a Kraken API key/secret pair created with "
                        "read/query permissions only (no trading, funding or "
                        "withdrawal permissions). The pair is used once to "
                        "verify the key, then discarded — never stored, and "
                        "your balances are never returned to the browser."
                    ),
                    secret_fields=("api_key", "api_secret"),
                    capabilities=capabilities,
                ).as_dict()
            )
        elif provider_id in _UNSUPPORTED_DETAIL:
            results.append(
                ProviderAccountCapability(
                    provider_id=provider_id,
                    name=descriptor["name"],
                    supported=False,
                    auth_method="none",
                    detail=_UNSUPPORTED_DETAIL[provider_id],
                    secret_fields=(),
                    capabilities=capabilities,
                ).as_dict()
            )
        else:
            results.append(
                ProviderAccountCapability(
                    provider_id=provider_id,
                    name=descriptor["name"],
                    supported=False,
                    auth_method="none",
                    detail=(
                        "No account connection is implemented for this "
                        "provider in this build. Chattrader will not pretend "
                        "to connect an account it cannot verify."
                    ),
                    secret_fields=(),
                    capabilities=capabilities,
                ).as_dict()
            )
    return results


def get_account_capability(provider_id: str) -> dict[str, Any] | None:
    for item in list_account_capabilities():
        if item["provider_id"] == provider_id:
            return item
    return None


def _provider_symbols(provider_id: str) -> list[str]:
    try:
        descriptor = provider_registry.get_provider(provider_id).descriptor
    except KeyError:
        return []
    return sorted(descriptor.supported_symbols)


def _verify_metatrader5() -> VerifiedAccount:
    snapshot = mt5_client.account_snapshot()
    state = str(snapshot.get("state") or "unavailable")
    if state != "connected":
        raise AccountConnectionError(
            str(snapshot.get("detail") or "MetaTrader 5 is unavailable."),
            state=state,
            status_code=409,
        )
    account = dict(snapshot.get("account") or {})
    login = account.get("login")
    if not login:
        raise AccountConnectionError(
            "The MetaTrader 5 terminal did not report a logged-in account. "
            "Log in inside the terminal and try again.",
            state="not_logged_in",
            status_code=409,
        )
    symbols: list[str] = []
    try:
        symbols = sorted(
            str(item.get("name") or "")
            for item in mt5_client.list_symbols(force=True)
            if item.get("name")
        )
    except Exception:  # noqa: BLE001 - recognition succeeded; discovery is best-effort
        symbols = []
    trade_mode = account.get("trade_mode")
    account_type = (
        "demo"
        if account.get("is_demo") is True or trade_mode == 0
        else "real"
        if trade_mode == 2
        else "unknown"
    )
    server = str(account.get("server") or "")
    company = str(account.get("company") or "")
    display = " • ".join(part for part in (company, server) if part) or "MetaTrader 5 account"
    return VerifiedAccount(
        raw_identifier=str(login),
        masked_identifier=mask_account_identifier(str(login)),
        display_name=display,
        account_type=account_type,
        currency=str(account.get("currency") or "") or None,
        detail=str(snapshot.get("detail") or ""),
        symbols=symbols,
    )


def _verify_deriv(payload: dict[str, Any]) -> VerifiedAccount:
    token = str(payload.get("api_token") or "").strip()
    app_id = str(payload.get("app_id") or "").strip() or None
    if not token:
        raise AccountConnectionError(
            "Enter your Deriv API token (trade scope). Chattrader uses "
            "it once to recognize your DEMO account and never stores it.",
            state="missing_secret",
            status_code=400,
        )
    try:
        info = deriv_client.authorize_account(token, app_id=app_id)
    except DerivError as error:
        # 400, not 401: the Chattrader session is valid — the supplied
        # provider credential was rejected. Reserving 401 for session
        # expiry lets the frontend show this message instead of treating
        # it as a sign-out.
        raise AccountConnectionError(
            "Deriv rejected that token. Create a new API token with the "
            "trade scope (no payments or admin scopes) and try again.",
            state="authorize_failed",
            status_code=400,
        ) from error
    if info.get("is_virtual") is not True:
        raise AccountConnectionError(
            "Only Deriv DEMO accounts may be recognized here. "
            "Real-money accounts are disabled.",
            state="real_account_rejected",
            status_code=403,
        )
    company = str(info.get("company") or "")
    display = company or "Deriv demo account"
    return VerifiedAccount(
        raw_identifier=str(info["loginid"]),
        masked_identifier=mask_account_identifier(str(info["loginid"])),
        display_name=display,
        account_type="demo",
        currency=info.get("currency"),
        detail=(
            "Deriv's REST accounts API recognized this DEMO account. "
            "The token was used once and discarded; no balance, payment or "
            "trading call was made, and no token is stored. Real-money "
            "trading stays disabled."
        ),
        symbols=_provider_symbols("deriv"),
    )


def _verify_kraken(payload: dict[str, Any]) -> VerifiedAccount:
    api_key = str(payload.get("api_key") or "").strip()
    api_secret = str(payload.get("api_secret") or "").strip()
    if not api_key or not api_secret:
        raise AccountConnectionError(
            "Enter both parts of a Kraken API key created with read/query "
            "permissions only. Chattrader uses them once to verify the key, "
            "then discards them.",
            state="missing_secret",
            status_code=400,
        )
    try:
        verified = kraken_client.verify_readonly_key(api_key, api_secret)
    except KrakenError as error:
        # 400, not 401: see _verify_deriv — the session is valid; the
        # supplied provider credential was rejected.
        raise AccountConnectionError(
            str(error),
            state="verification_failed",
            status_code=400,
        ) from error
    suffix = api_key[-4:] if len(api_key) >= 4 else ""
    return VerifiedAccount(
        raw_identifier=api_key,
        masked_identifier=f"API key ••••{suffix}" if suffix else "API key ••••",
        display_name="Kraken read-only API key",
        account_type="unknown",
        currency=None,
        detail=(
            "Kraken accepted the signed read/query request for this key. "
            "Balances were discarded in-process and never returned; the "
            "key/secret were used once and not stored."
        ),
        symbols=_provider_symbols("kraken"),
    )


def verify_provider_account(provider_id: str, payload: dict[str, Any]) -> VerifiedAccount:
    """Verify an existing account for a supported provider (no secret storage)."""
    capability = get_account_capability(provider_id)
    if capability is None:
        raise AccountConnectionError(
            f"Unknown provider: {provider_id}",
            state="unknown_provider",
            status_code=404,
        )
    if not capability["account_connection_supported"]:
        raise AccountConnectionError(
            str(capability["detail"]),
            state="account_connection_unsupported",
            status_code=400,
        )
    if provider_id == "metatrader-5":
        return _verify_metatrader5()
    if provider_id == "deriv":
        return _verify_deriv(payload)
    if provider_id == "kraken":
        return _verify_kraken(payload)
    raise AccountConnectionError(  # pragma: no cover - guarded above
        str(capability["detail"]),
        state="account_connection_unsupported",
        status_code=400,
    )
