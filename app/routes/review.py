"""Action links: GET shows, POST executes (plan §10.2–§10.3, §11.5).

The invariant of §11.5 drives the whole module: a ``GET`` over ``/p/{token}``
only renders state (a confirmation form for a fresh link, the outcome for a
used one) and never writes a single row — so a mail or security scanner that
opens every link in the inbox cannot approve, resolve or consume anything.

A ``POST`` is the only mutation path. It re-verifies the token (signature,
structure, expiry, database hash, binding), re-checks the comment state
before consuming anything, and records the decision. In Phase 3 the publish
action only *records* the approval (option A, decision 2026-12-23): the real
``comments.insert`` lands in Phase 4 behind the same interface.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated, Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from jinja2 import Environment, PackageLoader, select_autoescape
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import tokens
from app.clock import utcnow
from app.config import Settings, get_settings
from app.db import get_db
from app.enums import Action, CommentStatus
from app.models import ApprovalToken, AuditLog, Comment, Decision, Draft, Video
from app.style import EditError, record_edit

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

    if payload.action is Action.EDIT and not text.strip():
        # Validation before any write: a blank edit changes nothing at all,
        # not even the token (the action never happened).
        return _page("<p>El texto no puede estar vacío.</p>", status_code=422)

    reason = _state_error(payload.action, draft, comment, session)
    if reason is not None:
        # Re-check the state right before consuming: the comment may have
        # been resolved from another email between the two requests (§11.5).
        session.add(
            AuditLog(
                channel_id=draft.channel_id,
                actor="link",
                action="action_rejected",
                entity="draft",
                entity_id=str(draft.id),
                meta={"action": payload.action, "reason": reason},
            )
        )
        session.commit()
        return _page(f"<p>Acción no permitida: {reason}.</p>", status_code=409)

    now = utcnow()
    row.used_at = now
    try:
        if payload.action is Action.EDIT:
            # Commits the edit itself (style feedback loop, plan §8.4).
            record_edit(session, draft, text)
    except EditError as exc:
        session.rollback()
        return _page(f"<p>Edición no válida: {exc}.</p>", status_code=422)

    session.add(
        Decision(
            draft_id=draft.id,
            channel_id=draft.channel_id,
            action=payload.action,
            decided_at=now,
        )
    )
    if payload.action is Action.PUBLISH:
        # Option A (2026-12-23): the approval is recorded; Phase 4 plugs in
        # the real YouTube publish behind the same decision.
        session.add(
            AuditLog(
                channel_id=draft.channel_id,
                actor="link",
                action="publish",
                entity="draft",
                entity_id=str(draft.id),
                meta={"comment_id": draft.comment_id},
            )
        )
        undo_url = _mint_undo(session, draft=draft, settings=settings, now=now)
        session.commit()
        return RedirectResponse(f"/p/{token}?undo={undo_url}", status_code=303)

    if payload.action is Action.RESOLVE:
        comment.status = CommentStatus.RESOLVED
    elif payload.action is Action.REJECT:
        comment.status = CommentStatus.REJECTED
    if payload.action in (Action.RESOLVE, Action.REJECT, Action.UNDO):
        # publish has its own audit above and edit is audited by record_edit.
        session.add(
            AuditLog(
                channel_id=draft.channel_id,
                actor="link",
                action=payload.action,
                entity="draft",
                entity_id=str(draft.id),
                meta={"comment_id": draft.comment_id},
            )
        )
    session.commit()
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


def _state_error(
    action: Action, draft: Draft, comment: Comment, session: Session
) -> str | None:
    """Why ``action`` cannot run right now, or ``None`` when it can."""
    if action is Action.UNDO:
        if _approval_is_open(session, draft.id):
            return None
        return "no hay una aprobación abierta para deshacer"
    if comment.status is not CommentStatus.DRAFTED:
        # Re-verifying at execution time: the state may have changed since
        # the email was sent (§11.5, plan §10.3).
        return "el comentario ya no está en estado borrador"
    if action is Action.PUBLISH and _approval_is_open(session, draft.id):
        return "ya hay una aprobación abierta para este borrador"
    return None


def _approval_is_open(session: Session, draft_id: int) -> bool:
    """True when the latest publish decision has not been undone."""
    latest = session.scalar(
        select(Decision)
        .where(
            Decision.draft_id == draft_id,
            Decision.action.in_([Action.PUBLISH, Action.UNDO]),
        )
        .order_by(Decision.id.desc())
        .limit(1)
    )
    return latest is not None and latest.action is Action.PUBLISH


def _mint_undo(
    session: Session, *, draft: Draft, settings: Settings, now: datetime
) -> str:
    """Sign the undo link that the publish result page will offer (§10.3).

    Only the hash reaches the database: the usable link exists solely in the
    redirect the human just asked for.
    """
    ttl = timedelta(minutes=settings.undo_window_minutes)
    raw = tokens.sign_action(
        draft_id=draft.id,
        action=Action.UNDO,
        channel_id=draft.channel_id,
        secret=settings.hmac_secret,
        now=now,
        ttl=ttl,
    )
    session.add(
        ApprovalToken(
            draft_id=draft.id,
            channel_id=draft.channel_id,
            action=Action.UNDO,
            token_hash=tokens.hash_token(raw),
            expires_at=now + ttl,
            created_at=now,
        )
    )
    return raw


def _valid_undo(
    raw: str, draft: Draft, session: Session, settings: Settings
) -> str:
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
