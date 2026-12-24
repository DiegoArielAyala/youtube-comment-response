"""Command line entry points (plan §14.1).

- ``python -m app.cli authorize`` runs the OAuth flow in a browser, stores the
  tokens encrypted and then lists recent comments through the read-only API
  key service (phase 1.1 acceptance criterion; plan §7.1 and §11.4).
- ``python -m app.cli style-bootstrap`` extracts the youtuber's reply history
  and generates the versioned style profile v1 (phase 2.2; plan §8.1–§8.2).
- ``python -m app.cli mail`` delivers one email per drafted comment still in
  the mail queue (phase 3.1; plan §7.3 and §10.1).
"""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from collections.abc import Callable, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import oauth
from app.ai import AIClient, AiError, GeminiGenerator
from app.config import Settings, get_settings
from app.db import SessionLocal
from app.enums import CommentStatus
from app.generate import GenerationError, generate_draft
from app.mailer import Mailer, MailError, send_pending_emails
from app.models import Comment
from app.style import (
    StyleError,
    build_profile,
    refresh_profile_if_due,
    revert_profile,
)
from app.youtube import YouTubeClient, build_service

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


def cmd_authorize(
    limit: int = 5, *, session: Session | None = None, settings: Settings | None = None
) -> int:
    """Run the OAuth flow, persist the tokens and list recent comments."""
    settings = settings or get_settings()
    if not settings.youtube_channel_id:
        print("YOUTUBE_CHANNEL_ID is missing from .env", file=sys.stderr)
        return 1
    if not settings.youtube_api_key:
        # reads go through the API key: without it nothing can be listed
        print("YOUTUBE_API_KEY is missing from .env", file=sys.stderr)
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
            # read back from the database: proves the stored token decrypts
            # (it is only used from Phase 4 on — plan §7.1, §11.4)
            oauth.load_credentials(
                session,
                channel_id=settings.youtube_channel_id,
                fernet_key=settings.fernet_key,
                client_id=settings.google_client_id,
                client_secret=settings.google_client_secret,
            )
        except oauth.OAuthError as exc:
            print(f"authorization failed: {exc}", file=sys.stderr)
            return 1
        # reads use the API key: it cannot write, so during Phases 0–3 no
        # write-capable credential exists (plan §11.4)
        client = YouTubeClient(
            build_service(settings), settings.youtube_channel_id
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


def cmd_style_bootstrap(
    *,
    session: Session | None = None,
    settings: Settings | None = None,
    client: AIClient | None = None,
) -> int:
    """Extract style history, generate the profile and print it (plan §8.1–§8.2).

    The client is injected in tests; production builds the budgeted
    ``AIClient`` over the real Gemini generator, so this command counts
    against the free-tier caps like any other call.
    """
    settings = settings or get_settings()
    if not settings.youtube_channel_id:
        print("YOUTUBE_CHANNEL_ID is missing from .env", file=sys.stderr)
        return 1

    own_session = session is None
    session = session or SessionLocal()
    try:
        if client is None:
            client = AIClient(settings, GeminiGenerator.from_settings(settings))
        profile = build_profile(
            session, settings, client, channel_id=settings.youtube_channel_id
        )
    except (StyleError, ValueError) as exc:
        print(f"style bootstrap failed: {exc}", file=sys.stderr)
        return 1
    finally:
        if own_session:
            session.close()

    print(json.dumps(profile.profile_json, ensure_ascii=False, indent=2))
    print(f"profile v{profile.version} active (source={profile.source})")
    return 0


def cmd_draft(
    *,
    limit: int = 10,
    comment_id: str | None = None,
    session: Session | None = None,
    settings: Settings | None = None,
    client: AIClient | None = None,
) -> int:
    """Generate drafts for pending comments (plan §8.3; step 2.3).

    One budgeted model call per comment, each inside its own Run, so the
    per-cycle cap never blocks a batch; the daily cap still applies. The
    client is injected in tests; production builds the budgeted ``AIClient``
    over the real Gemini generator, so every call counts against the caps.
    """
    settings = settings or get_settings()
    if not settings.youtube_channel_id:
        print("YOUTUBE_CHANNEL_ID is missing from .env", file=sys.stderr)
        return 1

    own_session = session is None
    session = session or SessionLocal()
    try:
        if client is None:
            client = AIClient(settings, GeminiGenerator.from_settings(settings))
        statement = (
            select(Comment)
            .where(
                Comment.channel_id == settings.youtube_channel_id,
                Comment.status == CommentStatus.NEW,
            )
            .order_by(Comment.published_at.desc())
        )
        if comment_id:
            statement = statement.where(Comment.comment_id == comment_id)
        comments = session.scalars(statement.limit(limit)).all()
        if not comments:
            print("no hay comentarios nuevos")
            return 0
        for comment in comments:
            draft = generate_draft(
                session,
                settings,
                client,
                channel_id=settings.youtube_channel_id,
                comment=comment,
            )
            summary = " ".join(comment.text.split())[:COMMENT_TEXT_LIMIT]
            print(f"[{draft.category}] {comment.author_name}: {summary}")
            print(f"    -> {draft.text_original} (confianza={draft.confidence})")
    except (GenerationError, AiError, ValueError) as exc:
        print(f"generación falló: {exc}", file=sys.stderr)
        return 1
    finally:
        if own_session:
            session.close()
    return 0


def cmd_mail(
    *,
    limit: int | None = None,
    session: Session | None = None,
    settings: Settings | None = None,
    mailer: Mailer | None = None,
) -> int:
    """Send the queued draft emails, one per comment (plan §7.3, §10.1).

    Idempotent by construction: a draft is only dequeued together with its
    delivered email, so rerunning the command never duplicates a send. The
    mailer is injected in tests; production talks STARTTLS to Gmail.
    """
    settings = settings or get_settings()
    if not settings.youtube_channel_id:
        print("YOUTUBE_CHANNEL_ID is missing from .env", file=sys.stderr)
        return 1
    if settings.kill_switch:
        print("kill switch activo: no se envían emails")
        return 0

    own_session = session is None
    session = session or SessionLocal()
    try:
        stats = send_pending_emails(
            session,
            settings,
            channel_id=settings.youtube_channel_id,
            mailer=mailer or Mailer(settings),
            limit=limit,
        )
    except MailError as exc:
        print(f"envío falló: {exc}", file=sys.stderr)
        return 1
    finally:
        if own_session:
            session.close()

    print(f"{stats.sent} emails enviados, {stats.pending} pendientes")
    return 0


def cmd_style_refresh(
    *,
    session: Session | None = None,
    settings: Settings | None = None,
    client: AIClient | None = None,
) -> int:
    """Refresh the style profile when the feedback loop is due (plan §8.4).

    One budgeted model call when due (counts against the free-tier caps),
    zero when there is nothing new to learn. The scheduler (step 5.1) will
    call this; until then it runs on demand.
    """
    settings = settings or get_settings()
    if not settings.youtube_channel_id:
        print("YOUTUBE_CHANNEL_ID is missing from .env", file=sys.stderr)
        return 1

    own_session = session is None
    session = session or SessionLocal()
    try:
        if client is None:
            client = AIClient(settings, GeminiGenerator.from_settings(settings))
        profile = refresh_profile_if_due(
            session, settings, client, channel_id=settings.youtube_channel_id
        )
    except (StyleError, AiError, ValueError) as exc:
        print(f"style refresh falló: {exc}", file=sys.stderr)
        return 1
    finally:
        if own_session:
            session.close()

    if profile is None:
        print("sin cambios: el perfil de estilo sigue vigente")
    else:
        print(f"perfil de estilo actualizado: v{profile.version} (source={profile.source})")
    return 0


def cmd_style_revert(
    *,
    session: Session | None = None,
    settings: Settings | None = None,
) -> int:
    """Reactivate the previous style profile version (plan §8.4, decision B1)."""
    settings = settings or get_settings()
    if not settings.youtube_channel_id:
        print("YOUTUBE_CHANNEL_ID is missing from .env", file=sys.stderr)
        return 1

    own_session = session is None
    session = session or SessionLocal()
    try:
        profile = revert_profile(session, channel_id=settings.youtube_channel_id)
    except StyleError as exc:
        print(f"style revert falló: {exc}", file=sys.stderr)
        return 1
    finally:
        if own_session:
            session.close()

    print(f"perfil de estilo restaurado: v{profile.version} (source={profile.source})")
    return 0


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
    subparsers.add_parser(
        "style-bootstrap",
        help="extract style history and generate the style profile v1",
    )
    draft_parser = subparsers.add_parser(
        "draft", help="generate drafts for pending comments"
    )
    draft_parser.add_argument(
        "--limit", type=int, default=10, help="maximum number of comments to draft"
    )
    draft_parser.add_argument(
        "--comment-id", help="draft only this comment id (must be new)"
    )
    mail_parser = subparsers.add_parser(
        "mail", help="send one email per drafted comment still in the queue"
    )
    mail_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="maximum emails this run (default: EMAIL_MAX_PER_RUN)",
    )
    subparsers.add_parser(
        "style-refresh",
        help="refresh the style profile when the edit feedback loop is due",
    )
    subparsers.add_parser(
        "style-revert",
        help="reactivate the previous style profile version",
    )
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:  # argparse exits with 2 on bad input
        return int(exc.code or 0)

    if args.command == "authorize":
        return cmd_authorize(limit=args.limit)
    if args.command == "style-bootstrap":
        return cmd_style_bootstrap()
    if args.command == "draft":
        return cmd_draft(limit=args.limit, comment_id=args.comment_id)
    if args.command == "mail":
        return cmd_mail(limit=args.limit)
    if args.command == "style-refresh":
        return cmd_style_refresh()
    if args.command == "style-revert":
        return cmd_style_revert()
    return 2


if __name__ == "__main__":
    sys.exit(main())
