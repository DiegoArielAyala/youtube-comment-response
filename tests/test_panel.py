"""Phase 3.3 — admin panel: login, session, CSRF and rate limit (plan §10.4, §11.1, §11.5).

Everything runs against a local SQLite database through ``TestClient``; no
network, no real credentials. Three invariants are asserted directly:

- without a valid session nothing is reachable (§11.1);
- no ``GET`` on the panel mutates anything — including the action URLs
  themselves, which answer 405 (§11.5);
- every mutating ``POST`` carries a valid CSRF token bound to the session.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import auth
from app.clock import utcnow
from app.config import Settings
from app.db import get_db
from app.enums import CommentStatus, DraftCategory, DraftLength
from app.main import app
from app.models import AuditLog, Channel, Comment, Decision, Draft, Video
from app.routes.review import settings_dependency

CHANNEL_ID = "UC_PANEL"
SECRET = "hmac-secret-for-panel-tests"
SESSION_SECRET = "session-secret-for-panel-tests"
PASSWORD = "correct horse battery staple"
COOKIE = "panel_session"

# Hashed once at import: argon2 is deliberately slow, no need to pay per test.
_HASH = PasswordHasher(time_cost=1, memory_cost=8192).hash(PASSWORD)


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "hmac_secret": SECRET,
        "session_secret": SESSION_SECRET,
        "base_url": "http://127.0.0.1:8000",
        "youtube_channel_id": CHANNEL_ID,
        "undo_window_minutes": 5,
        "admin_password_hash": _HASH,
        "login_max_attempts": 3,
        "login_lockout_minutes": 15,
        "session_ttl_hours": 12,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _clean_rate_limit() -> None:
    auth.reset_rate_limit()
    yield
    auth.reset_rate_limit()


@pytest.fixture()
def settings() -> Settings:
    return make_settings()


@pytest.fixture()
def channel(db_session: Session) -> Channel:
    row = Channel(channel_id=CHANNEL_ID, title="Canal de pruebas")
    db_session.add(row)
    db_session.flush()
    db_session.add(Video(video_id="vid-1", channel_id=CHANNEL_ID, title="Gran video"))
    db_session.commit()
    return row


@pytest.fixture()
def api(client: TestClient, db_session: Session, settings: Settings) -> TestClient:
    def override_get_db() -> object:
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[settings_dependency] = lambda: settings
    yield client
    app.dependency_overrides.clear()


def add_draft(
    db: Session,
    *,
    comment_id: str = "c-1",
    author: str = "Fan Uno",
    draft_text: str = "gracias!",
    status: CommentStatus = CommentStatus.DRAFTED,
) -> Draft:
    db.add(
        Comment(
            comment_id=comment_id,
            thread_id=f"t-{comment_id}",
            parent_id=None,
            depth=0,
            video_id="vid-1",
            channel_id=CHANNEL_ID,
            author_channel_id="UC_FAN",
            author_name=author,
            text="qué buen video",
            published_at=utcnow(),
            status=status,
        )
    )
    db.commit()
    draft = Draft(
        comment_id=comment_id,
        channel_id=CHANNEL_ID,
        model="gemini-3.5-flash",
        prompt_version="v1",
        text_original=draft_text,
        category=DraftCategory.QUESTION,
        length=DraftLength.SHORT,
        confidence=0.87,
    )
    db.add(draft)
    db.commit()
    return draft


def login(api: TestClient, password: str = PASSWORD) -> Response:
    return api.post(
        "/panel/login", data={"password": password}, follow_redirects=False
    )


def csrf(api: TestClient, settings: Settings) -> str:
    return auth.csrf_for(api.cookies.get(COOKIE, ""), settings)


def snapshot(db: Session) -> tuple[object, ...]:
    return (
        db.scalar(select(func.count()).select_from(Decision)),
        db.scalar(select(func.count()).select_from(AuditLog)),
        [(row.comment_id, row.status) for row in db.scalars(select(Comment))],
        [(row.id, row.text_edited) for row in db.scalars(select(Draft))],
    )


def decisions(db: Session) -> list[Decision]:
    return list(db.scalars(select(Decision).order_by(Decision.id)).all())


# --- Login y sesión (§11.1) -------------------------------------------------


def test_panel_redirects_to_login_without_a_session(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    add_draft(db_session)

    response = api.get("/panel", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/panel/login"
    page = api.get("/panel/login")
    assert page.status_code == 200
    assert "<form" in page.text


def test_login_with_the_right_password_grants_access(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    response = login(api)

    assert response.status_code == 303
    assert response.headers["location"] == "/panel"
    cookie_header = response.headers.get("set-cookie", "")
    assert COOKIE in cookie_header
    assert "HttpOnly" in cookie_header
    assert "SameSite" in cookie_header
    assert api.get("/panel").status_code == 200


def test_wrong_password_is_rejected_without_a_cookie(
    api: TestClient, settings: Settings
) -> None:
    response = login(api, password="nope")

    assert response.status_code == 401
    assert COOKIE not in api.cookies
    assert api.get("/panel", follow_redirects=False).status_code == 303


def test_repeated_failures_lock_the_login_out(
    api: TestClient, settings: Settings
) -> None:
    for _ in range(settings.login_max_attempts):
        assert login(api, password="nope").status_code == 401

    # lockout answers 429 even with the correct password (plan §11.1)
    assert login(api).status_code == 429
    assert COOKIE not in api.cookies


def test_a_successful_login_clears_the_failure_counter(
    api: TestClient, settings: Settings
) -> None:
    assert login(api, password="nope").status_code == 401

    assert login(api).status_code == 303
    # counter reset: a new wrong attempt starts over instead of locking out
    assert login(api, password="nope").status_code == 401


def test_login_without_a_configured_hash_fails_closed(
    api: TestClient, settings: Settings
) -> None:
    app.dependency_overrides[settings_dependency] = lambda: make_settings(
        admin_password_hash=""
    )

    assert login(api).status_code == 401
    assert COOKIE not in api.cookies


def test_an_expired_session_falls_back_to_the_login_page(
    api: TestClient, settings: Settings
) -> None:
    stale = auth.issue_session(
        settings, now=utcnow() - timedelta(hours=settings.session_ttl_hours + 1)
    )
    api.cookies.set(COOKIE, stale)

    response = api.get("/panel", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/panel/login"


def test_logout_clears_the_cookie(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    add_draft(db_session)
    login(api)

    response = api.post("/panel/logout", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/panel/login"
    assert api.get("/panel", follow_redirects=False).status_code == 303


# --- Vistas: solo muestran (§11.5) ------------------------------------------


def test_panel_lists_pending_drafts_only(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    add_draft(db_session, comment_id="c-1", author="Fan Pendiente")
    add_draft(
        db_session,
        comment_id="c-2",
        author="Fan Resuelto",
        status=CommentStatus.RESOLVED,
    )
    login(api)

    page = api.get("/panel")

    assert page.status_code == 200
    assert "Fan Pendiente" in page.text
    assert "Fan Resuelto" not in page.text  # resolved comments leave the queue


def test_draft_detail_shows_comment_draft_and_history(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session, author="Fan Detalle")
    login(api)

    page = api.get(f"/panel/drafts/{draft.id}")

    assert page.status_code == 200
    assert "Fan Detalle" in page.text
    assert "qué buen video" in page.text
    assert "gracias!" in page.text
    assert "Historial" in page.text


def test_unknown_draft_is_a_404(api: TestClient, channel: Channel) -> None:
    login(api)

    assert api.get("/panel/drafts/999").status_code == 404


def test_no_panel_get_ever_mutates(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    """Simulates a browser/scanner sweeping every GET of the panel (§11.5)."""
    draft = add_draft(db_session)
    login(api)
    before = snapshot(db_session)

    for url in (
        "/panel",
        "/panel/login",
        f"/panel/drafts/{draft.id}",
        f"/panel/drafts/{draft.id}/publish",  # must answer 405, not publish
        f"/panel/drafts/{draft.id}/resolve",
        f"/panel/drafts/{draft.id}/reject",
        f"/panel/drafts/{draft.id}/undo",
        f"/panel/drafts/{draft.id}/edit",
        "/panel/style",  # 3.3b: style editor views and action URLs
        "/panel/style/edit",
        "/panel/style/revert",
        "/panel/style/refresh",
        "/panel/style/force-refresh",
    ):
        response = api.get(url, follow_redirects=False)
        assert response.status_code in (200, 405)

    assert snapshot(db_session) == before
    assert decisions(db_session) == []


# --- Acciones: POST + CSRF + sesión ------------------------------------------


def test_action_without_a_session_is_forbidden(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    before = snapshot(db_session)

    response = api.post(
        f"/panel/drafts/{draft.id}/publish",
        data={"csrf": "whatever"},
        follow_redirects=False,
    )

    assert response.status_code == 403
    assert snapshot(db_session) == before


def test_action_without_a_csrf_token_is_forbidden(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    login(api)
    before = snapshot(db_session)

    response = api.post(f"/panel/drafts/{draft.id}/publish", follow_redirects=False)

    assert response.status_code == 403
    assert snapshot(db_session) == before
    assert decisions(db_session) == []


def test_action_with_a_foreign_csrf_token_is_forbidden(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    draft = add_draft(db_session)
    login(api)
    before = snapshot(db_session)

    response = api.post(
        f"/panel/drafts/{draft.id}/publish",
        data={"csrf": auth.csrf_for("someone-elses-session", settings)},
        follow_redirects=False,
    )

    assert response.status_code == 403
    assert snapshot(db_session) == before


def test_publish_records_the_approval_without_touching_youtube(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    draft = add_draft(db_session)
    login(api)

    response = api.post(
        f"/panel/drafts/{draft.id}/publish",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/panel/drafts/{draft.id}"
    assert [row.action for row in decisions(db_session)] == ["publish"]
    # option A: the comment stays drafted until Phase 4
    comment = db_session.scalar(select(Comment))
    assert comment is not None and comment.status is CommentStatus.DRAFTED
    audit = db_session.scalar(select(AuditLog))
    assert audit is not None and audit.action == "publish" and audit.actor == "panel"


def test_double_publish_is_blocked_while_the_approval_is_open(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    draft = add_draft(db_session)
    login(api)
    api.post(
        f"/panel/drafts/{draft.id}/publish",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    response = api.post(
        f"/panel/drafts/{draft.id}/publish",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    assert response.status_code == 409
    assert "no permitida" in response.text
    assert [row.action for row in decisions(db_session)] == ["publish"]


def test_resolve_marks_the_comment_resolved(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    draft = add_draft(db_session)
    login(api)

    response = api.post(
        f"/panel/drafts/{draft.id}/resolve",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    assert response.status_code == 303
    comment = db_session.scalar(select(Comment))
    assert comment is not None and comment.status is CommentStatus.RESOLVED
    assert [row.action for row in decisions(db_session)] == ["resolve"]


def test_reject_marks_the_comment_rejected(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    draft = add_draft(db_session)
    login(api)

    response = api.post(
        f"/panel/drafts/{draft.id}/reject",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    assert response.status_code == 303
    comment = db_session.scalar(select(Comment))
    assert comment is not None and comment.status is CommentStatus.REJECTED
    assert [row.action for row in decisions(db_session)] == ["reject"]


def test_undo_retracts_an_open_approval_and_allows_a_new_one(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    draft = add_draft(db_session)
    login(api)
    api.post(
        f"/panel/drafts/{draft.id}/publish",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    undone = api.post(
        f"/panel/drafts/{draft.id}/undo",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    assert undone.status_code == 303
    assert [row.action for row in decisions(db_session)] == ["publish", "undo"]
    retry = api.post(
        f"/panel/drafts/{draft.id}/publish",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )
    assert retry.status_code == 303
    assert [row.action for row in decisions(db_session)] == [
        "publish",
        "undo",
        "publish",
    ]


def test_undo_without_an_open_approval_is_rejected(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    draft = add_draft(db_session)
    login(api)

    response = api.post(
        f"/panel/drafts/{draft.id}/undo",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    assert response.status_code == 409
    assert decisions(db_session) == []


def test_edit_saves_the_diff_and_records_the_decision(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    draft = add_draft(db_session)
    login(api)

    response = api.post(
        f"/panel/drafts/{draft.id}/edit",
        data={"csrf": csrf(api, settings), "text": "versión corregida"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    db_session.refresh(draft)
    assert draft.text_edited == "versión corregida"
    assert draft.text_original == "gracias!"
    assert [row.action for row in decisions(db_session)] == ["edit"]


def test_edit_with_blank_text_changes_nothing(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    draft = add_draft(db_session)
    login(api)
    before = snapshot(db_session)

    response = api.post(
        f"/panel/drafts/{draft.id}/edit",
        data={"csrf": csrf(api, settings), "text": "   "},
        follow_redirects=False,
    )

    assert response.status_code == 422
    db_session.refresh(draft)
    assert draft.text_edited is None
    assert decisions(db_session) == []
    assert snapshot(db_session) == before


def test_state_recheck_blocks_a_resolved_comment(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    draft = add_draft(db_session, status=CommentStatus.RESOLVED)
    login(api)
    before = snapshot(db_session)

    response = api.post(
        f"/panel/drafts/{draft.id}/publish",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    assert response.status_code == 409
    assert "no permitida" in response.text
    assert decisions(db_session) == []
    # decisions and statuses untouched; only the rejection audit is new
    assert snapshot(db_session)[0] == before[0]
    assert snapshot(db_session)[2] == before[2]
    audits = list(db_session.scalars(select(AuditLog).order_by(AuditLog.id)))
    assert audits[-1].action == "action_rejected"


def test_the_session_secret_never_leaks_into_a_page(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    draft = add_draft(db_session)
    login(api)

    page = api.get(f"/panel/drafts/{draft.id}")
    error = api.post(f"/panel/drafts/{draft.id}/publish")  # no csrf → 403

    assert SESSION_SECRET not in page.text
    assert SESSION_SECRET not in error.text
    assert settings.session_secret not in page.text
