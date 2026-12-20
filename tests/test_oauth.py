"""Phase 1.1 — OAuth flow, token encryption and persistence.

Nothing here touches the network: the flow object, the refresh step and the
callback server are all exercised locally (project invariant: tests never call
real APIs).
"""

from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

import pytest
from cryptography.fernet import Fernet
from google.oauth2.credentials import Credentials
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import oauth
from app.models import Channel

CHANNEL_ID = "UC0123456789abcdefghij"
CLIENT_ID = "cid.apps.googleusercontent.com"
CLIENT_SECRET = "csec"
REDIRECT_URI = "http://localhost:8000/auth/callback"
KEY = Fernet.generate_key().decode()


def credentials(
    *,
    token: str = "ya29.access-secret",
    refresh_token: str = "refresh-secret",
    expiry: datetime | None = None,
) -> Credentials:
    return Credentials(
        token=token,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        scopes=[oauth.YOUTUBE_FORCE_SSL_SCOPE],
        expiry=expiry,
    )


def query_params(url: str) -> dict[str, list[str]]:
    return parse_qs(urlparse(url).query)


def browser_get(port: int, path: str) -> None:
    """Simulate the browser hitting the local callback server."""
    try:
        urlopen(f"http://127.0.0.1:{port}{path}", timeout=5).read()
    except HTTPError:
        return  # an unknown path answering 404 is the expected behavior


def channel_row(session: Session) -> Channel:
    row = session.scalar(select(Channel).where(Channel.channel_id == CHANNEL_ID))
    assert row is not None, "channel row was not persisted"
    return row


# --- flow ---------------------------------------------------------------


def test_build_flow_uses_registered_redirect_and_full_scope() -> None:
    flow = oauth.build_flow(CLIENT_ID, CLIENT_SECRET, REDIRECT_URI)

    url, state = oauth.start_authorization(flow)
    params = query_params(url)

    assert params["redirect_uri"] == [REDIRECT_URI]
    assert params["client_id"] == [CLIENT_ID]
    # full permissions (read + reply), but only against the dev channel (plan §11.4)
    assert params["scope"] == [oauth.YOUTUBE_FORCE_SSL_SCOPE]
    assert params["access_type"] == ["offline"]  # refresh token (plan B: weekly reauth)
    assert params["prompt"] == ["consent"]  # Google withholds refresh tokens otherwise
    assert params["response_type"] == ["code"]
    assert state and params["state"] == [state]
    assert params["code_challenge_method"] == ["S256"]  # PKCE


def test_exchange_code_hands_the_code_to_the_flow_and_returns_credentials() -> None:
    expected = credentials()

    class FakeFlow:
        received: str | None = None
        credentials = expected

        def fetch_token(self, *, code: str) -> dict[str, str]:
            self.received = code
            return {"access_token": "ya29.access-secret"}

    flow = FakeFlow()

    result = oauth.exchange_code(flow, "the-auth-code")

    assert flow.received == "the-auth-code"
    assert result is expected


# --- callback parsing ---------------------------------------------------


def test_parse_callback_returns_code_and_state() -> None:
    assert oauth.parse_callback("code=abc123&state=st4te", expected_state="st4te") == (
        "abc123",
        "st4te",
    )


def test_parse_callback_rejects_a_denied_request() -> None:
    with pytest.raises(oauth.OAuthError, match="access_denied"):
        oauth.parse_callback("error=access_denied&state=st4te", expected_state="st4te")


def test_parse_callback_rejects_a_missing_code() -> None:
    with pytest.raises(oauth.OAuthError, match="code"):
        oauth.parse_callback("state=st4te", expected_state="st4te")


def test_parse_callback_rejects_a_state_mismatch() -> None:
    with pytest.raises(oauth.OAuthError, match="state"):
        oauth.parse_callback("code=abc123&state=other", expected_state="st4te")


# --- local callback server ----------------------------------------------


def test_callback_server_delivers_the_code_only_on_the_registered_path() -> None:
    with oauth.CallbackServer("http://127.0.0.1:0/auth/callback", timeout=5) as server:
        browser_get(server.port, "/evil?code=decoy&state=st4te")  # wrong path: 404
        browser_get(server.port, "/auth/callback?code=real-code&state=st4te")

        assert server.wait_for_code(expected_state="st4te") == "real-code"


def test_callback_server_rejects_a_foreign_state() -> None:
    with oauth.CallbackServer("http://127.0.0.1:0/auth/callback", timeout=5) as server:
        browser_get(server.port, "/auth/callback?code=abc&state=not-mine")

        with pytest.raises(oauth.OAuthError, match="state"):
            server.wait_for_code(expected_state="st4te")


def test_callback_server_times_out_without_a_callback() -> None:
    with oauth.CallbackServer("http://127.0.0.1:0/auth/callback", timeout=0.2) as server:
        with pytest.raises(oauth.OAuthError, match="timed out"):
            server.wait_for_code(expected_state="st4te")


# --- encryption and persistence -----------------------------------------


def test_save_credentials_encrypts_both_tokens(db_session: Session) -> None:
    oauth.save_credentials(
        db_session,
        channel_id=CHANNEL_ID,
        credentials=credentials(),
        fernet_key=KEY,
    )

    row = channel_row(db_session)
    assert row.refresh_token_enc != "refresh-secret"
    assert row.access_token_enc != "ya29.access-secret"
    assert "refresh-secret" not in (row.access_token_enc or "")
    assert oauth.decrypt_token(row.refresh_token_enc, KEY) == "refresh-secret"
    assert oauth.decrypt_token(row.access_token_enc, KEY) == "ya29.access-secret"


def test_save_credentials_stores_expiry_as_naive_utc(db_session: Session) -> None:
    expiry = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)

    oauth.save_credentials(
        db_session,
        channel_id=CHANNEL_ID,
        credentials=credentials(expiry=expiry),
        fernet_key=KEY,
    )

    assert channel_row(db_session).token_expires_at == expiry


def test_save_credentials_upserts_a_single_channel_row(db_session: Session) -> None:
    oauth.save_credentials(
        db_session, channel_id=CHANNEL_ID, credentials=credentials(), fernet_key=KEY
    )
    oauth.save_credentials(
        db_session,
        channel_id=CHANNEL_ID,
        credentials=credentials(token="ya29.rotated", refresh_token="refresh-rotated"),
        fernet_key=KEY,
    )

    count = db_session.scalar(
        select(func.count()).select_from(Channel).where(Channel.channel_id == CHANNEL_ID)
    )
    row = channel_row(db_session)
    assert count == 1
    assert oauth.decrypt_token(row.access_token_enc, KEY) == "ya29.rotated"
    assert oauth.decrypt_token(row.refresh_token_enc, KEY) == "refresh-rotated"


def test_save_credentials_rejects_a_missing_key(db_session: Session) -> None:
    with pytest.raises(oauth.OAuthError, match="FERNET_KEY"):
        oauth.save_credentials(
            db_session, channel_id=CHANNEL_ID, credentials=credentials(), fernet_key=""
        )


def test_load_credentials_returns_decrypted_valid_tokens(db_session: Session) -> None:
    expiry = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
    oauth.save_credentials(
        db_session,
        channel_id=CHANNEL_ID,
        credentials=credentials(expiry=expiry),
        fernet_key=KEY,
    )
    refreshed: list[Credentials] = []

    loaded = oauth.load_credentials(
        db_session,
        channel_id=CHANNEL_ID,
        fernet_key=KEY,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        refresher=refreshed.append,
    )

    assert loaded.token == "ya29.access-secret"
    assert loaded.refresh_token == "refresh-secret"
    assert loaded.client_id == CLIENT_ID
    assert loaded.scopes == [oauth.YOUTUBE_FORCE_SSL_SCOPE]
    assert refreshed == []  # still valid: no refresh call, no extra quota


def test_load_credentials_refreshes_an_expired_token_and_persists_it(
    db_session: Session,
) -> None:
    past = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
    oauth.save_credentials(
        db_session,
        channel_id=CHANNEL_ID,
        credentials=credentials(expiry=past),
        fernet_key=KEY,
    )

    def fake_refresh(creds: Credentials) -> None:
        creds.token = "ya29.rotated"
        creds.expiry = datetime.now(UTC) + timedelta(hours=1)

    loaded = oauth.load_credentials(
        db_session, channel_id=CHANNEL_ID, fernet_key=KEY, refresher=fake_refresh
    )

    assert loaded.token == "ya29.rotated"
    row = channel_row(db_session)
    assert oauth.decrypt_token(row.access_token_enc, KEY) == "ya29.rotated"


def test_load_credentials_without_a_channel_row_raises(db_session: Session) -> None:
    with pytest.raises(oauth.OAuthError, match="not authorized"):
        oauth.load_credentials(db_session, channel_id=CHANNEL_ID, fernet_key=KEY)


def test_load_credentials_without_a_refresh_token_raises(db_session: Session) -> None:
    oauth.save_credentials(
        db_session,
        channel_id=CHANNEL_ID,
        credentials=credentials(refresh_token=""),
        fernet_key=KEY,
    )

    with pytest.raises(oauth.OAuthError, match="refresh"):
        oauth.load_credentials(db_session, channel_id=CHANNEL_ID, fernet_key=KEY)
