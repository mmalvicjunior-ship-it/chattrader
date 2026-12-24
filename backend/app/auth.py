"""Request authentication, CSRF protection, and secure cookie helpers.

Browsers authenticate with an HttpOnly session cookie. Unsafe cookie-authenticated
requests must also present the double-submit CSRF token. API clients and tests may
authenticate with an ``Authorization: Bearer`` token instead, which is not
vulnerable to browser CSRF and therefore does not require the CSRF header.
"""

from __future__ import annotations

import hmac
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request, Response, status

from app.services.auth_storage import (
    get_auth_store,
    is_production,
    reset_auth_state,
)

SESSION_COOKIE_DEFAULT = "chattrader_session"
CSRF_COOKIE_DEFAULT = "chattrader_csrf"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass(frozen=True)
class AuthUser:
    """The authenticated identity attached to protected endpoints."""

    id: int
    email: str
    # Only populated for cookie-authenticated requests whose CSRF cookie
    # matches the server-side session hash. Cross-origin browser frontends
    # cannot read an API-scoped document.cookie, so the authenticated session
    # response returns this exact token for the double-submit header.
    csrf_token: str = ""


def session_cookie_name() -> str:
    return (os.getenv("AUTH_SESSION_COOKIE") or SESSION_COOKIE_DEFAULT).strip()


def csrf_cookie_name() -> str:
    return (os.getenv("AUTH_CSRF_COOKIE") or CSRF_COOKIE_DEFAULT).strip()


def session_cookie_secure() -> bool:
    raw = os.getenv("AUTH_COOKIE_SECURE")
    if raw is None or not raw.strip():
        return is_production()
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def session_cookie_samesite() -> str:
    raw = (os.getenv("AUTH_COOKIE_SAMESITE") or "lax").strip().lower()
    if raw not in {"lax", "strict", "none"}:
        return "lax"
    if raw == "none" and not session_cookie_secure():
        # SameSite=None is only accepted by browsers together with Secure.
        return "lax"
    return raw


def cookie_domain() -> str | None:
    raw = (os.getenv("AUTH_COOKIE_DOMAIN") or "").strip()
    return raw or None


def set_session_cookies(
    response: Response,
    *,
    token: str,
    csrf_token: str,
    max_age: int,
) -> None:
    """Issue the HttpOnly session cookie and the readable CSRF cookie."""
    max_age = max(0, int(max_age))
    common = {
        "max_age": max_age,
        # Expires mirrors Max-Age for clients/proxies that only honour the
        # absolute form; both describe the same server-side session expiry.
        "expires": datetime.now(timezone.utc) + timedelta(seconds=max_age),
        "path": "/",
        "secure": session_cookie_secure(),
        "samesite": session_cookie_samesite(),
        "domain": cookie_domain(),
    }
    response.set_cookie(
        session_cookie_name(),
        token,
        httponly=True,
        **common,
    )
    response.set_cookie(
        csrf_cookie_name(),
        csrf_token,
        httponly=False,
        **common,
    )


def clear_session_cookies(response: Response) -> None:
    common = {
        "path": "/",
        "secure": session_cookie_secure(),
        "samesite": session_cookie_samesite(),
        "domain": cookie_domain(),
    }
    response.delete_cookie(
        session_cookie_name(), httponly=True, **common
    )
    response.delete_cookie(
        csrf_cookie_name(), httponly=False, **common
    )


def extract_session_token(request: Request) -> tuple[str | None, str | None]:
    """Return (token, source) where source is 'bearer', 'cookie', or None."""
    authorization = request.headers.get("authorization") or ""
    if authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        if token:
            return token, "bearer"
    cookie_token = request.cookies.get(session_cookie_name())
    if cookie_token:
        return cookie_token, "cookie"
    return None, None


def _unauthorized(detail: str = "Authentication required.") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _validate_csrf(request: Request, session: dict[str, object]) -> None:
    header_token = request.headers.get("x-csrf-token") or ""
    cookie_token = request.cookies.get(csrf_cookie_name()) or ""
    if (
        not header_token
        or not cookie_token
        or not hmac.compare_digest(header_token, cookie_token)
        or not get_auth_store().verify_csrf(session, header_token)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CSRF validation failed. Reload the page and try again.",
        )


def get_current_user(request: Request, response: Response) -> AuthUser:
    """FastAPI dependency that requires a valid session.

    The test suite overrides this dependency with a local bypass user. Real
    deployments always receive a real user or a 401/403.
    """
    token, source = extract_session_token(request)
    if not token:
        raise _unauthorized()
    session = get_auth_store().get_session(token)
    if session is None:
        if source == "cookie":
            clear_session_cookies(response)
        raise _unauthorized("Your session has expired. Please sign in again.")
    csrf_token = ""
    if source == "cookie":
        candidate = request.cookies.get(csrf_cookie_name()) or ""
        if candidate and get_auth_store().verify_csrf(session, candidate):
            csrf_token = candidate
    if source == "cookie" and request.method.upper() not in SAFE_METHODS:
        _validate_csrf(request, session)
    if source == "cookie" and session.get("renewed"):
        # The store extended the server-side expiry (sliding renewal).
        # Re-issue the browser cookies with the extended lifetime, reusing
        # the caller's existing CSRF cookie value when it still matches the
        # stored CSRF hash, so the browser copy cannot expire earlier than
        # the session it references. Bearer clients need no cookie rewrite.
        if csrf_token:
            set_session_cookies(
                response,
                token=token,
                csrf_token=csrf_token,
                max_age=int(session.get("max_age") or 0),
            )
    return AuthUser(
        id=int(session["user_id"]),
        email=str(session["email"]),
        csrf_token=csrf_token,
    )


def get_optional_user(request: Request) -> AuthUser | None:
    """Best-effort identity for endpoints such as logout that must be idempotent."""
    token, _source = extract_session_token(request)
    if not token:
        return None
    session = get_auth_store().get_session(token)
    if session is None:
        return None
    return AuthUser(id=int(session["user_id"]), email=str(session["email"]))
