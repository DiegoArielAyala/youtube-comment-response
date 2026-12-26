"""Admin panel: login, list, detail and actions (plan §10.4, §11.1, §11.5).

Access is gated by an HMAC session cookie (``app.auth``) plus a CSRF token
derived from it, and every mutating route is a ``POST`` that lands in the
shared state machine (``app.actions``) — the same one the email links use.
The ``GET`` routes only render: the action URLs themselves answer 405, so
no scanner or stray prefetch can approve anything from here either (§11.5).
"""

from __future__ import annotations

import json
from typing import Annotated
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from jinja2 import Environment, PackageLoader, select_autoescape
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import auth
from app.actions import ActionError, execute_action
from app.ai import AIClient, AiError, GeminiGenerator, GeneratorError
from app.clock import utcnow
from app.config import Settings
from app.db import get_db
from app.enums import Action, CommentStatus
from app.models import Comment, Decision, Draft, StyleProfile, Video
from app.routes.review import settings_dependency
from app.style import (
    MissingActiveProfile,
    NoPreviousProfile,
    ProfileEditError,
    ProfileUnchangedError,
    StyleError,
    recalculate_profile,
    revert_profile,
    save_manual_profile,
)

router = APIRouter()

_TEMPLATES = Environment(
    loader=PackageLoader("app", "templates"),
    # The panel renders untrusted comment/author text: escape it (§11.3).
    autoescape=select_autoescape(),
)


DbSession = Annotated[Session, Depends(get_db)]
PanelSettings = Annotated[Settings, Depends(settings_dependency)]


async def require_session(request: Request, settings: PanelSettings) -> str:
    """The session cookie, or ``LoginRequired`` (handled in ``app.main``)."""
    token = request.cookies.get(auth.COOKIE_NAME, "")
    if not token or not auth.verify_session(token, settings=settings):
        raise auth.LoginRequired()
    return token


PanelSession = Annotated[str, Depends(require_session)]


def login_required_handler(request: Request, _exc: auth.LoginRequired) -> Response:
    """GET falls back to the login form; a mutating POST is just forbidden."""
    if request.method == "GET":
        return RedirectResponse("/panel/login", status_code=303)
    return _page("<p>Sesión requerida.</p>", status_code=403)


# --- Login / logout ----------------------------------------------------------


@router.get("/panel/login")
def login_page() -> Response:
    return HTMLResponse(_TEMPLATES.get_template("panel_login.html").render())


@router.post("/panel/login")
async def login(request: Request, settings: PanelSettings) -> Response:
    ip = request.client.host if request.client else "unknown"
    now = utcnow()
    if not auth.login_allowed(ip, settings, now=now):
        return _page("<p>Demasiados intentos. Espera un poco.</p>", status_code=429)
    fields = await _fields_of(request)
    password = fields.get("password", [""])[0]
    if not auth.verify_password(settings.admin_password_hash, password):
        auth.register_failure(ip, settings, now=now)
        return _page("<p>Contraseña incorrecta.</p>", status_code=401)
    auth.clear_failures(ip)
    response = RedirectResponse("/panel", status_code=303)
    response.set_cookie(
        auth.COOKIE_NAME,
        auth.issue_session(settings, now=now),
        max_age=settings.session_ttl_hours * 3600,
        httponly=True,  # §11.1: JS can never read the session
        samesite="lax",
        # dev runs plain http://127.0.0.1; Tailscale Serve (3.4) is https.
        secure=settings.base_url.startswith("https"),
    )
    return response


@router.post("/panel/logout")
def logout() -> Response:
    response = RedirectResponse("/panel/login", status_code=303)
    response.delete_cookie(auth.COOKIE_NAME)
    return response


# --- Views (GET only shows, §11.5) ------------------------------------------


@router.get("/panel")
def panel_home(token: PanelSession, session: DbSession, settings: PanelSettings) -> Response:
    rows = session.execute(
        select(Draft, Comment, Video)
        .join(Comment, Comment.comment_id == Draft.comment_id)
        .outerjoin(Video, Video.video_id == Comment.video_id)
        .where(Comment.status == CommentStatus.DRAFTED)
        .order_by(Draft.created_at.desc(), Draft.id.desc())
    ).all()
    drafts = [
        {
            "draft": draft,
            "comment": comment,
            "video_title": video.title if video is not None and video.title else comment.video_id,
        }
        for draft, comment, video in rows
    ]
    return HTMLResponse(
        _TEMPLATES.get_template("panel.html").render(drafts=drafts)
    )


@router.get("/panel/drafts/{draft_id}")
def draft_detail(
    draft_id: int,
    token: PanelSession,
    session: DbSession,
    settings: PanelSettings,
) -> Response:
    draft, comment, video = _load(session, draft_id)
    history = list(
        session.scalars(
            select(Decision)
            .where(Decision.draft_id == draft.id)
            .order_by(Decision.id.desc())
        ).all()
    )
    return HTMLResponse(
        _TEMPLATES.get_template("panel_draft.html").render(
            draft=draft,
            comment=comment,
            video_title=video.title if video is not None and video.title else comment.video_id,
            history=history,
            csrf=auth.csrf_for(token, settings),
            undo_minutes=settings.undo_window_minutes,
        )
    )


# --- Perfil de estilo (3.3b; plan §10.4, §8.4) --------------------------------


def style_ai_client(settings: PanelSettings) -> AIClient:
    """Budgeted Gemini client for the recalculate buttons (plan §13).

    Built per request so tests can swap the backend without touching the
    wrapper: every panel call still goes through the ``AIClient`` caps.
    """
    return AIClient(settings, GeminiGenerator.from_settings(settings))


StyleAiClient = Annotated[AIClient, Depends(style_ai_client)]

# Whitelisted flash messages for ``?notice=``: the query is never echoed
# back into the page (plan §11.1).
_STYLE_NOTICES: dict[str, str] = {
    "saved": "Perfil guardado: se creó una versión nueva con tu edición.",
    "recalculated": "Perfil recalculado con IA: la versión nueva quedó activa.",
    "no_edits": (
        "Sin ediciones nuevas desde la última versión: no se gastó ninguna llamada."
    ),
    "reverted": "Se reactivó la versión anterior del perfil.",
}

# Spanish labels for the profile fields shown to the human (plan §6 schema).
PROFILE_LABELS: dict[str, str] = {
    "languages": "Idiomas",
    "tone": "Tono",
    "formality": "Formalidad y cercanía",
    "humor": "Humor",
    "length_distribution": "Distribución de longitud",
    "greetings": "Saludos",
    "sign_offs": "Despedidas",
    "fillers": "Muletillas",
    "punctuation": "Puntuación",
    "emoji_palette": "Paleta de emojis",
    "emoji_frequency": "Frecuencia de emojis",
    "does": "Hace siempre",
    "avoids": "Evita siempre",
    "spam_policy": "Política ante spam",
    "emoji_only_policy": "Política emoji-only",
    "examples": "Ejemplos representativos",
}


def _display(value: object) -> str:
    """One-line rendering of a profile value (mirrored by the preview JS)."""
    if isinstance(value, list):
        return " · ".join(_display(item) for item in value)
    if isinstance(value, dict):
        return ", ".join(f"{key}: {_display(item)}" for key, item in value.items())
    return str(value)


def _profile_rows(profile_json: dict[str, object]) -> list[tuple[str, str]]:
    return [
        (PROFILE_LABELS.get(key, key), _display(value))
        for key, value in profile_json.items()
    ]


@router.get("/panel/style")
def style_page(
    request: Request,
    token: PanelSession,
    session: DbSession,
    settings: PanelSettings,
) -> Response:
    """Read-only view of the active profile, its history and the editor."""
    channel_id = settings.youtube_channel_id
    active = session.scalar(
        select(StyleProfile).where(
            StyleProfile.channel_id == channel_id,
            StyleProfile.active.is_(True),
        )
    )
    history = list(
        session.scalars(
            select(StyleProfile)
            .where(StyleProfile.channel_id == channel_id)
            .order_by(StyleProfile.version.desc())
        ).all()
    )
    notice = _STYLE_NOTICES.get(request.query_params.get("notice", ""), "")
    pretty, rows = "", []
    if active is not None:
        pretty = json.dumps(active.profile_json, ensure_ascii=False, indent=2)
        rows = _profile_rows(active.profile_json)
    has_previous = active is not None and any(
        row.version < active.version for row in history
    )
    return HTMLResponse(
        _TEMPLATES.get_template("panel_style.html").render(
            active=active,
            history=history,
            rows=rows,
            pretty=pretty,
            has_previous=has_previous,
            notice=notice,
            csrf=auth.csrf_for(token, settings),
        )
    )


@router.post("/panel/style/edit")
async def style_edit(
    request: Request,
    token: PanelSession,
    session: DbSession,
    settings: PanelSettings,
) -> Response:
    fields = await _fields_of(request)
    denied = _csrf_denied(fields, token, settings)
    if denied is not None:
        return denied
    try:
        save_manual_profile(
            session,
            fields.get("profile", [""])[0],
            channel_id=settings.youtube_channel_id,
            actor="panel",
        )
    except (MissingActiveProfile, ProfileUnchangedError) as exc:
        return _page(f"<p>{exc}</p>", status_code=409)
    except ProfileEditError as exc:
        return _page(f"<p>{exc}</p>", status_code=422)
    return RedirectResponse("/panel/style?notice=saved", status_code=303)


@router.post("/panel/style/revert")
async def style_revert(
    request: Request,
    token: PanelSession,
    session: DbSession,
    settings: PanelSettings,
) -> Response:
    fields = await _fields_of(request)
    denied = _csrf_denied(fields, token, settings)
    if denied is not None:
        return denied
    try:
        revert_profile(
            session, channel_id=settings.youtube_channel_id, actor="panel"
        )
    except (MissingActiveProfile, NoPreviousProfile) as exc:
        return _page(f"<p>{exc}</p>", status_code=409)
    return RedirectResponse("/panel/style?notice=reverted", status_code=303)


@router.post("/panel/style/refresh")
async def style_refresh(
    request: Request,
    token: PanelSession,
    session: DbSession,
    settings: PanelSettings,
    client: StyleAiClient,
) -> Response:
    fields = await _fields_of(request)
    denied = _csrf_denied(fields, token, settings)
    if denied is not None:
        return denied
    return _recalculate(session, settings, client, forced=False)


@router.post("/panel/style/force-refresh")
async def style_force_refresh(
    request: Request,
    token: PanelSession,
    session: DbSession,
    settings: PanelSettings,
    client: StyleAiClient,
) -> Response:
    fields = await _fields_of(request)
    denied = _csrf_denied(fields, token, settings)
    if denied is not None:
        return denied
    return _recalculate(session, settings, client, forced=True)


def _recalculate(
    session: Session,
    settings: Settings,
    client: AIClient,
    *,
    forced: bool,
) -> Response:
    try:
        profile = recalculate_profile(
            session,
            settings,
            client,
            channel_id=settings.youtube_channel_id,
            forced=forced,
            actor="panel",
        )
    except MissingActiveProfile as exc:
        return _page(f"<p>{exc}</p>", status_code=409)
    except AiError as exc:
        # Wrapper messages are ours and the caps already refused the spend.
        return _page(
            f"<p>No se pudo recalcular el perfil: {exc}</p>", status_code=503
        )
    except GeneratorError:
        # Upstream text can carry request details: never echo it (plan §11.1).
        return _page(
            "<p>Gemini no respondió. Intentá de nuevo más tarde.</p>",
            status_code=502,
        )
    except StyleError as exc:
        return _page(f"<p>{exc}</p>", status_code=422)
    if profile is None:
        return RedirectResponse("/panel/style?notice=no_edits", status_code=303)
    return RedirectResponse("/panel/style?notice=recalculated", status_code=303)


def _csrf_denied(
    fields: dict[str, list[str]], token: str, settings: Settings
) -> Response | None:
    """403 when the session-bound CSRF token is missing or wrong (§11.5)."""
    candidate = fields.get("csrf", [""])[0]
    if not auth.csrf_matches(token, candidate, settings):
        return _page("<p>Token CSRF inválido.</p>", status_code=403)
    return None


async def _fields_of(request: Request) -> dict[str, list[str]]:
    """URL-decoded form body (parsed by hand: no python-multipart, §3.1)."""
    return parse_qs((await request.body()).decode("utf-8", errors="replace"))


# --- Actions (POST + CSRF + session; the only mutating path) -----------------


@router.post("/panel/drafts/{draft_id}/publish")
async def panel_publish(
    draft_id: int, request: Request, token: PanelSession,
    session: DbSession, settings: PanelSettings,
) -> Response:
    return await _run(draft_id, Action.PUBLISH, request, token, session, settings)


@router.post("/panel/drafts/{draft_id}/resolve")
async def panel_resolve(
    draft_id: int, request: Request, token: PanelSession,
    session: DbSession, settings: PanelSettings,
) -> Response:
    return await _run(draft_id, Action.RESOLVE, request, token, session, settings)


@router.post("/panel/drafts/{draft_id}/reject")
async def panel_reject(
    draft_id: int, request: Request, token: PanelSession,
    session: DbSession, settings: PanelSettings,
) -> Response:
    return await _run(draft_id, Action.REJECT, request, token, session, settings)


@router.post("/panel/drafts/{draft_id}/undo")
async def panel_undo(
    draft_id: int, request: Request, token: PanelSession,
    session: DbSession, settings: PanelSettings,
) -> Response:
    return await _run(draft_id, Action.UNDO, request, token, session, settings)


@router.post("/panel/drafts/{draft_id}/edit")
async def panel_edit(
    draft_id: int, request: Request, token: PanelSession,
    session: DbSession, settings: PanelSettings,
) -> Response:
    fields = await _fields_of(request)
    text = fields.get("text", [""])[0]
    return await _run(
        draft_id, Action.EDIT, request, token, session, settings, text=text
    )


async def _run(
    draft_id: int,
    action: Action,
    request: Request,
    token: str,
    session: Session,
    settings: Settings,
    text: str | None = None,
) -> Response:
    # CSRF first: an action URL alone must never be enough (plan §11.5).
    fields = await _fields_of(request)
    denied = _csrf_denied(fields, token, settings)
    if denied is not None:
        return denied

    draft, comment, _video = _load(session, draft_id)
    try:
        execute_action(
            session,
            draft=draft,
            comment=comment,
            action=action,
            settings=settings,
            actor="panel",
            consume=None,
            text=text,
        )
    except ActionError as exc:
        return _page(f"<p>{exc.reason}</p>", status_code=exc.status_code)
    return RedirectResponse(f"/panel/drafts/{draft_id}", status_code=303)


def _load(session: Session, draft_id: int) -> tuple[Draft, Comment, Video | None]:
    draft = session.get(Draft, draft_id)
    if draft is None:
        raise HTTPException(status_code=404, detail="draft not found")
    comment = session.scalar(select(Comment).where(Comment.comment_id == draft.comment_id))
    if comment is None:
        raise HTTPException(status_code=404, detail="comment not found")
    video = session.scalar(select(Video).where(Video.video_id == comment.video_id))
    return draft, comment, video


def _page(body: str, status_code: int = 200) -> Response:
    html = (
        "<!doctype html><html lang=\"es\"><head><meta charset=\"utf-8\">"
        "<title>Panel</title></head>"
        "<body style=\"font-family: sans-serif; max-width: 700px; margin: 0 auto;\">"
        f"{body}</body></html>"
    )
    return HTMLResponse(
        html,
        status_code=status_code,
        # Also set by the app-wide middleware; kept here so a response that
        # ever bypasses it still carries the header (§11.5).
        headers={"referrer-policy": "no-referrer"},
    )
