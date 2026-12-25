"""Admin panel authentication (plan §10.4, §11.1).

Three pieces, all deliberately small:

- **Password**: Argon2id via ``argon2-cffi``; an unset
  ``ADMIN_PASSWORD_HASH`` fails closed (no hash → no login).
- **Session**: a stateless HMAC-signed cookie (``session_secret``) carrying
  only an expiry and a nonce — nothing about the user, no server-side table
  to lose on restart, and nothing to revoke except the secret itself. The
  CSRF token is derived from the session token, so a stolen form token is
  useless without the HttpOnly cookie it belongs to.
- **Rate limit**: in-memory failures per IP (decision 2026-12-24: memory,
  not SQLite — a single admin behind Tailscale does not need durability).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from app.clock import utcnow
from app.config import Settings

COOKIE_NAME = "panel_session"

# Naive UTC epoch, matching app/clock's naive-UTC convention.
_EPOCH = datetime(1970, 1, 1)


class LoginRequired(Exception):
    """Raised by the session dependency: no valid cookie on the request."""


def hash_password(password: str) -> str:
    """Produce an Argon2id hash for ``ADMIN_PASSWORD_HASH``."""
    return PasswordHasher().hash(password)


def verify_password(stored: str, password: str) -> bool:
    """Check ``password`` against the configured hash; fails closed."""
    if not stored:
        return False
    try:
        return PasswordHasher().verify(stored, password)
    except (VerificationError, InvalidHashError):
        return False


def issue_session(settings: Settings, *, now: datetime | None = None) -> str:
    """Sign a fresh session cookie valid for ``session_ttl_hours``."""
    now = now or utcnow()
    expires_at = now + timedelta(hours=settings.session_ttl_hours)
    payload = f"{int((expires_at - _EPOCH).total_seconds())}.{secrets.token_hex(8)}"
    return _seal(payload, settings.session_secret)


def verify_session(token: str, *, settings: Settings, now: datetime | None = None) -> bool:
    """True only for an authentic, unexpired session cookie."""
    if not settings.session_secret:
        return False  # fail closed: without a secret nothing can authenticate
    now = now or utcnow()
    payload = _open(token, settings.session_secret)
    if payload is None:
        return False
    try:
        expires_at = _EPOCH + timedelta(seconds=int(payload.split(".", 1)[0]))
    except (ValueError, IndexError):
        return False
    return now <= expires_at


def csrf_for(session_token: str, settings: Settings) -> str:
    """The CSRF token bound to ``session_token`` (form field ``csrf``)."""
    return _hmac_hex(settings.session_secret, f"csrf|{session_token}")


def csrf_matches(session_token: str, candidate: str, settings: Settings) -> bool:
    if not session_token or not candidate:
        return False
    return hmac.compare_digest(csrf_for(session_token, settings), candidate)


# --- In-memory login rate limit ---------------------------------------------

_ATTEMPTS: dict[str, list[datetime]] = {}


def login_allowed(ip: str, settings: Settings, *, now: datetime | None = None) -> bool:
    """False once this IP burned ``login_max_attempts`` inside the window."""
    now = now or utcnow()
    recent = _recent(ip, settings, now)
    return len(recent) < settings.login_max_attempts


def register_failure(ip: str, settings: Settings, *, now: datetime | None = None) -> None:
    now = now or utcnow()
    _ATTEMPTS.setdefault(ip, []).append(now)


def clear_failures(ip: str) -> None:
    _ATTEMPTS.pop(ip, None)


def reset_rate_limit() -> None:
    """Tests start every case from a clean slate."""
    _ATTEMPTS.clear()


def _recent(ip: str, settings: Settings, now: datetime) -> list[datetime]:
    window_start = now - timedelta(minutes=settings.login_lockout_minutes)
    kept = [stamp for stamp in _ATTEMPTS.get(ip, []) if stamp >= window_start]
    if kept:
        _ATTEMPTS[ip] = kept
    else:
        _ATTEMPTS.pop(ip, None)
    return kept


# --- HMAC helpers (payload.signature, base64url, same shape as app.tokens) ---

def _seal(payload: str, secret: str) -> str:
    payload_bytes = payload.encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).digest()
    return f"{_b64u(payload_bytes)}.{_b64u(signature)}"


def _open(token: str, secret: str) -> str | None:
    parts = token.split(".")
    if len(parts) != 2:
        return None
    try:
        payload = base64.urlsafe_b64decode(parts[0] + "=" * (-len(parts[0]) % 4))
        signature = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
    except (ValueError, binascii.Error):
        return None
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).digest()
    if not hmac.compare_digest(signature, expected):
        return None
    return payload.decode("utf-8", errors="replace")


def _hmac_hex(secret: str, message: str) -> str:
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")
