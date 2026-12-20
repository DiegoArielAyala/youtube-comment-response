"""YouTube OAuth 2.0 flow, token encryption and persistence (plan §7.1).

Notes:
- Tokens are encrypted at rest with Fernet; the key lives in `.env` (invariant:
  secrets never sit in the database or the logs in the clear).
- The OAuth app is in Google's *Testing* mode, so the flow forces
  ``prompt=consent`` + ``access_type=offline`` to keep receiving a refresh
  token on every weekly re-authorization (plan §7.1, plan B).
- Only two steps touch the network: the code exchange and an optional refresh.
  Both sit behind injectable objects so tests stay hermetic.
"""

from __future__ import annotations

import queue
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Protocol
from urllib.parse import parse_qs, urlparse

from cryptography.fernet import Fernet, InvalidToken
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Channel

# Full YouTube permissions (read + reply) — but the token is authorized
# against the DEVELOPMENT channel only until the production switch at the end
# of the project: swap YOUTUBE_CHANNEL_ID, re-run `authorize` with the real
# account and get a user checkpoint (plan §11.4). Reads still go through the
# API key (app/youtube.build_service), so an expired token only pauses
# publishing, and app/youtube_guard.py blocks every mutation outside the
# allow-list.
YOUTUBE_FORCE_SSL_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"
SCOPES = [YOUTUBE_FORCE_SSL_SCOPE]

AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"


class AuthorizationFlow(Protocol):
    """The slice of google-auth-oauthlib's flow this module relies on."""

    def authorization_url(self, **kwargs: Any) -> tuple[str, str]: ...

    def fetch_token(self, **kwargs: Any) -> Any: ...

    @property
    def credentials(self) -> Credentials: ...


class OAuthError(RuntimeError):
    """The OAuth flow or token storage cannot proceed."""


def build_flow(client_id: str, client_secret: str, redirect_uri: str) -> InstalledAppFlow:
    """Create the local flow bound to the redirect URI registered in Google Cloud."""
    if not client_id or not client_secret:
        raise OAuthError("GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET are missing from .env")
    client_config = {
        "web": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": AUTH_URI,
            "token_uri": TOKEN_URI,
        }
    }
    return InstalledAppFlow.from_client_config(
        client_config, scopes=SCOPES, redirect_uri=redirect_uri
    )


def start_authorization(flow: AuthorizationFlow) -> tuple[str, str]:
    """Return the consent URL and the CSRF ``state`` it carries."""
    url, state = flow.authorization_url(prompt="consent")
    return url, state


def exchange_code(flow: AuthorizationFlow, code: str) -> Credentials:
    """Trade the authorization code for access + refresh tokens."""
    if not code:
        raise OAuthError("callback did not include an authorization code")
    try:
        flow.fetch_token(code=code)
    except Exception as exc:  # oauthlib raises its own error hierarchy
        raise OAuthError(f"token exchange failed: {exc}") from exc
    return flow.credentials


def parse_callback(query: str, *, expected_state: str) -> tuple[str, str]:
    """Extract ``(code, state)`` from the redirect query string, rejecting CSRF."""
    params = parse_qs(query, keep_blank_values=True)
    error = (params.get("error") or [""])[0]
    if error:
        raise OAuthError(f"authorization denied: {error}")
    code = (params.get("code") or [""])[0]
    if not code:
        raise OAuthError("callback is missing the authorization code")
    state = (params.get("state") or [""])[0]
    if state != expected_state:
        raise OAuthError("callback state mismatch (possible CSRF)")
    return code, state


class CallbackServer:
    """One-shot local HTTP server that captures the OAuth redirect.

    It only answers on the exact path of the registered redirect URI and never
    logs the query string, so the authorization code cannot leak.
    """

    def __init__(self, redirect_uri: str, *, timeout: float = 300.0) -> None:
        parsed = urlparse(redirect_uri)
        if parsed.scheme != "http" or not parsed.hostname:
            raise OAuthError(f"redirect URI must be a local http URL: {redirect_uri}")
        self._path = parsed.path or "/"
        self._timeout = timeout
        self._results: queue.Queue[str] = queue.Queue()
        handler = _make_handler(self._path, self._results)
        self._server = ThreadingHTTPServer((parsed.hostname, parsed.port or 0), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def __enter__(self) -> CallbackServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def wait_for_code(self, *, expected_state: str) -> str:
        try:
            query = self._results.get(timeout=self._timeout)
        except queue.Empty as exc:
            raise OAuthError(
                f"timed out after {self._timeout:g}s waiting for the browser callback"
            ) from exc
        code, _state = parse_callback(query, expected_state=expected_state)
        return code


def _make_handler(expected_path: str, results: queue.Queue) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            parsed = urlparse(self.path)
            if parsed.path != expected_path:
                self.send_error(404)
                return
            results.put(parsed.query)
            body = (
                b"<html><body><p>Autorizacion completada. "
                b"Ya podes cerrar esta ventana.</p></body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return  # never write the authorization code to stderr

    return Handler


def _fernet(fernet_key: str) -> Fernet:
    if not fernet_key:
        raise OAuthError("FERNET_KEY is missing from .env")
    try:
        return Fernet(fernet_key.encode())
    except (ValueError, TypeError) as exc:
        raise OAuthError("FERNET_KEY is not a valid Fernet key") from exc


def encrypt_token(value: str, fernet_key: str) -> str:
    return _fernet(fernet_key).encrypt(value.encode()).decode()


def decrypt_token(value: str, fernet_key: str) -> str:
    if not value:
        raise OAuthError("stored token is empty")
    try:
        return _fernet(fernet_key).decrypt(value.encode()).decode()
    except InvalidToken as exc:
        raise OAuthError("cannot decrypt stored token (did FERNET_KEY change?)") from exc


def save_credentials(
    session: Session,
    *,
    channel_id: str,
    credentials: Credentials,
    fernet_key: str,
) -> Channel:
    """Upsert the encrypted tokens of ``channel_id`` (one row per channel)."""
    if not channel_id:
        raise OAuthError("channel_id is required")
    row = session.scalar(select(Channel).where(Channel.channel_id == channel_id))
    if row is None:
        row = Channel(channel_id=channel_id)
        session.add(row)

    refresh_token = credentials.refresh_token or ""
    if refresh_token:
        # Google may omit the refresh token on re-consent: keep the stored one.
        row.refresh_token_enc = encrypt_token(refresh_token, fernet_key)
    if credentials.token:
        row.access_token_enc = encrypt_token(credentials.token, fernet_key)
    row.token_expires_at = _to_naive_utc(credentials.expiry)
    session.commit()
    return row


def load_credentials(
    session: Session,
    *,
    channel_id: str,
    fernet_key: str,
    client_id: str = "",
    client_secret: str = "",
    refresher: Any = None,
) -> Credentials:
    """Decrypt the stored tokens, refreshing and persisting them when expired."""
    row = session.scalar(select(Channel).where(Channel.channel_id == channel_id))
    if row is None:
        raise OAuthError(f"channel {channel_id} is not authorized yet; run authorize first")
    if not row.refresh_token_enc:
        raise OAuthError(f"channel {channel_id} has no refresh token; run authorize first")

    credentials = Credentials(
        token=decrypt_token(row.access_token_enc, fernet_key) if row.access_token_enc else None,
        refresh_token=decrypt_token(row.refresh_token_enc, fernet_key),
        token_uri=TOKEN_URI,
        client_id=client_id,
        client_secret=client_secret,
        scopes=SCOPES,
        # google-auth keeps ``expiry`` as naive UTC, same convention as app/clock.py
        expiry=_to_naive_utc(row.token_expires_at),
    )
    if credentials.valid:
        return credentials

    (refresher or _refresh_from_google)(credentials)
    if credentials.token:
        row.access_token_enc = encrypt_token(credentials.token, fernet_key)
        row.token_expires_at = _to_naive_utc(credentials.expiry)
        session.commit()
    return credentials


def _refresh_from_google(credentials: Credentials) -> None:
    credentials.refresh(Request())


def _to_naive_utc(value: datetime | None) -> datetime | None:
    """SQLite and google-auth both store expiry as naive UTC (see app/clock.py)."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)
