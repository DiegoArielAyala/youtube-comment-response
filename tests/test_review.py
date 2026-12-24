"""Phase 3.2 — action links: GET shows, POST executes (plan §10.2–§10.3, §11.5).

Every test drives the real FastAPI routes through ``TestClient`` against a
local SQLite database; the SMTP/YouTube/Gemini networks are never touched.
The central invariant (§11.5) is asserted directly: a ``GET`` over any action
link — including one simulated mail-scanner sweep — changes nothing.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import tokens
from app.clock import utcnow
from app.config import Settings
from app.db import get_db
from app.enums import Action, CommentStatus, DraftCategory, DraftLength
from app.main import app
from app.models import (
    ApprovalToken,
    AuditLog,
    Channel,
    Comment,
    Decision,
    Draft,
    Video,
)
from app.routes.review import settings_dependency

CHANNEL_ID = "UC_REVIEW"
SECRET = "hmac-secret-for-review-tests"
BASE_URL = "http://127.0.0.1:8000"


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "hmac_secret": SECRET,
        "base_url": BASE_URL,
        "youtube_channel_id": CHANNEL_ID,
        "undo_window_minutes": 5,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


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
    comment_text: str = "qué buen video",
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
            text=comment_text,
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


def issue(
    db: Session,
    draft: Draft,
    action: Action,
    *,
    ttl: timedelta = timedelta(hours=72),
    age: timedelta = timedelta(0),
) -> str:
    """Mint a signed token and store its hash, exactly like the mailer does."""
    now = utcnow() - age
    raw = tokens.sign_action(
        draft_id=draft.id,
        action=action,
        channel_id=draft.channel_id,
        secret=SECRET,
        now=now,
        ttl=ttl,
    )
    db.add(
        ApprovalToken(
            draft_id=draft.id,
            channel_id=draft.channel_id,
            action=action,
            token_hash=tokens.hash_token(raw),
            expires_at=now + ttl,
            created_at=now,
        )
    )
    db.commit()
    return raw


def snapshot(db: Session) -> tuple[object, ...]:
    """Everything a GET must leave untouched (§11.5: ver ≠ ejecutar)."""
    return (
        db.scalar(select(func.count()).select_from(Decision)),
        db.scalar(select(func.count()).select_from(AuditLog)),
        [(row.comment_id, row.status) for row in db.scalars(select(Comment))],
        [(row.id, row.used_at) for row in db.scalars(select(ApprovalToken))],
        [(row.id, row.text_edited) for row in db.scalars(select(Draft))],
    )


def decisions(db: Session) -> list[Decision]:
    return list(db.scalars(select(Decision).order_by(Decision.id)).all())


def audits(db: Session) -> list[AuditLog]:
    return list(db.scalars(select(AuditLog).order_by(AuditLog.id)).all())


def token_row(db: Session, raw: str) -> ApprovalToken:
    row = db.scalar(
        select(ApprovalToken).where(
            ApprovalToken.token_hash == tokens.hash_token(raw)
        )
    )
    assert row is not None
    return row


# --- GET: solo muestra, nunca muta (§11.5) -----------------------------------


def test_get_renders_the_review_page_and_mutates_nothing(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    raw = issue(db_session, draft, Action.PUBLISH)
    before = snapshot(db_session)

    response = api.get(f"/p/{raw}", follow_redirects=False)

    assert response.status_code == 200
    assert "Fan Uno" in response.text
    assert "Gran video" in response.text
    assert "qué buen video" in response.text
    assert "gracias!" in response.text
    assert "Confirmar" in response.text
    assert response.headers["referrer-policy"] == "no-referrer"
    assert snapshot(db_session) == before  # nothing at all changed


def test_get_on_every_action_link_never_mutates(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    """Simulates a Gmail/Security scanner opening every link in the mail."""
    draft = add_draft(db_session)
    links = [issue(db_session, draft, action) for action in Action]
    before = snapshot(db_session)

    for raw in links:
        response = api.get(f"/p/{raw}", follow_redirects=False)
        assert response.status_code == 200

    assert snapshot(db_session) == before
    assert decisions(db_session) == []


def test_get_rejects_a_tampered_token_with_404(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    raw = issue(db_session, draft, Action.PUBLISH)
    head, sig = raw.split(".")
    tampered = ("A" if head[0] != "A" else "B") + head[1:] + "." + sig
    before = snapshot(db_session)

    response = api.get(f"/p/{tampered}", follow_redirects=False)

    assert response.status_code == 404
    assert "inválido" in response.text
    assert snapshot(db_session) == before


def test_get_rejects_an_unknown_token_with_404(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    # well-formed and correctly signed, but never issued: no row in the DB
    raw = tokens.sign_action(
        draft_id=draft.id,
        action=Action.PUBLISH,
        channel_id=CHANNEL_ID,
        secret=SECRET,
        now=utcnow(),
        ttl=timedelta(hours=72),
    )
    before = snapshot(db_session)

    response = api.get(f"/p/{raw}", follow_redirects=False)

    assert response.status_code == 404
    assert snapshot(db_session) == before


def test_get_reports_an_expired_token_with_410(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    raw = issue(db_session, draft, Action.PUBLISH, ttl=timedelta(seconds=-5))
    before = snapshot(db_session)

    response = api.get(f"/p/{raw}", follow_redirects=False)

    assert response.status_code == 410
    assert "expirado" in response.text
    assert snapshot(db_session) == before


def test_get_on_a_used_token_shows_status_instead_of_a_form(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    raw = issue(db_session, draft, Action.RESOLVE)
    api.post(f"/p/{raw}", follow_redirects=False)  # consume it

    response = api.get(f"/p/{raw}", follow_redirects=False)

    assert response.status_code == 200
    assert "Confirmar" not in response.text  # no form for a used link
    assert "no responder" in response.text.lower()  # shows the outcome instead


def test_get_escapes_untrusted_html(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(
        db_session,
        author="<script>alert('x')</script>",
        comment_text="<b>hola</b>",
    )
    raw = issue(db_session, draft, Action.PUBLISH)

    response = api.get(f"/p/{raw}", follow_redirects=False)

    assert response.status_code == 200
    assert "<script>" not in response.text
    assert "&lt;script&gt;" in response.text
    assert "<b>hola</b>" not in response.text


def test_the_hmac_secret_never_leaks_into_a_response(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    raw = issue(db_session, draft, Action.PUBLISH)

    page = api.get(f"/p/{raw}", follow_redirects=False)
    error = api.get("/p/not-a-token", follow_redirects=False)

    assert SECRET not in page.text
    assert SECRET not in error.text


def test_get_edit_token_shows_a_textarea(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    raw = issue(db_session, draft, Action.EDIT)

    response = api.get(f"/p/{raw}", follow_redirects=False)

    assert response.status_code == 200
    assert "<textarea" in response.text
    assert "gracias!" in response.text


def test_error_pages_carry_the_no_referrer_header(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    response = api.get("/p/definitely.broken", follow_redirects=False)

    assert response.status_code == 404
    assert response.headers["referrer-policy"] == "no-referrer"


# --- POST: la única vía que muta (§11.5) -------------------------------------


def test_post_publish_registers_the_approval_without_touching_youtube(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    raw = issue(db_session, draft, Action.PUBLISH)

    response = api.post(f"/p/{raw}", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["referrer-policy"] == "no-referrer"
    rows = decisions(db_session)
    assert [row.action for row in rows] == [Action.PUBLISH]
    # option A (2026-12-23): Phase 3 records the decision, nothing is
    # published on YouTube and the comment stays in ``drafted``
    comment = db_session.scalar(select(Comment))
    assert comment is not None and comment.status is CommentStatus.DRAFTED
    assert token_row(db_session, raw).used_at is not None
    assert [row.action for row in audits(db_session)] == ["publish"]


def test_publish_result_page_offers_the_undo_form(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    raw = issue(db_session, draft, Action.PUBLISH)

    posted = api.post(f"/p/{raw}", follow_redirects=False)

    location = posted.headers["location"]
    assert location.startswith(f"/p/{raw}?undo=")
    page = api.get(location, follow_redirects=False)
    assert page.status_code == 200
    assert "Deshacer" in page.text
    undo_raw = location.split("?undo=", 1)[1]
    payload = tokens.verify_action(
        undo_raw, secret=SECRET, now=utcnow()
    )
    assert payload.action is Action.UNDO
    assert payload.expires_at <= utcnow() + timedelta(minutes=6)


def test_undo_retracts_the_approval_and_allows_a_new_one(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    first = issue(db_session, draft, Action.PUBLISH)
    posted = api.post(f"/p/{first}", follow_redirects=False)
    undo_raw = posted.headers["location"].split("?undo=", 1)[1]

    undone = api.post(f"/p/{undo_raw}", follow_redirects=False)

    assert undone.status_code == 303
    assert [row.action for row in decisions(db_session)] == [
        Action.PUBLISH,
        Action.UNDO,
    ]
    assert [row.action for row in audits(db_session)] == ["publish", "undo"]
    # retracted: a fresh link may approve again
    second = issue(db_session, draft, Action.PUBLISH)
    retry = api.post(f"/p/{second}", follow_redirects=False)
    assert retry.status_code == 303
    assert [row.action for row in decisions(db_session)] == [
        Action.PUBLISH,
        Action.UNDO,
        Action.PUBLISH,
    ]


def test_double_post_consumes_the_token_exactly_once(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    raw = issue(db_session, draft, Action.RESOLVE)

    first = api.post(f"/p/{raw}", follow_redirects=False)
    second = api.post(f"/p/{raw}", follow_redirects=False)

    assert first.status_code == 303
    assert second.status_code == 409
    assert "ya fue usado" in second.text
    assert [row.action for row in decisions(db_session)] == [Action.RESOLVE]


def test_post_resolve_marks_the_comment_resolved(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    raw = issue(db_session, draft, Action.RESOLVE)

    response = api.post(f"/p/{raw}", follow_redirects=False)

    assert response.status_code == 303
    comment = db_session.scalar(select(Comment))
    assert comment is not None and comment.status is CommentStatus.RESOLVED
    assert token_row(db_session, raw).used_at is not None
    assert [row.action for row in decisions(db_session)] == [Action.RESOLVE]
    assert [row.action for row in audits(db_session)] == ["resolve"]


def test_post_reject_marks_the_comment_rejected(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    raw = issue(db_session, draft, Action.REJECT)

    response = api.post(f"/p/{raw}", follow_redirects=False)

    assert response.status_code == 303
    comment = db_session.scalar(select(Comment))
    assert comment is not None and comment.status is CommentStatus.REJECTED
    assert [row.action for row in decisions(db_session)] == [Action.REJECT]


def test_post_edit_saves_the_diff_and_records_the_decision(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    raw = issue(db_session, draft, Action.EDIT)

    response = api.post(
        f"/p/{raw}", data={"text": "versión corregida"}, follow_redirects=False
    )

    assert response.status_code == 303
    db_session.refresh(draft)
    assert draft.text_edited == "versión corregida"
    assert draft.text_original == "gracias!"  # original is never overwritten
    assert [row.action for row in decisions(db_session)] == [Action.EDIT]
    assert token_row(db_session, raw).used_at is not None


def test_post_edit_with_blank_text_is_rejected_and_keeps_the_token(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    raw = issue(db_session, draft, Action.EDIT)
    before = snapshot(db_session)

    response = api.post(f"/p/{raw}", data={"text": "   "})

    assert response.status_code == 422
    db_session.refresh(draft)
    assert draft.text_edited is None
    assert token_row(db_session, raw).used_at is None  # action never happened
    assert decisions(db_session) == []
    assert snapshot(db_session) == before


def test_publish_is_blocked_while_an_approval_is_already_open(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    api.post(f"/p/{issue(db_session, draft, Action.PUBLISH)}", follow_redirects=False)
    second = issue(db_session, draft, Action.PUBLISH)

    response = api.post(f"/p/{second}", follow_redirects=False)

    assert response.status_code == 409
    assert "no permitida" in response.text
    assert [row.action for row in decisions(db_session)] == [Action.PUBLISH]
    assert token_row(db_session, second).used_at is None  # claim released


def test_state_recheck_blocks_publish_and_keeps_the_token_unused(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session, status=CommentStatus.RESOLVED)
    raw = issue(db_session, draft, Action.PUBLISH)
    before = snapshot(db_session)

    response = api.post(f"/p/{raw}", follow_redirects=False)

    assert response.status_code == 409
    assert "no permitida" in response.text
    assert token_row(db_session, raw).used_at is None
    assert decisions(db_session) == []
    # only the rejection audit may differ from the snapshot
    assert audits(db_session)[-1].action == "action_rejected"
    assert audits(db_session)[-1].meta is not None
    assert audits(db_session)[-1].meta["action"] == "publish"
    # decisions and comment statuses untouched; only the rejection audit is new
    assert snapshot(db_session)[0] == before[0]
    assert snapshot(db_session)[2] == before[2]


def test_post_undo_without_an_open_approval_is_rejected(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    raw = issue(db_session, draft, Action.UNDO)

    response = api.post(f"/p/{raw}", follow_redirects=False)

    assert response.status_code == 409
    assert decisions(db_session) == []
    assert token_row(db_session, raw).used_at is None


def test_post_with_an_expired_token_returns_410(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    raw = issue(db_session, draft, Action.RESOLVE, ttl=timedelta(seconds=-5))
    before = snapshot(db_session)

    response = api.post(f"/p/{raw}", follow_redirects=False)

    assert response.status_code == 410
    assert decisions(db_session) == []
    assert snapshot(db_session) == before


def test_post_with_a_binding_mismatch_returns_404(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    other = add_draft(db_session, comment_id="c-2", author="Fan Dos")
    raw = issue(db_session, other, Action.PUBLISH)
    # forge the binding: the stored row points at another draft
    row = token_row(db_session, raw)
    row.draft_id = draft.id
    db_session.commit()
    before = snapshot(db_session)

    response = api.post(f"/p/{raw}", follow_redirects=False)

    assert response.status_code == 404
    assert decisions(db_session) == []
    assert snapshot(db_session) == before
