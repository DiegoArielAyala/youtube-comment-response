"""Action links: GET shows, POST executes (plan §10.2–§10.3, §11.5).

The invariant of §11.5 drives the whole module: a ``GET`` over ``/p/{token}``
only renders state (a confirmation form for a fresh link, the outcome for a
used one) and never writes a single row — so a mail or security scanner that
opens every link in the inbox cannot approve, resolve or consume anything.

A ``POST`` is the only mutation path. It re-verifies the token (signature,
structure, expiry, database hash, binding) and then delegates to
``app.actions.execute_action``, which re-checks the comment state and
records the decision. The panel (step 3.3) goes through the same function,
so both front doors behave identically.
"""

from __future__ import annotations

from typing import Annotated, Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from jinja2 import Environment, PackageLoader, select_autoescape
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import tokens
from app.actions import ActionError, execute_action
from app.clock import utcnow
from app.config import Settings, get_settings
from app.db import get_db
from app.enums import Action
from app.models import ApprovalToken, Comment, Draft, Video

router = APIRouter()

_TEMPLATES = Environment(
    loader=PackageLoader("app", "templates"),
    # review.html renders untrusted comment/author text: escape it (§11.3).
    autoescape=select_autoescape(),
)

# Human-readable outcome of each action, shown on the result page.
OUTCOMES: dict[Action, str] = {
    Action.PUBLISH: "aprobado para publicar",
    Action.EDIT: "editado",
    Action.REJECT: "rechazado",
    Action.RESOLVE: "marcado como no responder",
    Action.UNDO: "deshacido",
}


def settings_dependency() -> Settings:
    """Indirection so tests can inject settings without touching the .env."""
    return get_settings()


# Annotated keeps Depends out of the argument defaults (ruff B008) while
# dependency_overrides keeps working: the key is still the function object.
DbSession = Annotated[Session, Depends(get_db)]
ReviewSettings = Annotated[Settings, Depends(settings_dependency)]


@router.get("/p/{token}", response_class=HTMLResponse)
def review_page(
    token: str,
    session: DbSession,
    settings: ReviewSettings,
    undo: str | None = Query(default=None),
) -> Response:
    """Show the review page. Writes nothing, whatever the token is (§11.5)."""
    payload, row, error = _resolve(token, session, settings)
    if error is not None:
        return _error_page(error)

    draft, comment, video = _load_rows(session, payload.draft_id)
    context: dict[str, Any] = {
        "token": token,
        "author_name": comment.author_name,
        "video_title": _video_title(video, comment.video_id),
        "comment_text": comment.text,
        "comment_url": (
            f"https://www.youtube.com/watch?v={comment.video_id}"
            f"&lc={comment.comment_id}"
        ),
        "draft_text": draft.text_edited or draft.text_original,
        "used": row.used_at is not None,
        "outcome": OUTCOMES[row.action],
        "undo_url": "",
        "is_edit": payload.action is Action.EDIT,
        "undo_minutes": settings.undo_window_minutes,
    }
    if context["used"] and undo:
        context["undo_url"] = _valid_undo(undo, draft, session, settings)
    return HTMLResponse(_TEMPLATES.get_template("review.html").render(**context))


@router.post("/p/{token}")
async def run_action(
    token: str,
    request: Request,
    session: DbSession,
    settings: ReviewSettings,
) -> Response:
    """Execute the action behind the token: the only mutating path (§11.5)."""
    payload, row, error = _resolve(token, session, settings)
    if error is not None:
        # No audit either: an unusable link is not a decision (plan §10.3).
        return _error_page(error)
    if row.used_at is not None:
        return _page(
            "<p>Este link ya fue usado y no se puede repetir.</p>",
            status_code=409,
        )

    draft, comment, _video = _load_rows(session, payload.draft_id)
    # Parsed by hand: keeps the request body dependency-free (decision
    # 2026-12-23) — form parsing would pull in python-multipart.
    fields = parse_qs((await request.body()).decode("utf-8", errors="replace"))
    text = fields.get("text", [""])[0]

    try:
        result = execute_action(
            session,
            draft=draft,
            comment=comment,
            action=payload.action,
            settings=settings,
            actor="link",
            consume=row,
            text=text,
        )
    except ActionError as exc:
        return _page(f"<p>{exc.reason}</p>", status_code=exc.status_code)

    if payload.action is Action.PUBLISH:
        return RedirectResponse(f"/p/{token}?undo={result.undo_token}", status_code=303)
    return RedirectResponse(f"/p/{token}", status_code=303)


def _resolve(
    raw: str, session: Session, settings: Settings
) -> tuple[tokens.ActionToken | None, ApprovalToken | None, str | None]:
    """Verify the link end to end; the third element is the error kind."""
    try:
        payload = tokens.verify_action(raw, secret=settings.hmac_secret, now=utcnow())
    except tokens.TokenError as exc:
        kind = "expired" if "expired" in str(exc) else "invalid"
        return None, None, kind

    row = session.scalar(
        select(ApprovalToken).where(ApprovalToken.token_hash == tokens.hash_token(raw))
    )
    if row is None:
        # Correctly signed but never issued: nothing to act on (§11.1).
        return None, None, "invalid"
    if (row.draft_id, row.channel_id, row.action) != (
        payload.draft_id,
        payload.channel_id,
        payload.action,
    ):
        # The signature covers the binding: a token cannot be re-pointed at
        # another draft or action even with database access (§11.1).
        return None, None, "invalid"
    return payload, row, None


def _load_rows(session: Session, draft_id: int) -> tuple[Draft, Comment, Video | None]:
    draft = session.get(Draft, draft_id)
    if draft is None:
        raise HTTPException(status_code=404, detail="draft not found")
    comment = session.scalar(select(Comment).where(Comment.comment_id == draft.comment_id))
    if comment is None:
        raise HTTPException(status_code=404, detail="comment not found")
    video = session.scalar(select(Video).where(Video.video_id == comment.video_id))
    return draft, comment, video


def _video_title(video: Video | None, video_id: str) -> str:
    if video is None or not video.title:
        return f"video {video_id}"
    return video.title


def _valid_undo(raw: str, draft: Draft, session: Session, settings: Settings) -> str:
    """The undo link to embed in the result page, or "" if unusable."""
    try:
        payload = tokens.verify_action(raw, secret=settings.hmac_secret, now=utcnow())
    except tokens.TokenError:
        return ""
    if payload.action is not Action.UNDO or payload.draft_id != draft.id:
        return ""
    row = session.scalar(
        select(ApprovalToken).where(ApprovalToken.token_hash == tokens.hash_token(raw))
    )
    return raw if row is not None and row.used_at is None else ""


def _error_page(kind: str) -> Response:
    if kind == "expired":
        return _page(
            "<p>Este link está expirado y ya no es válido.</p>", status_code=410
        )
    return _page("<p>Este link es inválido.</p>", status_code=404)


def _page(body: str, status_code: int = 200) -> Response:
    html = (
        "<!doctype html><html lang=\"es\"><head><meta charset=\"utf-8\">"
        "<title>Revisar comentario</title></head>"
        "<body style=\"font-family: sans-serif; max-width: 600px; margin: 0 auto;\">"
        f"{body}</body></html>"
    )
    return HTMLResponse(
        html,
        status_code=status_code,
        # Also set by the app-wide middleware; kept here so a response that
        # ever bypasses it still carries the header (§11.5).
        headers={"referrer-policy": "no-referrer"},
    )
