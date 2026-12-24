"""SQLAlchemy models for the SQLite data model.

All tables keep `channel_id` to allow a future multi-channel expansion.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import (
    Enum as SAEnum,
)
from sqlalchemy import (
    text as sa_text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.clock import utcnow
from app.db import Base
from app.enums import (
    Action,
    CommentStatus,
    DraftCategory,
    DraftLength,
    StyleExampleSource,
    StyleProfileSource,
)


def _enum(enum_cls: type[StrEnum], name: str) -> SAEnum:
    return SAEnum(
        enum_cls,
        name=name,
        native_enum=False,
        length=32,
        values_callable=lambda members: [member.value for member in members],
        validate_strings=True,
        create_constraint=True,
    )


class Channel(Base):
    __tablename__ = "channels"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel_id: Mapped[str] = mapped_column(String(64), unique=True)
    title: Mapped[str | None] = mapped_column(String(255))
    refresh_token_enc: Mapped[str | None] = mapped_column(Text)
    access_token_enc: Mapped[str | None] = mapped_column(Text)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    watermark_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime)


class Video(Base):
    __tablename__ = "videos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    video_id: Mapped[str] = mapped_column(String(32), unique=True)
    channel_id: Mapped[str] = mapped_column(String(64), ForeignKey("channels.channel_id"))
    title: Mapped[str | None] = mapped_column(String(255))
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    comments_disabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa_text("0")
    )
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (
        Index("ix_videos_channel_id", "channel_id"),
        Index("ix_videos_published_at", "published_at"),
    )


class Comment(Base):
    __tablename__ = "comments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    comment_id: Mapped[str] = mapped_column(String(128), unique=True)
    thread_id: Mapped[str] = mapped_column(String(128))
    parent_id: Mapped[str | None] = mapped_column(String(128), ForeignKey("comments.comment_id"))
    depth: Mapped[int] = mapped_column(Integer, default=0, server_default=sa_text("0"))
    video_id: Mapped[str] = mapped_column(String(32), ForeignKey("videos.video_id"))
    channel_id: Mapped[str] = mapped_column(String(64), ForeignKey("channels.channel_id"))
    author_channel_id: Mapped[str] = mapped_column(String(64))
    author_name: Mapped[str] = mapped_column(String(255))
    text: Mapped[str] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(String(16))
    published_at: Mapped[datetime] = mapped_column(DateTime)
    status: Mapped[CommentStatus] = mapped_column(
        _enum(CommentStatus, "comment_status"), default=CommentStatus.NEW
    )
    youtube_reply_exists: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa_text("0")
    )
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_comments_channel_status", "channel_id", "status"),
        Index("ix_comments_video_id", "video_id"),
        Index("ix_comments_thread_id", "thread_id"),
        Index("ix_comments_parent_id", "parent_id"),
        Index("ix_comments_published_at", "published_at"),
    )


class Draft(Base):
    __tablename__ = "drafts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    comment_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("comments.comment_id"), unique=True
    )
    channel_id: Mapped[str] = mapped_column(String(64), ForeignKey("channels.channel_id"))
    model: Mapped[str] = mapped_column(String(64))
    prompt_version: Mapped[str] = mapped_column(String(32))
    text_original: Mapped[str] = mapped_column(Text)
    text_edited: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(String(16))
    category: Mapped[DraftCategory] = mapped_column(_enum(DraftCategory, "draft_category"))
    length: Mapped[DraftLength] = mapped_column(_enum(DraftLength, "draft_length"))
    confidence: Mapped[float | None] = mapped_column(Float)
    tokens_in: Mapped[int | None] = mapped_column(Integer)
    tokens_out: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, server_default=func.now()
    )
    # One email per comment (plan §10.1): null means "still queued for mail".
    emailed_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (Index("ix_drafts_channel_created_at", "channel_id", "created_at"),)


class Decision(Base):
    __tablename__ = "decisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    draft_id: Mapped[int] = mapped_column(ForeignKey("drafts.id"))
    channel_id: Mapped[str] = mapped_column(String(64), ForeignKey("channels.channel_id"))
    action: Mapped[Action] = mapped_column(_enum(Action, "decision_action"))
    decided_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, server_default=func.now()
    )
    published_comment_id: Mapped[str | None] = mapped_column(String(128))
    error: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        Index("ix_decisions_draft_id", "draft_id"),
        Index("ix_decisions_decided_at", "decided_at"),
    )


class ApprovalToken(Base):
    __tablename__ = "approval_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    draft_id: Mapped[int] = mapped_column(ForeignKey("drafts.id"))
    channel_id: Mapped[str] = mapped_column(String(64), ForeignKey("channels.channel_id"))
    action: Mapped[Action] = mapped_column(_enum(Action, "approval_action"))
    token_hash: Mapped[str] = mapped_column(String(128), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_approval_tokens_draft_id_action", "draft_id", "action"),
        Index("ix_approval_tokens_expires_at", "expires_at"),
    )


class StyleProfile(Base):
    __tablename__ = "style_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel_id: Mapped[str] = mapped_column(String(64), ForeignKey("channels.channel_id"))
    version: Mapped[int] = mapped_column(Integer)
    profile_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    source: Mapped[StyleProfileSource] = mapped_column(
        _enum(StyleProfileSource, "style_profile_source")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, server_default=func.now()
    )
    active: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_text("0"))

    __table_args__ = (
        UniqueConstraint("channel_id", "version", name="uq_style_profiles_channel_version"),
        Index(
            "uq_style_profiles_one_active",
            "channel_id",
            unique=True,
            sqlite_where=sa_text("active = 1"),
        ),
    )


class StyleExample(Base):
    __tablename__ = "style_examples"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel_id: Mapped[str] = mapped_column(String(64), ForeignKey("channels.channel_id"))
    comment_id: Mapped[str | None] = mapped_column(String(128), ForeignKey("comments.comment_id"))
    text: Mapped[str] = mapped_column(Text)
    source: Mapped[StyleExampleSource] = mapped_column(
        _enum(StyleExampleSource, "style_example_source")
    )
    language: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_style_examples_channel_source", "channel_id", "source"),
        Index("ix_style_examples_language", "language"),
    )


class Setting(Base):
    __tablename__ = "settings"

    channel_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("channels.channel_id"), primary_key=True
    )
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel_id: Mapped[str] = mapped_column(String(64), ForeignKey("channels.channel_id"))
    started_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    threads_scanned: Mapped[int] = mapped_column(Integer, default=0, server_default=sa_text("0"))
    new_comments: Mapped[int] = mapped_column(Integer, default=0, server_default=sa_text("0"))
    drafts_created: Mapped[int] = mapped_column(Integer, default=0, server_default=sa_text("0"))
    emails_sent: Mapped[int] = mapped_column(Integer, default=0, server_default=sa_text("0"))
    ai_calls: Mapped[int] = mapped_column(Integer, default=0, server_default=sa_text("0"))
    errors: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    quota_estimate: Mapped[int | None] = mapped_column(Integer)

    __table_args__ = (Index("ix_runs_started_at", "started_at"),)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel_id: Mapped[str] = mapped_column(String(64), ForeignKey("channels.channel_id"))
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))
    entity: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[str] = mapped_column(String(128))
    meta: Mapped[dict[str, Any] | None] = mapped_column("metadata", JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_audit_log_entity_entity_id", "entity", "entity_id"),
        Index("ix_audit_log_created_at", "created_at"),
    )
