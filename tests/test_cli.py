"""Phase 1.1 — `python -m app.cli authorize`.

The browser, the callback server and the YouTube service are injected, so the
test exercises the real orchestration without any network access.
"""

from typing import Any

import pytest
from cryptography.fernet import Fernet
from google.oauth2.credentials import Credentials
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import cli, oauth
from app.config import Settings
from app.models import Channel
from tests.fakes.youtube import FakeYouTubeService

CHANNEL_ID = "UC0123456789abcdefghij"
KEY = Fernet.generate_key().decode()

THREAD_PAGE = {
    "items": [
        {
            "id": "thread-1",
            "snippet": {
                "videoId": "vid-1",
                "topLevelComment": {
                    "id": "comment-1",
                    "snippet": {
                        "authorDisplayName": "Fan Uno",
                        "textOriginal": "gran video",
                    },
                },
            },
        },
        {
            "id": "thread-2",
            "snippet": {
                "videoId": "vid-2",
                "topLevelComment": {
                    "id": "comment-2",
                    "snippet": {
                        "authorDisplayName": "Fan Dos",
                        "textOriginal": "otro comentario",
                    },
                },
            },
        },
    ]
}


def make_settings(**overrides: Any) -> Settings:
    values = {
        "youtube_channel_id": CHANNEL_ID,
        "youtube_api_key": "AIza-test-key",
        "google_client_id": "cid.apps.googleusercontent.com",
        "google_client_secret": "csec",
        "google_oauth_redirect_uri": "http://localhost:8000/auth/callback",
        "fernet_key": KEY,
    }
    values.update(overrides)
    return Settings(**values)


class FakeFlow:
    """Duck-typed stand-in for google_auth_oauthlib's InstalledAppFlow."""

    def __init__(self) -> None:
        self.received_code: str | None = None
        self.credentials = Credentials(
            token="ya29.cli-secret",
            refresh_token="refresh-cli-secret",
            token_uri="https://oauth2.googleapis.com/token",
            client_id="cid.apps.googleusercontent.com",
            client_secret="csec",
            scopes=["https://www.googleapis.com/auth/youtube.force-ssl"],
        )

    def authorization_url(self, **kwargs: Any) -> tuple[str, str]:
        return ("https://accounts.google.com/o/oauth2/auth?response_type=code", "cli-state")

    def fetch_token(self, *, code: str) -> dict[str, str]:
        self.received_code = code
        return {"access_token": "ya29.cli-secret"}


@pytest.fixture()
def fake_flow() -> FakeFlow:
    return FakeFlow()


def fake_wait_code(redirect_uri: str, state: str, **kwargs: Any) -> str:
    """Stand-in for the callback server: opens the browser, then hands back a code."""
    on_listening = kwargs.get("on_listening")
    if on_listening is not None:
        on_listening()
    return "auth-code-1"


def test_authorize_saves_the_tokens_and_lists_recent_comments(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    fake_flow: FakeFlow,
) -> None:
    service = FakeYouTubeService(thread_pages=[THREAD_PAGE], replies_pages={})
    opened: list[str] = []
    used: list[Settings] = []

    monkeypatch.setattr(cli, "build_flow", lambda settings: fake_flow)
    monkeypatch.setattr(cli, "open_browser", opened.append)
    monkeypatch.setattr(cli, "wait_for_code", fake_wait_code)
    monkeypatch.setattr(cli, "build_service", lambda settings: used.append(settings) or service)

    exit_code = cli.cmd_authorize(limit=5, session=db_session, settings=make_settings())

    out = capsys.readouterr().out
    assert exit_code == 0
    assert fake_flow.received_code == "auth-code-1"
    assert opened and opened[0].startswith("https://accounts.google.com/")
    assert "Fan Uno" in out and "gran video" in out
    assert "Fan Dos" in out and "otro comentario" in out

    # the read service is built from the API-key settings (plan §11.4):
    # no OAuth credential reaches the service, so it cannot write
    assert used and used[0].youtube_api_key == "AIza-test-key"

    row = db_session.scalar(select(Channel).where(Channel.channel_id == CHANNEL_ID))
    assert row is not None
    assert oauth.decrypt_token(row.refresh_token_enc, KEY) == "refresh-cli-secret"
    assert oauth.decrypt_token(row.access_token_enc, KEY) == "ya29.cli-secret"


def test_authorize_never_prints_a_token(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    fake_flow: FakeFlow,
) -> None:
    service = FakeYouTubeService(thread_pages=[THREAD_PAGE], replies_pages={})
    monkeypatch.setattr(cli, "build_flow", lambda settings: fake_flow)
    monkeypatch.setattr(cli, "open_browser", lambda url: None)
    monkeypatch.setattr(cli, "wait_for_code", fake_wait_code)
    monkeypatch.setattr(cli, "build_service", lambda settings: service)

    cli.cmd_authorize(limit=5, session=db_session, settings=make_settings())
    out = capsys.readouterr().out

    assert "ya29.cli-secret" not in out
    assert "refresh-cli-secret" not in out


def test_authorize_without_a_channel_id_fails_before_starting_the_flow(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    def explode(settings: Settings) -> Any:
        raise AssertionError("flow must not be built without a channel id")

    monkeypatch.setattr(cli, "build_flow", explode)

    exit_code = cli.cmd_authorize(
        limit=5, session=db_session, settings=make_settings(youtube_channel_id="")
    )

    err = capsys.readouterr().err
    assert exit_code == 1
    assert "YOUTUBE_CHANNEL_ID" in err


def test_authorize_without_an_api_key_fails_before_starting_the_flow(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    def explode(settings: Settings) -> Any:
        raise AssertionError("flow must not be built without an API key")

    monkeypatch.setattr(cli, "build_flow", explode)

    exit_code = cli.cmd_authorize(
        limit=5, session=db_session, settings=make_settings(youtube_api_key="")
    )

    err = capsys.readouterr().err
    assert exit_code == 1
    assert "YOUTUBE_API_KEY" in err


def test_authorize_reports_a_denied_consent(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    fake_flow: FakeFlow,
) -> None:
    monkeypatch.setattr(cli, "build_flow", lambda settings: fake_flow)
    monkeypatch.setattr(cli, "open_browser", lambda url: None)

    def deny(*_args: Any, **_kwargs: Any) -> str:
        raise oauth.OAuthError("authorization denied: access_denied")

    monkeypatch.setattr(cli, "wait_for_code", deny)

    exit_code = cli.cmd_authorize(
        limit=5, session=db_session, settings=make_settings()
    )

    assert exit_code == 1
    assert "access_denied" in capsys.readouterr().err


def test_main_rejects_an_unknown_command() -> None:
    assert cli.main(["definitely-not-a-command"]) == 2
