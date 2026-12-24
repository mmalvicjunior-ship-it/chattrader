"""Public registration, sign-in, sign-out, and session endpoints."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from app.auth import (
    AuthUser,
    clear_session_cookies,
    extract_session_token,
    get_current_user,
    set_session_cookies,
)
from app.services.auth_storage import (
    DuplicateAccountError,
    ValidationError,
    diagnose_render_client_ip,
    get_auth_store,
    is_render_proxy_mode,
    is_shared_proxy_mode,
    is_staging_client_ip_audit_enabled,
    normalize_email,
    resolve_render_client_ip,
    staging_client_ip_audit_secret,
)

router = APIRouter(prefix="/api/auth", tags=["authentication"])


class RegisterRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=200)


class LoginRequest(BaseModel):
    email: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=200)


class AuthUserPayload(BaseModel):
    id: int
    email: str


class AuthSessionResponse(BaseModel):
    user: AuthUserPayload
    csrf_token: str = ""


class LogoutResponse(BaseModel):
    status: str


def _raw_header_values(request: Request, name: str) -> list[str]:
    """Return every raw header line for ``name`` (duplicates stay visible)."""
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict) and isinstance(scope.get("headers"), list):
        wanted = name.lower().encode("latin-1")
        return [
            value.decode("latin-1")
            for key, value in scope["headers"]
            if isinstance(key, (bytes, bytearray)) and bytes(key).lower() == wanted
        ]
    raw = request.headers.get(name)
    return [raw] if raw is not None else []


def _client_ip(request: Request) -> str:
    # Do not trust client-supplied forwarding headers by default. In trusted
    # mode Uvicorn has already resolved the peer from headers only from the
    # configured proxy IPs; in shared mode the peer is the shared proxy and
    # per-email limits carry throttling. Render mode is the exception: the
    # operator asserts Render-only ingress, Uvicorn trust stays off, and the
    # application resolves the ingress-appended rightmost address itself
    # (see resolve_render_client_ip). Direct untrusted clients can never
    # select this path unless the operator enables Render mode.
    client = request.client
    peer = client.host if client and client.host else None
    if is_render_proxy_mode():
        return resolve_render_client_ip(
            peer,
            _raw_header_values(request, "x-forwarded-for"),
            _raw_header_values(request, "cf-connecting-ip"),
            _raw_header_values(request, "true-client-ip"),
        )
    return peer or "unknown"


def _rate_limit_keys(email: str, request: Request) -> list[str]:
    keys = [f"email:{email}"]
    if not is_shared_proxy_mode():
        keys.append(f"ip:{_client_ip(request)}")
    return keys


# TEMPORARY staging-only instrumentation (remove after Render header
# verification; see backend/README.md "Render deployments"). It emits only
# from the login path, only when STAGING_CLIENT_IP_AUDIT=1 plus a separate
# staging secret are set, and only in Render mode. Fields are booleans,
# counts, enums, and truncated HMAC-SHA256 hashes keyed by that secret:
# raw IP addresses, secrets, credentials, cookies, and tokens are never
# logged. Emitted at WARNING so the line is visible under default logging.
_STAGING_AUDIT_LOGGER = logging.getLogger("chattrader.staging_client_ip_audit")


def _audit_hash(secret: str, value: str | None) -> str | None:
    if not value:
        return None
    digest = hmac.new(
        secret.encode("utf-8"), value.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return digest[:12]


def _emit_staging_client_ip_audit(request: Request) -> None:
    if not is_render_proxy_mode() or not is_staging_client_ip_audit_enabled():
        return
    secret = staging_client_ip_audit_secret()
    if not secret:
        return
    xff_values = _raw_header_values(request, "x-forwarded-for")
    cf_values = _raw_header_values(request, "cf-connecting-ip")
    true_values = _raw_header_values(request, "true-client-ip")
    diagnosis = diagnose_render_client_ip(xff_values, cf_values, true_values)
    rightmost = diagnosis["rightmost"]
    second_rightmost = diagnosis["second_rightmost"]
    cf_ip = diagnosis["cf_connecting_ip"]
    client = request.client
    peer_text = client.host if client and client.host else "unknown"

    def _eq(left: object, right: object) -> bool | None:
        if left is None or right is None:
            return None
        return bool(left == right)

    fields = {
        "event": "staging_client_ip_audit",
        "xff_present": any(str(v).strip() for v in xff_values),
        "xff_entries": diagnosis["xff_entry_count"],
        "cf_present": any(str(v).strip() for v in cf_values),
        "true_present": any(str(v).strip() for v in true_values),
        "rightmost_eq_cf": _eq(rightmost, cf_ip),
        "second_rightmost_eq_cf": _eq(second_rightmost, cf_ip),
        "resolved_source": "rightmost" if diagnosis["candidate"] is not None else "peer",
        "fallback_reason": diagnosis["fallback_reason"],
        "hash_rightmost": _audit_hash(secret, str(rightmost) if rightmost else None),
        "hash_cf": _audit_hash(secret, str(cf_ip) if cf_ip else None),
        "hash_peer": _audit_hash(secret, peer_text),
    }
    _STAGING_AUDIT_LOGGER.warning(
        "staging_client_ip_audit %s", json.dumps(fields, sort_keys=True)
    )


def _raise_rate_limit(retry_after: int) -> None:
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many failed sign-in attempts. Try again later.",
        headers={"Retry-After": str(max(1, int(retry_after)))},
    )


def _issue_session(response: Response, user: dict[str, object]) -> AuthSessionResponse:
    session = get_auth_store().create_session(int(user["id"]))
    set_session_cookies(
        response,
        token=session.token,
        csrf_token=session.csrf_token,
        max_age=session.max_age,
    )
    return AuthSessionResponse(
        user=AuthUserPayload(id=int(user["id"]), email=str(user["email"])),
        csrf_token=session.csrf_token,
    )


@router.post(
    "/register",
    response_model=AuthSessionResponse,
    status_code=status.HTTP_201_CREATED,
)
def register(
    payload: RegisterRequest,
    response: Response,
) -> AuthSessionResponse:
    """Create a new account and sign it in. Never returns a session token."""
    store = get_auth_store()
    try:
        user = store.create_user(payload.email, payload.password)
    except ValidationError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(error)
        ) from error
    except DuplicateAccountError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(error)
        ) from error
    return _issue_session(response, user)


@router.post("/login", response_model=AuthSessionResponse)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
) -> AuthSessionResponse:
    """Sign in with email and password, throttling repeated failures."""
    store = get_auth_store()
    email = normalize_email(payload.email)
    keys = _rate_limit_keys(email, request)
    _emit_staging_client_ip_audit(request)

    for key in keys:
        remaining = store.login_lock_seconds(key)
        if remaining > 0:
            _raise_rate_limit(remaining)

    user = store.authenticate(email, payload.password)
    if user is None:
        for key in keys:
            store.record_login_failure(key)
        # The same message is used for unknown emails and wrong passwords.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # A successful sign-in clears that account's failure counter. The per-IP
    # backstop is left to expire naturally so it still catches spraying across
    # many accounts from one address.
    store.clear_login_failures(f"email:{email}")
    return _issue_session(response, user)


@router.get("/me", response_model=AuthSessionResponse)
def me(user: AuthUser = Depends(get_current_user)) -> AuthSessionResponse:
    """Return the signed-in account and its CSRF token for cookie sessions.

    A cross-origin browser cannot read the API-scoped ``chattrader_csrf``
    cookie from ``document.cookie``, so the authenticated session response
    returns the exact validated token for the double-submit header. No session
    token is ever returned; bearer clients receive no CSRF token.
    """
    return AuthSessionResponse(
        user=AuthUserPayload(id=user.id, email=user.email),
        csrf_token=user.csrf_token,
    )


@router.post("/logout", response_model=LogoutResponse)
def logout(request: Request, response: Response) -> LogoutResponse:
    """Clear the caller's own session. Idempotent and safe to retry.

    Logout deliberately does not require CSRF: it only removes the caller's own
    session, and forcing a token would leave users stuck signed in when a CSRF
    cookie has already been cleared. It never touches another user's session.
    """
    token, _source = extract_session_token(request)
    if token:
        get_auth_store().delete_session(token)
    clear_session_cookies(response)
    return LogoutResponse(status="signed_out")
