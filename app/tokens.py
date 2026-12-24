"""HMAC-signed action links (plan §10.2).

The raw token travels in the URL and only its SHA-256 hash is stored
(``approval_tokens.token_hash``), so a leaked database never yields a usable
link. The signature covers the whole payload — draft, action, channel,
expiry and nonce — so a token cannot be reinterpreted for another draft or
action, and every signing gets a fresh nonce so identical inputs still
produce different links.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.enums import Action


class TokenError(ValueError):
    """The token is malformed, tampered with, signed with another secret or expired."""


@dataclass(frozen=True)
class ActionToken:
    """The verified payload of an action link."""

    draft_id: int
    action: Action
    channel_id: str
    expires_at: datetime
    nonce: str


# Naive UTC epoch, matching app/clock's naive-UTC convention.
_EPOCH = datetime(1970, 1, 1)


def sign_action(
    *,
    draft_id: int,
    action: Action,
    channel_id: str,
    secret: str,
    now: datetime,
    ttl: timedelta,
    nonce: str | None = None,
) -> str:
    """Build ``payload.signature`` for one action, valid for ``ttl``.

    A ``timedelta`` instead of hours because the undo link (5 minutes) does
    not fit an hourly granularity (decision 2026-12-23, step 3.2).
    """
    nonce = nonce if nonce is not None else secrets.token_hex(8)
    expires_at = now + ttl
    payload = ".".join(
        (
            str(draft_id),
            action.value,
            channel_id,
            str(int((expires_at - _EPOCH).total_seconds())),
            nonce,
        )
    )
    payload_bytes = payload.encode("utf-8")
    signature = _sign(secret, payload_bytes)
    return f"{_b64u_encode(payload_bytes)}.{_b64u_encode(signature)}"


def verify_action(token: str, *, secret: str, now: datetime) -> ActionToken:
    """Recover the payload of ``token`` or raise ``TokenError``.

    Signature first, then structure, then expiry: a forged token never gets
    its fields parsed, and an expired one is rejected even when authentic.
    """
    parts = token.split(".")
    if len(parts) != 2:
        raise TokenError("malformed token: expected payload.signature")
    try:
        payload_bytes = _b64u_decode(parts[0])
        signature = _b64u_decode(parts[1])
    except (ValueError, binascii.Error) as exc:
        raise TokenError("malformed token: not base64url") from exc
    if not hmac.compare_digest(signature, _sign(secret, payload_bytes)):
        raise TokenError("bad signature")

    try:
        fields = payload_bytes.decode("utf-8").split(".")
        if len(fields) != 5:
            raise TokenError("malformed payload")
        draft_id = int(fields[0])
        action = Action(fields[1])
        expires_at = _EPOCH + timedelta(seconds=int(fields[3]))
    except (ValueError, UnicodeDecodeError) as exc:
        raise TokenError("malformed payload") from exc

    if now > expires_at:
        raise TokenError("token expired")
    return ActionToken(
        draft_id=draft_id,
        action=action,
        channel_id=fields[2],
        expires_at=expires_at,
        nonce=fields[4],
    )


def hash_token(token: str) -> str:
    """SHA-256 of the raw token: what goes into the database (plan §10.2)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _sign(secret: str, payload: bytes) -> bytes:
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).digest()


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
