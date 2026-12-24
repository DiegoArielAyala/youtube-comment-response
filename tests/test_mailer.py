"""Phase 3.1 — Gmail SMTP: one email per comment (plan §7.3, §10.1–§10.2).

The SMTP dialog is a fake and the database is local: the suite never opens a
network connection (project invariant: tests never call real APIs).
"""

from __future__ import annotations

import re
import smtplib
from datetime import timedelta
from email.message import EmailMessage
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import cli, mailer, tokens
from app.clock import utcnow
from app.config import Settings
from app.enums import Action, CommentStatus, DraftCategory, DraftLength
from app.models import ApprovalToken, AuditLog, Channel, Comment, Draft, Run, Video

CHANNEL_ID = "UC_MAILER"
SECRET = "hmac-secret-for-mailer-tests"
BASE_URL = "http://127.0.0.1:8000"


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "gmail_user": "me@example.test",
        "gmail_app_password": "apppass16chars!!",
        "email_to": "dest@example.test",
        "hmac_secret": SECRET,
        "base_url": BASE_URL,
        "youtube_channel_id": CHANNEL_ID,
    }
    values.update(overrides)
    return Settings(**values)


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


def add_draft(
    db: Session,
    *,
    comment_id: str = "c-1",
    status: CommentStatus = CommentStatus.DRAFTED,
    author: str = "Fan Uno",
    comment_text: str = "qué buen video",
    draft_text: str = "gracias!",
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


def make_email(**overrides: Any) -> mailer.DraftEmail:
    values: dict[str, Any] = {
        "author_name": "Fan Uno",
        "video_title": "Gran video",
        "comment_text": "qué buen video",
        "comment_url": "https://www.youtube.com/watch?v=vid-1&lc=c-1",
        "draft_text": "gracias!",
        "category_label": "Pregunta",
        "language": "es",
        "confidence": 0.87,
        "publish_url": f"{BASE_URL}/p/publish-token",
        "edit_url": f"{BASE_URL}/panel/drafts/3",
        "resolve_url": f"{BASE_URL}/p/resolve-token",
        "undo_minutes": 5,
        "ttl_hours": 72,
    }
    values.update(overrides)
    return mailer.DraftEmail(**values)


class FakeSMTP:
    """Records the SMTP conversation and can fail on demand."""

    def __init__(self, host: str, port: int, *, fail_at: str | None = None) -> None:
        self.host = host
        self.port = port
        self.fail_at = fail_at
        self.started_tls = False
        self.logged_in: tuple[str, str] | None = None
        self.sent: list[EmailMessage] = []

    def __enter__(self) -> FakeSMTP:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def starttls(self) -> None:
        if self.fail_at == "starttls":
            raise smtplib.SMTPException("TLS refused")
        self.started_tls = True

    def login(self, user: str, password: str) -> None:
        if self.fail_at == "login":
            raise smtplib.SMTPException("bad credentials")
        self.logged_in = (user, password)

    def send_message(self, message: EmailMessage) -> None:
        if self.fail_at == "send":
            raise smtplib.SMTPException("mailbox full")
        self.sent.append(message)


class FakeSMTPFactory:
    def __init__(self, *, fail_at: str | None = None) -> None:
        self.fail_at = fail_at
        self.instances: list[FakeSMTP] = []

    def __call__(self, host: str, port: int) -> FakeSMTP:
        smtp = FakeSMTP(host, port, fail_at=self.fail_at)
        self.instances.append(smtp)
        return smtp

    @property
    def sent_messages(self) -> list[EmailMessage]:
        return [message for smtp in self.instances for message in smtp.sent]


def html_of(message: EmailMessage) -> str:
    part = message.get_body(("html",))
    assert part is not None
    return part.get_content()


def text_of(message: EmailMessage) -> str:
    part = message.get_body(("plain",))
    assert part is not None
    return part.get_content()


# --- render_draft_email: plantilla HTML + texto (plan §10.1) -----------------


def test_render_builds_a_multipart_alternative(settings: Settings) -> None:
    message = mailer.render_draft_email(make_email(), settings)

    assert message.is_multipart()
    assert message.get_body(("plain",)) is not None
    assert message.get_body(("html",)) is not None


def test_html_contains_the_full_review_content(settings: Settings) -> None:
    html = html_of(mailer.render_draft_email(make_email(), settings))

    for needle in (
        "Fan Uno",
        "Gran video",
        "qué buen video",
        "gracias!",
        "Pregunta",
        "0.87",
        "lc=c-1",
        "✅ Publicar",
        "✏️ Editar",
        "🚫 No responder",
    ):
        assert needle in html
    assert f'href="{BASE_URL}/p/publish-token"' in html
    assert f'href="{BASE_URL}/p/resolve-token"' in html
    assert f'href="{BASE_URL}/panel/drafts/3"' in html


def test_html_escapes_untrusted_content(settings: Settings) -> None:
    email = make_email(
        author_name="<script>alert('x')</script>",
        comment_text="<b>hola</b>",
        draft_text="<img src=x onerror=1>",
    )

    message = mailer.render_draft_email(email, settings)
    html = html_of(message)

    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "<b>hola</b>" not in html
    assert "<img" not in html
    # the plain-text fallback shows the raw text, as a mail client should
    assert "<b>hola</b>" in text_of(message)


def test_text_fallback_includes_the_action_links(settings: Settings) -> None:
    text = text_of(mailer.render_draft_email(make_email(), settings))

    assert f"{BASE_URL}/p/publish-token" in text
    assert f"{BASE_URL}/p/resolve-token" in text
    assert f"{BASE_URL}/panel/drafts/3" in text
    assert "qué buen video" in text


def test_headers_use_the_configured_sender_and_recipient(settings: Settings) -> None:
    message = mailer.render_draft_email(make_email(), settings)

    assert message["From"] == "me@example.test"
    assert message["To"] == "dest@example.test"
    assert "Fan Uno" in str(message["Subject"])


def test_missing_recipient_falls_back_to_the_sender() -> None:
    settings = make_settings(email_to="")

    message = mailer.render_draft_email(make_email(), settings)

    assert message["To"] == "me@example.test"


# --- Mailer: diálogo SMTP real con factory inyectada --------------------------


def test_send_performs_the_full_smtp_dialog(settings: Settings) -> None:
    factory = FakeSMTPFactory()
    client = mailer.Mailer(settings, smtp_factory=factory)

    client.send(mailer.render_draft_email(make_email(), settings))

    assert len(factory.instances) == 1
    smtp = factory.instances[0]
    assert (smtp.host, smtp.port) == ("smtp.gmail.com", 587)
    assert smtp.started_tls is True
    assert smtp.logged_in == ("me@example.test", "apppass16chars!!")
    assert len(smtp.sent) == 1


def test_send_without_credentials_fails_before_connecting(settings: Settings) -> None:
    factory = FakeSMTPFactory()
    client = mailer.Mailer(
        make_settings(gmail_user="", gmail_app_password=""), smtp_factory=factory
    )
    message = mailer.render_draft_email(make_email(), settings)

    with pytest.raises(mailer.MailError, match="GMAIL"):
        client.send(message)

    assert factory.instances == []


@pytest.mark.parametrize("stage", ["starttls", "login", "send"])
def test_smtp_failures_are_wrapped_as_mail_error(settings: Settings, stage: str) -> None:
    factory = FakeSMTPFactory(fail_at=stage)
    client = mailer.Mailer(settings, smtp_factory=factory)

    with pytest.raises(mailer.MailError, match="SMTP"):
        client.send(mailer.render_draft_email(make_email(), settings))


# --- send_pending_emails: 1 email por comentario (plan §10.1) ----------------


def send(
    db: Session,
    settings: Settings,
    factory: FakeSMTPFactory,
    **kwargs: Any,
) -> mailer.MailStats:
    client = mailer.Mailer(settings, smtp_factory=factory)
    return mailer.send_pending_emails(
        db, settings, channel_id=CHANNEL_ID, mailer=client, **kwargs
    )


def test_sends_one_email_per_pending_draft(
    db_session: Session, settings: Settings, channel: Channel
) -> None:
    first = add_draft(db_session, comment_id="c-1")
    second = add_draft(db_session, comment_id="c-2")
    factory = FakeSMTPFactory()

    stats = send(db_session, settings, factory)

    assert stats.sent == 2
    assert stats.pending == 0
    assert len(factory.sent_messages) == 2
    db_session.refresh(first)
    db_session.refresh(second)
    assert first.emailed_at is not None
    assert second.emailed_at is not None


def test_stores_one_hashed_token_per_action(
    db_session: Session, settings: Settings, channel: Channel
) -> None:
    draft = add_draft(db_session)
    factory = FakeSMTPFactory()

    send(db_session, settings, factory)

    rows = list(db_session.scalars(select(ApprovalToken)).all())
    assert len(rows) == 2  # publish + resolve (plan §10.1 buttons)
    assert {row.action for row in rows} == {Action.PUBLISH, Action.RESOLVE}
    assert all(row.draft_id == draft.id for row in rows)
    assert all(row.used_at is None for row in rows)
    assert all(len(row.token_hash) == 64 for row in rows)
    for row in rows:
        # the DB copy must never be the usable link (plan §10.2)
        assert row.token_hash not in str(factory.sent_messages)
        assert abs((row.expires_at - utcnow()) - timedelta(hours=72)) < timedelta(minutes=1)


def test_a_second_run_sends_nothing_new(
    db_session: Session, settings: Settings, channel: Channel
) -> None:
    add_draft(db_session)
    factory = FakeSMTPFactory()
    send(db_session, settings, factory)

    stats = send(db_session, settings, factory)

    assert stats.sent == 0
    assert len(factory.sent_messages) == 1  # still exactly one email
    assert len(db_session.scalars(select(ApprovalToken)).all()) == 2  # no new tokens


def test_drafts_whose_comment_left_drafted_get_no_email(
    db_session: Session, settings: Settings, channel: Channel
) -> None:
    add_draft(db_session, comment_id="c-resolved", status=CommentStatus.RESOLVED)
    add_draft(db_session, comment_id="c-pending")

    factory = FakeSMTPFactory()
    stats = send(db_session, settings, factory)

    assert stats.sent == 1
    resolved = db_session.scalar(select(Draft).where(Draft.comment_id == "c-resolved"))
    assert resolved is not None and resolved.emailed_at is None


def test_kill_switch_blocks_every_send(
    db_session: Session, channel: Channel
) -> None:
    draft = add_draft(db_session)
    settings = make_settings(kill_switch=True)
    factory = FakeSMTPFactory()

    stats = send(db_session, settings, factory)

    assert stats.sent == 0
    assert factory.instances == []
    db_session.refresh(draft)
    assert draft.emailed_at is None


def test_run_limit_queues_the_rest(
    db_session: Session, settings: Settings, channel: Channel
) -> None:
    for index in range(3):
        add_draft(db_session, comment_id=f"c-{index}")
    factory = FakeSMTPFactory()

    stats = send(db_session, settings, factory, limit=2)

    assert stats.sent == 2
    assert stats.pending == 1  # queued for the next run (plan §7.3)
    pending = db_session.scalars(
        select(Draft).where(Draft.emailed_at.is_(None))
    ).all()
    assert len(pending) == 1


def test_missing_hmac_secret_blocks_sending(
    db_session: Session, channel: Channel
) -> None:
    # an empty HMAC_SECRET would make every link forgeable (plan §11.1)
    draft = add_draft(db_session)
    settings = make_settings(hmac_secret="")
    factory = FakeSMTPFactory()

    with pytest.raises(mailer.MailError, match="HMAC_SECRET"):
        send(db_session, settings, factory)

    db_session.refresh(draft)
    assert draft.emailed_at is None
    assert factory.instances == []


def test_smtp_failure_leaves_the_draft_pending_and_records_the_error(
    db_session: Session, settings: Settings, channel: Channel
) -> None:
    draft = add_draft(db_session)
    factory = FakeSMTPFactory(fail_at="send")

    with pytest.raises(mailer.MailError, match="SMTP"):
        send(db_session, settings, factory)

    db_session.refresh(draft)
    assert draft.emailed_at is None
    assert db_session.scalars(select(ApprovalToken)).all() == []  # rolled back
    run = db_session.scalar(select(Run))
    assert run is not None and run.finished_at is not None
    assert run.errors is not None and "mailbox full" in run.errors["error"]
    assert run.emails_sent == 0


def test_email_links_are_signed_and_verifiable(
    db_session: Session, settings: Settings, channel: Channel
) -> None:
    draft = add_draft(db_session)
    factory = FakeSMTPFactory()

    send(db_session, settings, factory)

    html = html_of(factory.sent_messages[0])
    hrefs = re.findall(r'href="([^"]*/p/[^"]+)"', html)
    assert len(hrefs) == 2
    payloads = [
        tokens.verify_action(
            href.split("/p/", 1)[1], secret=settings.hmac_secret, now=utcnow()
        )
        for href in hrefs
    ]
    assert {payload.action for payload in payloads} == {Action.PUBLISH, Action.RESOLVE}
    assert all(payload.draft_id == draft.id for payload in payloads)
    edit = re.search(r'href="([^"]*/panel/drafts/\d+)"', html)
    assert edit is not None
    assert edit.group(1) == f"{BASE_URL}/panel/drafts/{draft.id}"


def test_sends_are_audited(
    db_session: Session, settings: Settings, channel: Channel
) -> None:
    draft = add_draft(db_session)
    factory = FakeSMTPFactory()

    send(db_session, settings, factory)

    rows = list(db_session.scalars(select(AuditLog)).all())
    assert len(rows) == 1
    assert rows[0].actor == "system"
    assert rows[0].action == "email_sent"
    assert rows[0].entity == "draft"
    assert rows[0].entity_id == str(draft.id)


def test_batch_writes_a_run_with_the_email_counter(
    db_session: Session, settings: Settings, channel: Channel
) -> None:
    add_draft(db_session)
    factory = FakeSMTPFactory()

    send(db_session, settings, factory)

    run = db_session.scalar(select(Run))
    assert run is not None
    assert run.emails_sent == 1
    assert run.errors is None
    assert run.finished_at is not None


# --- CLI: python -m app.cli mail ---------------------------------------------


def test_cli_mail_sends_pending_and_prints_the_count(
    db_session: Session, channel: Channel, capsys: pytest.CaptureFixture
) -> None:
    add_draft(db_session)
    settings = make_settings()
    factory = FakeSMTPFactory()
    client = mailer.Mailer(settings, smtp_factory=factory)

    exit_code = cli.cmd_mail(session=db_session, settings=settings, mailer=client)

    out = capsys.readouterr().out
    assert exit_code == 0
    assert "1" in out and "enviados" in out
    assert len(factory.sent_messages) == 1


def test_cli_mail_without_a_channel_id_fails(
    db_session: Session, capsys: pytest.CaptureFixture
) -> None:
    factory = FakeSMTPFactory()
    client = mailer.Mailer(make_settings(), smtp_factory=factory)

    exit_code = cli.cmd_mail(
        session=db_session, settings=make_settings(youtube_channel_id=""), mailer=client
    )

    err = capsys.readouterr().err
    assert exit_code == 1
    assert "YOUTUBE_CHANNEL_ID" in err
    assert factory.instances == []


def test_cli_mail_reports_an_smtp_failure(
    db_session: Session, channel: Channel, capsys: pytest.CaptureFixture
) -> None:
    add_draft(db_session)
    settings = make_settings()
    client = mailer.Mailer(settings, smtp_factory=FakeSMTPFactory(fail_at="send"))

    exit_code = cli.cmd_mail(session=db_session, settings=settings, mailer=client)

    err = capsys.readouterr().err
    assert exit_code == 1
    assert "falló" in err
    # the failure must never leak credentials or tokens into the output
    assert "apppass16chars!!" not in err
    assert "/p/" not in err


def test_cli_mail_stops_on_the_kill_switch(
    db_session: Session, channel: Channel, capsys: pytest.CaptureFixture
) -> None:
    add_draft(db_session)
    settings = make_settings(kill_switch=True)
    factory = FakeSMTPFactory()
    client = mailer.Mailer(settings, smtp_factory=factory)

    exit_code = cli.cmd_mail(session=db_session, settings=settings, mailer=client)

    out = capsys.readouterr().out
    assert exit_code == 0
    assert "kill switch" in out
    assert factory.instances == []


def test_cli_mail_is_registered_in_the_parser() -> None:
    assert cli.main(["mail", "--help"]) == 0
