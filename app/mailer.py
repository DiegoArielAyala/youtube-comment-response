"""Gmail SMTP delivery: one email per comment (plan §7.3, §10.1–§10.2).

The mailer renders a multipart message (plain text fallback plus HTML), then
talks STARTTLS to Gmail through an injectable factory, so the suite exercises
the real dialog without a network. Sending is idempotent: a draft leaves the
queue (``drafts.emailed_at``) only together with its committed tokens and
audit row, so a failure keeps it pending and a rerun never duplicates an
email (plan §10.1: exactly one email per comment).
"""

from __future__ import annotations

import smtplib
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Any

from jinja2 import Environment, PackageLoader, select_autoescape
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import tokens
from app.clock import utcnow
from app.config import Settings
from app.enums import Action, CommentStatus, DraftCategory
from app.models import ApprovalToken, AuditLog, Comment, Draft, Run, Video

# Keep the subject readable and free of the whole comment (plan §14.2 logs).
SUBJECT_SNIPPET_CHARS = 80

CATEGORY_LABELS: dict[DraftCategory, str] = {
    DraftCategory.NORMAL: "Normal",
    DraftCategory.QUESTION: "Pregunta",
    DraftCategory.SPAM: "Spam",
    DraftCategory.EMOJI_ONLY: "Solo emojis",
}

_TEMPLATE_ENV = Environment(
    loader=PackageLoader("app", "templates"),
    # Only .html is escaped; the plain-text fallback must stay verbatim.
    autoescape=select_autoescape(),
)


class MailError(RuntimeError):
    """Configuration or SMTP failure while delivering a draft email."""


@dataclass(frozen=True)
class DraftEmail:
    """Everything both templates need, already resolved from the ORM rows."""

    author_name: str
    video_title: str
    comment_text: str
    comment_url: str
    draft_text: str
    category_label: str
    language: str | None
    confidence: float | None
    publish_url: str
    edit_url: str
    resolve_url: str
    undo_minutes: int
    ttl_hours: int


@dataclass(frozen=True)
class MailStats:
    """Counters for one ``send_pending_emails`` run."""

    sent: int
    pending: int


def render_draft_email(email: DraftEmail, settings: Settings) -> EmailMessage:
    """Build the multipart message (plan §10.1: HTML + text fallback)."""
    snippet = " ".join(email.comment_text.split())[:SUBJECT_SNIPPET_CHARS]
    message = EmailMessage()
    message["Subject"] = f"Nuevo comentario de {email.author_name}: {snippet}"
    message["From"] = settings.gmail_user
    message["To"] = settings.email_to or settings.gmail_user

    context: dict[str, Any] = asdict(email)
    message.set_content(_TEMPLATE_ENV.get_template("email_draft.txt").render(**context))
    message.add_alternative(
        _TEMPLATE_ENV.get_template("email_draft.html").render(**context),
        subtype="html",
    )
    return message


class Mailer:
    """STARTTLS SMTP sender with the connection injectable for tests."""

    def __init__(
        self,
        settings: Settings,
        *,
        smtp_factory: Callable[[str, int], Any] | None = None,
    ) -> None:
        self.settings = settings
        self._smtp_factory: Callable[[str, int], Any] = smtp_factory or smtplib.SMTP

    def send(self, message: EmailMessage) -> None:
        settings = self.settings
        if not settings.gmail_user or not settings.gmail_app_password:
            raise MailError("GMAIL_USER / GMAIL_APP_PASSWORD are not configured")
        try:
            with self._smtp_factory(settings.smtp_host, settings.smtp_port) as smtp:
                smtp.starttls()
                smtp.login(settings.gmail_user, settings.gmail_app_password)
                smtp.send_message(message)
        except (smtplib.SMTPException, OSError) as exc:
            raise MailError(f"SMTP failure: {exc}") from exc


def send_pending_emails(
    session: Session,
    settings: Settings,
    *,
    channel_id: str,
    mailer: Mailer,
    limit: int | None = None,
) -> MailStats:
    """Deliver one email per drafted comment not yet mailed (plan §10.1).

    Selection is ``emailed_at IS NULL`` plus the comment still in ``drafted``,
    so a draft the human already resolved or published never gets mailed. Each
    email commits its own tokens, ``emailed_at`` and audit row: a mid-batch
    SMTP failure rolls back only the current draft (it stays queued) and is
    recorded on the batch's ``Run``. ``KILL_SWITCH`` stops everything before
    any connection is opened (plan §13).
    """
    if settings.kill_switch:
        return MailStats(sent=0, pending=0)
    if not settings.hmac_secret:
        raise MailError("HMAC_SECRET is not configured")

    effective_limit = settings.email_max_per_run if limit is None else limit
    drafts = list(
        session.scalars(
            select(Draft)
            .join(Comment, Comment.comment_id == Draft.comment_id)
            .where(
                Draft.channel_id == channel_id,
                Draft.emailed_at.is_(None),
                Comment.status == CommentStatus.DRAFTED,
            )
            .order_by(Draft.created_at.asc(), Draft.id.asc())
            .limit(effective_limit)
        ).all()
    )
    if not drafts:
        return MailStats(sent=0, pending=0)
    total = _eligible_count(session, channel_id)
    comments, videos = _load_context(session, drafts)

    now = utcnow()
    run = Run(channel_id=channel_id, started_at=now)
    session.add(run)
    session.commit()

    sent = 0
    try:
        for draft in drafts:
            comment = comments[draft.comment_id]
            publish_token, resolve_token = _queue_tokens(
                session, draft=draft, settings=settings, now=now
            )
            base_url = settings.base_url.rstrip("/")
            email = DraftEmail(
                author_name=comment.author_name,
                video_title=_video_title(videos.get(comment.video_id), comment.video_id),
                comment_text=comment.text,
                comment_url=(
                    f"https://www.youtube.com/watch?v={comment.video_id}"
                    f"&lc={comment.comment_id}"
                ),
                draft_text=draft.text_edited or draft.text_original,
                category_label=CATEGORY_LABELS[draft.category],
                language=draft.language,
                confidence=draft.confidence,
                publish_url=f"{base_url}/p/{publish_token}",
                edit_url=f"{base_url}/panel/drafts/{draft.id}",
                resolve_url=f"{base_url}/p/{resolve_token}",
                undo_minutes=settings.undo_window_minutes,
                ttl_hours=settings.token_ttl_hours,
            )
            mailer.send(render_draft_email(email, settings))
            # delivered: the draft leaves the queue in the same transaction
            # that persists its tokens and audit row (plan §10.1)
            draft.emailed_at = now
            session.add(
                AuditLog(
                    channel_id=channel_id,
                    actor="system",
                    action="email_sent",
                    entity="draft",
                    entity_id=str(draft.id),
                    meta={"comment_id": draft.comment_id},
                )
            )
            session.commit()
            sent += 1
    except MailError as exc:
        session.rollback()
        run.emails_sent = sent
        run.errors = {"error": str(exc)}
        run.finished_at = utcnow()
        session.commit()
        raise

    run.emails_sent = sent
    run.finished_at = utcnow()
    session.commit()
    return MailStats(sent=sent, pending=total - sent)


def _eligible_count(session: Session, channel_id: str) -> int:
    count = session.scalar(
        select(func.count())
        .select_from(Draft)
        .join(Comment, Comment.comment_id == Draft.comment_id)
        .where(
            Draft.channel_id == channel_id,
            Draft.emailed_at.is_(None),
            Comment.status == CommentStatus.DRAFTED,
        )
    )
    return count or 0


def _load_context(
    session: Session, drafts: list[Draft]
) -> tuple[dict[str, Comment], dict[str, Video]]:
    comment_ids = [draft.comment_id for draft in drafts]
    comments = {
        row.comment_id: row
        for row in session.scalars(
            select(Comment).where(Comment.comment_id.in_(comment_ids))
        )
    }
    video_ids = {comments[key].video_id for key in comments}
    videos = {
        row.video_id: row
        for row in session.scalars(select(Video).where(Video.video_id.in_(video_ids)))
    }
    return comments, videos


def _video_title(video: Video | None, video_id: str) -> str:
    if video is None or not video.title:
        return f"video {video_id}"
    return video.title


def _queue_tokens(
    session: Session,
    *,
    draft: Draft,
    settings: Settings,
    now: datetime,
) -> tuple[str, str]:
    """Sign and stage the publish/resolve links of one email (plan §10.2).

    The rows are staged, not committed: they only become real together with
    the delivered email, so a failed send leaves no orphan tokens behind.
    """
    raw: dict[Action, str] = {}
    for action in (Action.PUBLISH, Action.RESOLVE):
        token = tokens.sign_action(
            draft_id=draft.id,
            action=action,
            channel_id=draft.channel_id,
            secret=settings.hmac_secret,
            now=now,
            ttl=timedelta(hours=settings.token_ttl_hours),
        )
        raw[action] = token
        session.add(
            ApprovalToken(
                draft_id=draft.id,
                channel_id=draft.channel_id,
                action=action,
                token_hash=tokens.hash_token(token),
                expires_at=now + timedelta(hours=settings.token_ttl_hours),
                created_at=now,
            )
        )
    return raw[Action.PUBLISH], raw[Action.RESOLVE]
