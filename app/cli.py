"""Command line entry points (plan §14.1).

``python -m app.cli authorize`` runs the OAuth flow in a browser, stores the
tokens encrypted and then lists recent comments to prove the credential works
(phase 1.1 acceptance criterion).
"""

from __future__ import annotations

import argparse
import sys
import webbrowser
from collections.abc import Callable, Sequence
from typing import Any

from googleapiclient.discovery import build
from sqlalchemy.orm import Session

from app import oauth
from app.config import Settings, get_settings
from app.db import SessionLocal
from app.youtube import YouTubeClient

COMMENT_TEXT_LIMIT = 120


def build_flow(settings: Settings) -> oauth.AuthorizationFlow:
    return oauth.build_flow(
        settings.google_client_id,
        settings.google_client_secret,
        settings.google_oauth_redirect_uri,
    )


def open_browser(url: str) -> None:
    if not webbrowser.open(url):
        print(f"Open this URL manually:\n{url}")


def wait_for_code(
    redirect_uri: str,
    state: str,
    *,
    on_listening: Callable[[], None] | None = None,
    timeout: float = 300.0,
) -> str:
    """Serve the redirect URI, then let the browser reach it."""
    with oauth.CallbackServer(redirect_uri, timeout=timeout) as server:
        if on_listening is not None:
            on_listening()
        return server.wait_for_code(expected_state=state)


def build_service(credentials: Any) -> Any:
    return build("youtube", "v3", credentials=credentials, cache_discovery=False)


def cmd_authorize(
    limit: int = 5, *, session: Session | None = None, settings: Settings | None = None
) -> int:
    """Run the OAuth flow, persist the tokens and list recent comments."""
    settings = settings or get_settings()
    if not settings.youtube_channel_id:
        print("YOUTUBE_CHANNEL_ID is missing from .env", file=sys.stderr)
        return 1

    own_session = session is None
    session = session or SessionLocal()
    try:
        try:
            flow = build_flow(settings)
            url, state = oauth.start_authorization(flow)
            code = wait_for_code(
                settings.google_oauth_redirect_uri,
                state,
                on_listening=lambda: open_browser(url),
            )
            credentials = oauth.exchange_code(flow, code)
            oauth.save_credentials(
                session,
                channel_id=settings.youtube_channel_id,
                credentials=credentials,
                fernet_key=settings.fernet_key,
            )
            # read back from the database: proves the stored token is usable
            credentials = oauth.load_credentials(
                session,
                channel_id=settings.youtube_channel_id,
                fernet_key=settings.fernet_key,
                client_id=settings.google_client_id,
                client_secret=settings.google_client_secret,
            )
        except oauth.OAuthError as exc:
            print(f"authorization failed: {exc}", file=sys.stderr)
            return 1
        client = YouTubeClient(
            build_service(credentials), settings.youtube_channel_id
        )
        threads = client.list_threads()
    finally:
        if own_session:
            session.close()

    _print_comments(threads, limit)
    return 0


def _print_comments(threads: list[dict[str, Any]], limit: int) -> None:
    """Show the newest top-level comments; never prints a token."""
    for thread in threads[:limit]:
        snippet = thread.get("snippet", {}).get("topLevelComment", {}).get("snippet", {})
        author = snippet.get("authorDisplayName", "?")
        video_id = thread.get("snippet", {}).get("videoId", "")
        text = " ".join(snippet.get("textOriginal", "").split())[:COMMENT_TEXT_LIMIT]
        print(f"- {author} ({video_id}): {text}")
    if not threads:
        print("(no comments found)")
    elif len(threads) > limit:
        print(f"... y {len(threads) - limit} mas (usa --limit para ver mas)")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli", description="YouTube Comment Responder CLI"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    authorize_parser = subparsers.add_parser(
        "authorize", help="authorize the YouTube API and store the tokens"
    )
    authorize_parser.add_argument(
        "--limit", type=int, default=5, help="how many recent comments to list"
    )
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:  # argparse exits with 2 on bad input
        return int(exc.code or 0)

    if args.command == "authorize":
        return cmd_authorize(limit=args.limit)
    return 2


if __name__ == "__main__":
    sys.exit(main())
