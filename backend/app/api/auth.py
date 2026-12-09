"""Public registration, sign-in, sign-out, and session endpoints."""

from __future__ import annotations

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
    get_auth_store,
    is_shared_proxy_mode,
    normalize_email,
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


class LogoutResponse(BaseModel):
    status: str


def _client_ip(request: Request) -> str:
    # Do not trust client-supplied forwarding headers by default. Deployments
    # behind a trusted proxy can add rate limiting at that layer.
    client = request.client
    return client.host if client and client.host else "unknown"


def _rate_limit_keys(email: str, request: Request) -> list[str]:
    keys = [f"email:{email}"]
    if not is_shared_proxy_mode():
        keys.append(f"ip:{_client_ip(request)}")
    return keys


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
        user=AuthUserPayload(id=int(user["id"]), email=str(user["email"]))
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
    """Return the signed-in account. Requires a valid session or bearer token."""
    return AuthSessionResponse(
        user=AuthUserPayload(id=user.id, email=user.email)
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
