"""Secure account and session storage for Chattrader.

The auth database is deliberately separate from every paper-trading or demo
database. Passwords are hashed with scrypt, session and CSRF tokens are stored
only as keyed hashes, and login throttling is persisted so a process restart
does not erase a lockout.

SQLite is the default. When DATABASE_URL points at PostgreSQL the same
interface is backed by PostgreSQL; psycopg is imported lazily by the database
helper. No secret, password, raw token, or database path is ever returned
through the HTTP API.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import math
import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

from app.services.database import (
    PostgresIntegrityError,
    SchemaInitializer,
    connect_postgres,
    database_key,
    database_url,
    using_postgres,
    validate_database_url,
)

# backend/app/services/auth_storage.py -> parents[2] is the backend directory.
_BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_AUTH_DB_PATH = _BACKEND_DIR / "data" / "auth.sqlite3"

MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 200
MAX_EMAIL_LENGTH = 254
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_KEYLEN = 64
_SCRYPT_MAXMEM = 64 * 1024 * 1024

_DEV_SECRET = (
    "chattrader-local-development-secret-change-before-deploying-anywhere"
)
_COOKIE_NAME_PATTERN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_WEAK_SECRETS = {
    "",
    "change-me",
    "changeme",
    "change_me",
    "default",
    "dev",
    "development",
    "password",
    "secret",
    "test",
    "test-secret",
}

_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        csrf_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id)",
    """
    CREATE TABLE IF NOT EXISTS login_attempts (
        scope_key TEXT PRIMARY KEY,
        attempts INTEGER NOT NULL DEFAULT 0,
        window_started_at TEXT NOT NULL,
        locked_until TEXT
    )
    """,
)

# PostgreSQL equivalents. Timestamps stay ISO-8601 TEXT so the existing
# comparison and parsing logic is identical on both backends.
_PG_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS users (
        id BIGSERIAL PRIMARY KEY,
        email TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        csrf_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON sessions(expires_at)",
    """
    CREATE TABLE IF NOT EXISTS login_attempts (
        scope_key TEXT PRIMARY KEY,
        attempts INTEGER NOT NULL DEFAULT 0,
        window_started_at TEXT NOT NULL,
        locked_until TEXT
    )
    """,
)

_auth_schema = SchemaInitializer("auth")


class AuthError(Exception):
    """Base class for expected authentication failures."""


class ValidationError(AuthError):
    """The supplied email or password is not acceptable."""


class DuplicateAccountError(AuthError):
    """An account with this email already exists."""


class RateLimitError(AuthError):
    """Too many failed sign-in attempts; the caller must wait."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("Too many failed sign-in attempts. Try again later.")
        self.retry_after = max(1, int(retry_after))


@dataclass(frozen=True)
class SessionTokens:
    token: str
    csrf_token: str
    expires_at: str
    max_age: int


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def is_production() -> bool:
    """True when the process is explicitly running as a production deployment."""
    environment = (
        os.getenv("APP_ENV") or os.getenv("ENVIRONMENT") or ""
    ).strip().lower()
    return environment in {"production", "prod"}


def _configured_secret() -> str:
    return (os.getenv("AUTH_SECRET") or "").strip()


def _secret_is_strong(secret: str) -> bool:
    return (
        len(secret) >= 32
        and len(set(secret)) >= 16
        and secret.strip().lower() not in _WEAK_SECRETS
    )


def get_auth_secret() -> bytes:
    """Return the server-side key used to hash opaque tokens.

    Production refuses to run without a strong, non-default secret. Local
    development falls back to a clearly named development key so a fresh clone
    still works without committing a real secret.
    """
    secret = _configured_secret()
    if is_production():
        if not _secret_is_strong(secret):
            raise RuntimeError(
                "AUTH_SECRET must be set to a strong, unique value of at least "
                "32 characters with sufficient character diversity before "
                "starting Chattrader in production."
            )
        return secret.encode("utf-8")
    if secret:
        return secret.encode("utf-8")
    return _DEV_SECRET.encode("utf-8")


def _is_vercel_runtime() -> bool:
    """True when running inside a Vercel serverless function instance."""
    if (os.getenv("VERCEL") or "").strip().lower() in {"1", "true", "yes"}:
        return True
    return bool((os.getenv("VERCEL_ENV") or "").strip())


def validate_auth_configuration() -> None:
    """Fail fast on unsafe production configuration.

    Production must explicitly configure HTTPS origins, trusted proxies, and
    separate storage outside the application checkout. This runs before API
    modules are imported because those modules construct SQLite-backed services.
    """
    if _is_vercel_runtime() and not using_postgres():
        # Serverless instances do not share a local filesystem: each instance
        # would get its own ephemeral SQLite file, so an account or session
        # created by one instance is missing on the next and the user is
        # logged out immediately after registering. Refuse to run instead of
        # silently losing accounts; a shared PostgreSQL DATABASE_URL is the
        # supported storage for this runtime.
        raise RuntimeError(
            "Refusing to start on Vercel without a shared DATABASE_URL: "
            "serverless instances do not share a local SQLite file, so "
            "accounts and sessions created on one instance would be lost "
            "on another. Configure a PostgreSQL DATABASE_URL for Vercel "
            "deployments."
        )
    if not is_production():
        return
    if not _secret_is_strong(_configured_secret()):
        raise RuntimeError(
            "Refusing to start in production without a strong AUTH_SECRET "
            "(minimum 32 characters, sufficient character diversity, and not a default value)."
        )
    secure_cookie = (os.getenv("AUTH_COOKIE_SECURE") or "").strip().lower()
    if secure_cookie not in {"1", "true", "yes", "on"}:
        raise RuntimeError(
            "AUTH_COOKIE_SECURE must explicitly be true in production; "
            "session cookies must be HTTPS-only."
        )
    same_site = (os.getenv("AUTH_COOKIE_SAMESITE") or "lax").strip().lower()
    if same_site not in {"lax", "strict", "none"}:
        raise RuntimeError(
            "AUTH_COOKIE_SAMESITE must be one of lax, strict, or none."
        )
    if same_site == "none" and secure_cookie not in {"1", "true", "yes", "on"}:
        raise RuntimeError("SameSite=None requires secure session cookies.")
    session_cookie = (os.getenv("AUTH_SESSION_COOKIE") or "chattrader_session").strip()
    csrf_cookie = (os.getenv("AUTH_CSRF_COOKIE") or "chattrader_csrf").strip()
    if (
        not _COOKIE_NAME_PATTERN.fullmatch(session_cookie)
        or not _COOKIE_NAME_PATTERN.fullmatch(csrf_cookie)
        or session_cookie == csrf_cookie
    ):
        raise RuntimeError(
            "AUTH_SESSION_COOKIE and AUTH_CSRF_COOKIE must be distinct valid cookie names."
        )
    if (os.getenv("AUTH_COOKIE_DOMAIN") or "").strip():
        raise RuntimeError(
            "AUTH_COOKIE_DOMAIN is not supported in production; use host-only cookies."
        )

    configured_cors_origins()
    render_proxy = is_render_proxy_mode()
    shared_proxy = is_shared_proxy_mode()
    trusted_configured = bool((os.getenv("TRUSTED_PROXY_IPS") or "").strip())
    proxy_modes = sum((render_proxy, shared_proxy, trusted_configured))
    if proxy_modes > 1:
        raise RuntimeError(
            "Set exactly one proxy mode: TRUSTED_PROXY_IPS, "
            "AUTH_SHARED_PROXY_MODE=true, or AUTH_RENDER_PROXY_MODE=true, not "
            "a combination. Ambiguous proxy trust is rejected."
        )
    if proxy_modes == 0:
        # Raises the explicit production message (with Render guidance when
        # the platform-provided RENDER=true marker is present).
        configured_trusted_proxy_ips()
    elif trusted_configured:
        # Validate entries (including the never-wildcard rule) even though
        # the list is known to be non-empty.
        configured_trusted_proxy_ips()
    if using_postgres():
        # A PostgreSQL deployment stores every account in DATABASE_URL, so the
        # four local SQLite paths are not used. All non-storage safety checks
        # above still apply unchanged.
        validate_database_url(database_url(), production=True)
    else:
        _validate_production_storage_paths()


def _validate_origin(origin: str, *, production: bool) -> None:
    parsed = urlsplit(origin)
    if (
        "*" in origin
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError(f"Invalid CORS origin: {origin!r}. Use an origin without a path.")
    try:
        parsed.port
    except ValueError as error:
        raise RuntimeError(f"Invalid CORS origin port in {origin!r}.") from error
    if production:
        if parsed.scheme != "https":
            raise RuntimeError(
                f"Production CORS origin {origin!r} must use HTTPS."
            )
    elif parsed.scheme not in {"http", "https"}:
        raise RuntimeError(f"Invalid CORS origin scheme in {origin!r}.")
    elif parsed.scheme == "http" and parsed.hostname not in {
        "localhost",
        "127.0.0.1",
        "::1",
    }:
        raise RuntimeError("HTTP CORS origins are allowed only for local development.")


def configured_cors_origins() -> list[str]:
    """Return exact configured origins, rejecting wildcards and unsafe origins."""
    configured = os.getenv("CORS_ORIGINS", "")
    extras = [origin.strip() for origin in configured.split(",") if origin.strip()]
    production = is_production()
    if production and not extras:
        raise RuntimeError(
            "CORS_ORIGINS must contain at least one explicit HTTPS frontend origin."
        )
    for origin in extras:
        _validate_origin(origin, production=production)
    local_defaults = (
        []
        if production
        else ["http://127.0.0.1:5173", "http://localhost:5173"]
    )
    return list(dict.fromkeys([*local_defaults, *extras]))


def is_shared_proxy_mode() -> bool:
    """True when running behind a managed proxy without static inbound IPs.

    When enabled, Uvicorn does not trust forwarded headers and login throttling
    relies on per-email limits rather than a shared proxy IP.
    """
    raw = (os.getenv("AUTH_SHARED_PROXY_MODE") or "").strip().lower()
    if not raw:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError("AUTH_SHARED_PROXY_MODE must be true or false.")


def is_render_proxy_mode() -> bool:
    """True only when the operator explicitly opts into Render ingress trust.

    Render terminates public traffic at its own managed proxy layer and does
    not publish a fixed inbound proxy IP range, so an exact
    ``TRUSTED_PROXY_IPS`` list cannot be configured there. This mode is the
    operator's assertion that (a) the service is reachable only through
    Render's ingress (never exposed directly to untrusted clients), and
    (b) Uvicorn must keep ``proxy_headers`` off so it never rewrites the
    connection peer from forwarding headers. Client-IP resolution for
    throttling then happens in the application layer only, using the
    rightmost ``X-Forwarded-For`` entry that Render appends (see
    :func:`resolve_render_client_ip`).

    Never enable this on a directly reachable host: there, a caller could
    supply the rightmost forwarding value itself.
    """
    raw = (os.getenv("AUTH_RENDER_PROXY_MODE") or "").strip().lower()
    if not raw:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError("AUTH_RENDER_PROXY_MODE must be true or false.")


_MAX_RENDER_FORWARDED_ENTRIES = 16


def _parse_forwarded_ip(value: Any) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse one forwarding-header entry strictly, or return None."""
    if value is None:
        return None
    text = str(value).strip()
    # Reject ports, brackets, zone ids, embedded whitespace, and empty noise:
    # a genuine appended entry from the ingress is a bare IP literal.
    if not text or "%" in text or any(character.isspace() for character in text):
        return None
    try:
        parsed = ipaddress.ip_address(text)
    except ValueError:
        return None
    # Normalise IPv4-mapped IPv6 literals so cross-header comparisons and
    # throttle keys match the equivalent IPv4 address.
    mapped = getattr(parsed, "ipv4_mapped", None)
    return mapped or parsed


def diagnose_render_client_ip(
    forwarded_for_values: list[str] | None,
    cf_connecting_ip_values: list[str] | None = None,
    true_client_ip_values: list[str] | None = None,
) -> dict[str, Any]:
    """Diagnose Render forwarding headers without trusting caller values.

    Returns parsed (never raw-string) IPs plus a machine-readable
    ``fallback_reason`` (``"none"`` when a candidate was accepted). Duplicate
    header lines are rejected as ambiguous **including blank-plus-real
    duplicates**: every raw line counts, so filtering blanks first can never
    turn two lines into one trusted line. Used by
    :func:`resolve_render_client_ip` and by the temporary staging-only audit
    instrumentation, so measurement and enforcement cannot diverge.
    """
    result: dict[str, Any] = {
        "candidate": None,
        "rightmost": None,
        "second_rightmost": None,
        "cf_connecting_ip": None,
        "true_client_ip": None,
        "xff_entry_count": 0,
        "fallback_reason": "none",
    }
    xff_lines = list(forwarded_for_values or [])
    result["xff_entry_count"] = sum(
        len(str(line).split(","))
        for line in xff_lines
        if line is not None and str(line).strip()
    )
    if not xff_lines:
        result["fallback_reason"] = "missing_xff"
        return result
    if len(xff_lines) != 1:
        result["fallback_reason"] = "duplicate_xff"
        return result
    entries = [entry.strip() for entry in str(xff_lines[0]).split(",")]
    parsed_entries = [_parse_forwarded_ip(entry) for entry in entries]
    if parsed_entries:
        result["rightmost"] = parsed_entries[-1]
        if len(parsed_entries) >= 2:
            result["second_rightmost"] = parsed_entries[-2]
    # Parse single-value edge headers independently so staging measurement
    # can compare them even when the XFF chain itself is rejected below.
    for values, key in (
        (cf_connecting_ip_values, "cf_connecting_ip"),
        (true_client_ip_values, "true_client_ip"),
    ):
        lines = list(values or [])
        if len(lines) == 1:
            result[key] = _parse_forwarded_ip(lines[0])
    if len(entries) > _MAX_RENDER_FORWARDED_ENTRIES:
        result["fallback_reason"] = "too_many_entries"
        return result
    if any(not entry for entry in entries):
        result["fallback_reason"] = "empty_entry"
        return result
    if any(item is None for item in parsed_entries):
        result["fallback_reason"] = "malformed_xff"
        return result
    candidate = parsed_entries[-1]
    assert candidate is not None
    for label, values in (
        ("cf", cf_connecting_ip_values),
        ("true", true_client_ip_values),
    ):
        lines = list(values or [])
        if not lines:
            continue
        parsed_value = result["cf_connecting_ip" if label == "cf" else "true_client_ip"]
        if len(lines) != 1:
            result["fallback_reason"] = f"{label}_duplicate"
            return result
        if parsed_value is None:
            result["fallback_reason"] = f"{label}_malformed"
            return result
        if parsed_value != candidate:
            result["fallback_reason"] = f"{label}_mismatch"
            return result
    result["candidate"] = candidate
    return result


def is_staging_client_ip_audit_enabled() -> bool:
    """Temporary staging-only audit gate; strictly the literal value ``1``.

    Deliberately ignores platform markers such as ``RENDER=true``: the audit
    can never activate merely because the app happens to run on Render.
    """
    return (os.getenv("STAGING_CLIENT_IP_AUDIT") or "").strip() == "1"


def staging_client_ip_audit_secret() -> str | None:
    """Staging-only HMAC key for audit comparisons; None unless usable."""
    secret = (os.getenv("STAGING_CLIENT_IP_AUDIT_SECRET") or "").strip()
    return secret if len(secret) >= 16 else None


def resolve_render_client_ip(
    peer_ip: str | None,
    forwarded_for_values: list[str] | None,
    cf_connecting_ip_values: list[str] | None = None,
    true_client_ip_values: list[str] | None = None,
) -> str:
    """Resolve the throttling client IP for Render-ingress requests.

    Render does not clear caller-supplied ``X-Forwarded-For`` values; it
    appends the address of the client connecting to it. The rightmost entry
    is therefore the ingress-observed client address and everything to its
    left is caller-controlled noise that is ignored (never trusted). When
    the ingress (Render runs behind Cloudflare) also sends
    ``CF-Connecting-IP`` / ``True-Client-Ip``, those single-value headers are
    set by the edge from the actual connecting client and must agree with
    the rightmost entry; any disagreement is treated as ambiguity.

    Every failure path — missing header, duplicate header lines, malformed
    entries, an over-long chain, or a cross-header mismatch — falls back to
    the connection peer. On Render that peer is a shared ingress address, so
    a failure degrades to one shared throttle bucket (fail-closed) instead
    of letting a caller mint fresh identities by rotating header values.
    Either way, an attacker gains nothing by spoofing: only the
    ingress-appended value is ever used, and it cannot be influenced by
    header content the caller sends.
    """
    fallback = str(peer_ip).strip() if peer_ip and str(peer_ip).strip() else "unknown"
    diagnosis = diagnose_render_client_ip(
        forwarded_for_values, cf_connecting_ip_values, true_client_ip_values
    )
    candidate = diagnosis["candidate"]
    return str(candidate) if candidate is not None else fallback


def configured_trusted_proxy_ips() -> list[str]:
    """Return trusted proxy IPs/networks for Uvicorn, never wildcard trust."""
    raw = (os.getenv("TRUSTED_PROXY_IPS") or "").strip()
    entries = [item.strip() for item in raw.split(",") if item.strip()]
    if is_production() and not entries:
        guidance = ""
        if (os.getenv("RENDER") or "").strip().lower() in {"1", "true"}:
            guidance = (
                " No fixed proxy IP list exists on Render; instead set "
                "AUTH_RENDER_PROXY_MODE=true (Render provides RENDER=true) so "
                "the application resolves the ingress-appended client IP."
            )
        raise RuntimeError(
            "TRUSTED_PROXY_IPS must list the exact trusted reverse-proxy IPs "
            f"or networks.{guidance}"
        )
    if "*" in entries:
        raise RuntimeError("TRUSTED_PROXY_IPS must never contain '*'.")
    for entry in entries:
        try:
            ipaddress.ip_network(entry, strict=False)
        except ValueError as error:
            raise RuntimeError(
                f"Invalid trusted proxy IP or network: {entry!r}."
            ) from error
    return entries


def _is_within(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _required_production_path(name: str, *, directory: bool) -> Path:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        raise RuntimeError(
            f"{name} must be explicitly set to an absolute path on persistent storage."
        )
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        raise RuntimeError(f"{name} must be an absolute path in production.")
    resolved = candidate.resolve()
    if _is_within(resolved, _BACKEND_DIR.parent.resolve()):
        raise RuntimeError(
            f"{name} must be outside the application checkout so deployments "
            "cannot reuse or overwrite local account data."
        )
    if resolved.exists() and resolved.is_dir() != directory:
        expected = "directory" if directory else "database file"
        raise RuntimeError(f"{name} must point to a {expected}.")
    return resolved


def _validate_production_storage_paths() -> None:
    paths = {
        "AUTH_DB_PATH": _required_production_path("AUTH_DB_PATH", directory=False),
        "USER_DATA_ROOT": _required_production_path("USER_DATA_ROOT", directory=True),
        "PAPER_TRADING_DB_PATH": _required_production_path(
            "PAPER_TRADING_DB_PATH", directory=False
        ),
        "DEMO_SIMULATION_DB_PATH": _required_production_path(
            "DEMO_SIMULATION_DB_PATH", directory=False
        ),
    }
    db_paths = [
        paths["AUTH_DB_PATH"],
        paths["PAPER_TRADING_DB_PATH"],
        paths["DEMO_SIMULATION_DB_PATH"],
    ]
    if len(set(db_paths)) != len(db_paths):
        raise RuntimeError(
            "AUTH_DB_PATH, PAPER_TRADING_DB_PATH, and DEMO_SIMULATION_DB_PATH "
            "must be separate files."
        )
    user_root = paths["USER_DATA_ROOT"]
    if any(_is_within(db_path, user_root) for db_path in db_paths):
        raise RuntimeError(
            "Authentication and legacy Paper/Demo databases must be separate "
            "from USER_DATA_ROOT."
        )


def resolve_auth_db_path(
    db_path: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolve the auth database independently of the working directory."""
    if db_path is None:
        configured = os.getenv("AUTH_DB_PATH")
        candidate = Path(configured) if configured else DEFAULT_AUTH_DB_PATH
    else:
        candidate = Path(db_path)
    candidate = candidate.expanduser()
    if not candidate.is_absolute():
        candidate = _BACKEND_DIR / candidate
    return candidate.resolve()


def session_ttl_seconds() -> int:
    """Session lifetime in seconds, configurable for tests and deployments."""
    raw_seconds = (os.getenv("AUTH_SESSION_SECONDS") or "").strip()
    if raw_seconds:
        try:
            parsed = int(raw_seconds)
        except ValueError:
            parsed = 0
        if parsed > 0:
            return parsed
    raw_days = (os.getenv("AUTH_SESSION_DAYS") or "30").strip()
    try:
        days = float(raw_days)
    except ValueError:
        days = 30.0
    if days <= 0:
        days = 30.0
    return int(days * 24 * 60 * 60)


def _positive_env(name: str, fallback: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return fallback
    try:
        value = int(raw)
    except ValueError:
        return fallback
    return value if value > 0 else fallback


def _rate_settings() -> tuple[int, int, int]:
    return (
        _positive_env("AUTH_MAX_FAILED_ATTEMPTS", 5),
        _positive_env("AUTH_FAILURE_WINDOW_SECONDS", 15 * 60),
        _positive_env("AUTH_LOCKOUT_SECONDS", 15 * 60),
    )


def _max_attempts_for(scope_key: str) -> int:
    # Per-IP limits are intentionally looser than per-email limits so one
    # attacker cannot easily lock out every account behind a shared NAT.
    if scope_key.startswith("ip:"):
        return _positive_env("AUTH_IP_MAX_FAILED_ATTEMPTS", 20)
    return _positive_env("AUTH_MAX_FAILED_ATTEMPTS", 5)


def normalize_email(email: str) -> str:
    return str(email or "").strip().lower()


def validate_email(email: str) -> str:
    normalized = normalize_email(email)
    if not normalized or len(normalized) > MAX_EMAIL_LENGTH:
        raise ValidationError("Enter a valid email address.")
    if not EMAIL_PATTERN.match(normalized):
        raise ValidationError("Enter a valid email address.")
    return normalized


def validate_password(password: str) -> str:
    if not isinstance(password, str):
        raise ValidationError("Password must be text.")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValidationError(
            f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
        )
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValidationError(
            f"Password must be at most {MAX_PASSWORD_LENGTH} characters."
        )
    if not password.strip():
        raise ValidationError("Password cannot be only spaces.")
    return password


def hash_password(password: str) -> str:
    """Hash a password with scrypt and a fresh random salt."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_KEYLEN,
        maxmem=_SCRYPT_MAXMEM,
    )
    return (
        f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}"
        f"${salt.hex()}${digest.hex()}"
    )


def verify_password(password: str, encoded: str) -> bool:
    """Constant-time verification of a stored scrypt password hash."""
    try:
        scheme, n, r, p, salt_hex, digest_hex = str(encoded).split("$")
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
        candidate = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
            maxmem=_SCRYPT_MAXMEM,
        )
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(candidate, expected)


_dummy_hash_lock = threading.Lock()
_dummy_hash: str | None = None


def _timing_dummy_hash() -> str:
    global _dummy_hash
    if _dummy_hash is None:
        with _dummy_hash_lock:
            if _dummy_hash is None:
                _dummy_hash = hash_password("chattrader-timing-equalizer")
    return _dummy_hash


def hash_token(token: str) -> str:
    """Keyed hash for session and CSRF tokens. Raw tokens are never stored."""
    return hmac.new(
        get_auth_secret(), str(token).encode("utf-8"), hashlib.sha256
    ).hexdigest()


class AuthStore:
    """SQLite- or PostgreSQL-backed users, sessions, and login throttling."""

    def __init__(self, db_path: str | os.PathLike[str] | None = None) -> None:
        self._postgres = using_postgres()
        self.db_path = None if self._postgres else resolve_auth_db_path(db_path)
        self._write_lock = threading.RLock()

    @contextmanager
    def _connection(self) -> Iterator[Any]:
        if self._postgres:
            connection = connect_postgres()
            try:
                _auth_schema.ensure(_PG_SCHEMA_SQL, connection)
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()
            return
        assert self.db_path is not None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            with connection:
                for statement in _SCHEMA_SQL:
                    connection.execute(statement)
            try:
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        finally:
            connection.close()

    def initialize(self) -> None:
        """Create auth tables and fail startup if its configured database is unusable."""
        with self._connection():
            pass

    # ------------------------------------------------------------------
    # Accounts
    # ------------------------------------------------------------------
    def create_user(self, email: str, password: str) -> dict[str, object]:
        normalized = validate_email(email)
        validate_password(password)
        password_hash = hash_password(password)
        created_at = _iso(_utc_now())
        with self._write_lock:
            try:
                with self._connection() as connection:
                    if self._postgres:
                        row = connection.execute(
                            "INSERT INTO users (email, password_hash, created_at) "
                            "VALUES (?, ?, ?) RETURNING id",
                            (normalized, password_hash, created_at),
                        ).fetchone()
                        user_id = int(row["id"])
                    else:
                        cursor = connection.execute(
                            "INSERT INTO users (email, password_hash, created_at) "
                            "VALUES (?, ?, ?)",
                            (normalized, password_hash, created_at),
                        )
                        user_id = int(cursor.lastrowid)
            except (sqlite3.IntegrityError, *PostgresIntegrityError) as error:
                raise DuplicateAccountError(
                    "An account with this email already exists."
                ) from error
        return {"id": user_id, "email": normalized, "created_at": created_at}

    def authenticate(self, email: str, password: str) -> dict[str, object] | None:
        normalized = normalize_email(email)
        with self._connection() as connection:
            row = connection.execute(
                "SELECT id, email, password_hash, created_at FROM users "
                "WHERE email = ?",
                (normalized,),
            ).fetchone()
        if row is None:
            # Keep the failure path close to the success path in timing so a
            # caller cannot enumerate registered emails cheaply.
            verify_password(password, _timing_dummy_hash())
            return None
        if not verify_password(password, str(row["password_hash"])):
            return None
        return {
            "id": int(row["id"]),
            "email": str(row["email"]),
            "created_at": str(row["created_at"]),
        }

    def find_user_by_email(self, email: str) -> dict[str, Any] | None:
        """Find one account by normalised email for server-side owner checks.

        Only public identity fields are returned; no password hash, session or
        secret is exposed to callers.
        """
        normalized = normalize_email(email)
        if not normalized:
            return None
        with self._connection() as connection:
            row = connection.execute(
                "SELECT id, email FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
        if row is None:
            return None
        return {"id": int(row["id"]), "email": str(row["email"])}

    def count_users(self) -> int:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM users"
            ).fetchone()
        return int(row["count"]) if row else 0

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------
    def create_session(
        self,
        user_id: int,
        *,
        ttl_seconds: int | None = None,
    ) -> SessionTokens:
        ttl = session_ttl_seconds() if ttl_seconds is None else int(ttl_seconds)
        ttl = max(0, ttl)
        token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(32)
        now = _utc_now()
        expires = now + timedelta(seconds=ttl)
        with self._write_lock:
            with self._connection() as connection:
                connection.execute(
                    "DELETE FROM sessions WHERE expires_at <= ?",
                    (_iso(now),),
                )
                connection.execute(
                    "INSERT INTO sessions "
                    "(token_hash, user_id, csrf_hash, created_at, expires_at, "
                    " last_seen_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        hash_token(token),
                        int(user_id),
                        hash_token(csrf_token),
                        _iso(now),
                        _iso(expires),
                        _iso(now),
                    ),
                )
        return SessionTokens(
            token=token,
            csrf_token=csrf_token,
            expires_at=_iso(expires),
            max_age=ttl,
        )

    def get_session(self, token: str) -> dict[str, object] | None:
        if not token:
            return None
        token_hash = hash_token(token)
        now = _utc_now()
        with self._write_lock:
            with self._connection() as connection:
                row = connection.execute(
                    "SELECT sessions.user_id, sessions.csrf_hash, "
                    "sessions.created_at, sessions.expires_at, "
                    "sessions.last_seen_at, users.email "
                    "FROM sessions JOIN users ON users.id = sessions.user_id "
                    "WHERE sessions.token_hash = ?",
                    (token_hash,),
                ).fetchone()
                if row is None:
                    return None
                expires = _parse_iso(str(row["expires_at"]))
                if expires is None or expires <= now:
                    connection.execute(
                        "DELETE FROM sessions WHERE token_hash = ?",
                        (token_hash,),
                    )
                    return None
                # Sliding renewal: an actively used session whose remaining
                # life has fallen below half of its original lifetime is
                # extended by that full lifetime, so engaged users are not
                # logged out mid-work. The absolute expiry still applies to
                # idle sessions; renewal never makes a session permanent.
                created = _parse_iso(str(row["created_at"]))
                total_lifetime = (
                    (expires - created).total_seconds() if created else 0.0
                )
                remaining = (expires - now).total_seconds()
                renewed = False
                effective_expires = expires
                if total_lifetime > 0 and remaining <= total_lifetime / 2:
                    effective_expires = now + timedelta(seconds=total_lifetime)
                    connection.execute(
                        "UPDATE sessions SET expires_at = ?, last_seen_at = ? "
                        "WHERE token_hash = ?",
                        (_iso(effective_expires), _iso(now), token_hash),
                    )
                    renewed = True
                else:
                    last_seen = _parse_iso(str(row["last_seen_at"]))
                    if (
                        last_seen is None
                        or (now - last_seen).total_seconds() >= 60
                    ):
                        connection.execute(
                            "UPDATE sessions SET last_seen_at = ? "
                            "WHERE token_hash = ?",
                            (_iso(now), token_hash),
                        )
        return {
            "user_id": int(row["user_id"]),
            "email": str(row["email"]),
            "csrf_hash": str(row["csrf_hash"]),
            "created_at": str(row["created_at"]),
            "expires_at": _iso(effective_expires)
            if renewed
            else str(row["expires_at"]),
            # Internal renewal hints for the cookie layer: when ``renewed``
            # is set the caller re-issues the browser cookies so the cookie
            # lifetime matches the extended server-side expiry.
            "renewed": renewed,
            "max_age": int(total_lifetime)
            if renewed
            else max(0, int(remaining)),
        }

    def delete_session(self, token: str) -> None:
        if not token:
            return
        with self._write_lock:
            with self._connection() as connection:
                connection.execute(
                    "DELETE FROM sessions WHERE token_hash = ?",
                    (hash_token(token),),
                )

    def delete_user_sessions(self, user_id: int) -> None:
        with self._write_lock:
            with self._connection() as connection:
                connection.execute(
                    "DELETE FROM sessions WHERE user_id = ?", (int(user_id),)
                )

    def verify_csrf(self, session: dict[str, object], csrf_token: str) -> bool:
        if not csrf_token:
            return False
        expected = str(session.get("csrf_hash") or "")
        return hmac.compare_digest(hash_token(csrf_token), expected)

    # ------------------------------------------------------------------
    # Login throttling
    # ------------------------------------------------------------------
    def login_lock_seconds(self, scope_key: str) -> int:
        _max_attempts, window_seconds, _lock_seconds = _rate_settings()
        now = _utc_now()
        with self._connection() as connection:
            row = connection.execute(
                "SELECT attempts, window_started_at, locked_until "
                "FROM login_attempts WHERE scope_key = ?",
                (scope_key,),
            ).fetchone()
            if row is None:
                return 0
            locked_until = _parse_iso(row["locked_until"])
            if locked_until is not None and locked_until > now:
                return max(
                    1, math.ceil((locked_until - now).total_seconds())
                )
            started = _parse_iso(row["window_started_at"])
            if (
                started is None
                or (now - started).total_seconds() > window_seconds
            ):
                connection.execute(
                    "DELETE FROM login_attempts WHERE scope_key = ?",
                    (scope_key,),
                )
            return 0

    def record_login_failure(self, scope_key: str) -> None:
        max_attempts = _max_attempts_for(scope_key)
        _email_max, window_seconds, lock_seconds = _rate_settings()
        now = _utc_now()
        with self._write_lock:
            with self._connection() as connection:
                row = connection.execute(
                    "SELECT attempts, window_started_at FROM login_attempts "
                    "WHERE scope_key = ?",
                    (scope_key,),
                ).fetchone()
                started = _parse_iso(row["window_started_at"]) if row else None
                if (
                    row is None
                    or started is None
                    or (now - started).total_seconds() > window_seconds
                ):
                    attempts = 1
                    window_started_at = _iso(now)
                else:
                    attempts = int(row["attempts"]) + 1
                    window_started_at = str(row["window_started_at"])
                locked_until = (
                    _iso(now + timedelta(seconds=lock_seconds))
                    if attempts >= max_attempts
                    else None
                )
                connection.execute(
                    "INSERT INTO login_attempts "
                    "(scope_key, attempts, window_started_at, locked_until) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(scope_key) DO UPDATE SET "
                    "attempts = excluded.attempts, "
                    "window_started_at = excluded.window_started_at, "
                    "locked_until = excluded.locked_until",
                    (scope_key, attempts, window_started_at, locked_until),
                )

    def clear_login_failures(self, scope_key: str) -> None:
        with self._write_lock:
            with self._connection() as connection:
                connection.execute(
                    "DELETE FROM login_attempts WHERE scope_key = ?",
                    (scope_key,),
                )


_store_lock = threading.RLock()
_store: AuthStore | None = None
_store_path: Any = None


def get_auth_store() -> AuthStore:
    """Return a store for the current AUTH_DB_PATH or DATABASE_URL target."""
    global _store, _store_path
    key: Any = database_key() if using_postgres() else resolve_auth_db_path()
    with _store_lock:
        if _store is None or _store_path != key:
            _store = AuthStore() if using_postgres() else AuthStore(key)
            _store_path = key
        return _store


def reset_auth_state() -> None:
    """Test helper: forget the cached store so env changes take effect."""
    global _store, _store_path
    with _store_lock:
        _store = None
        _store_path = None
    _auth_schema.reset()
