"""Concurrency tests for the SQLite strategy (audit findings R1/R2).

The races are forced at internal seams (``_upsert_videos``,
``_apply_baseline``) instead of relying on thread scheduling, so every run
fails in the same way when the behaviour is wrong: no sleeps and no flaky
interleavings.
"""

import sqlite3
import threading
from collections.abc import Sequence
from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import pipeline
from app.db import make_session_factory
from app.models import Channel, Comment, Video
from app.pipeline import IngestStats, ingest_comments
from app.youtube import CommentNode
from tests.test_pipeline import CHANNEL_ID, node

VIDEO_ID = "vid_001"


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC).replace(
        tzinfo=None
    )


def _seed_channel(session: Session, *, watermark: datetime | None = None) -> None:
    session.add(Channel(channel_id=CHANNEL_ID, title="Test Channel", watermark_at=watermark))
    session.commit()


def _seed_video(session: Session) -> None:
    session.add(Video(video_id=VIDEO_ID, channel_id=CHANNEL_ID))
    session.commit()


def _stored_watermark(engine: Engine) -> datetime | None:
    """Read the watermark from the database, not from a stale identity map."""
    with make_session_factory(engine)() as session:
        return session.scalar(
            select(Channel.watermark_at).where(Channel.channel_id == CHANNEL_ID)
        )


# --------------------------------------------------------------------------- #
# C1: the engine really runs with the concurrency PRAGMAs we rely on.
# --------------------------------------------------------------------------- #
def test_sqlite_enables_wal_busy_timeout_and_foreign_keys(db_engine: Engine) -> None:
    with db_engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() >= 5000
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1


# --------------------------------------------------------------------------- #
# C2: two writers on the same file must both commit without "database is locked".
# --------------------------------------------------------------------------- #
def test_concurrent_writers_commit_without_locked_errors(db_engine: Engine) -> None:
    factory = make_session_factory(db_engine)
    with factory() as seed:
        _seed_channel(seed)

    errors: list[Exception] = []
    gate = threading.Event()

    def writer(video_id: str) -> None:
        try:
            gate.wait(timeout=5)
            with factory() as session:
                session.add(Video(video_id=video_id, channel_id=CHANNEL_ID))
                session.commit()
        except Exception as exc:  # surfaced to the main thread through `errors`
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(f"vid_{n}",)) for n in (1, 2)]
    for thread in threads:
        thread.start()
    gate.set()
    for thread in threads:
        thread.join(timeout=10)

    assert not any(thread.is_alive() for thread in threads), "writers never finished"
    assert errors == [], f"concurrent writers failed: {errors}"

    with factory() as check:
        stored = set(check.scalars(select(Video.video_id)))
    assert {"vid_1", "vid_2"} <= stored


# --------------------------------------------------------------------------- #
# C3: another writer commits the same comment_id after our SELECT and before
# our INSERT (audit R1). The ingest must not crash and must keep one row.
# --------------------------------------------------------------------------- #
def test_concurrent_ingest_of_the_same_comment_keeps_one_row(
    db_engine: Engine, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_channel(db_session, watermark=_dt("2026-11-01T00:00:00Z"))
    _seed_video(db_session)

    fresh = node("c_race", thread_id="t1", published="2026-12-15T00:00:00Z")
    original_upsert = pipeline._upsert_videos
    injected = False

    def racing_upsert(
        session: Session, nodes: Sequence[CommentNode], channel_id: str
    ) -> None:
        nonlocal injected
        if not injected:
            injected = True
            with make_session_factory(db_engine)() as other:
                other.add(
                    Comment(
                        comment_id=fresh.comment_id,
                        thread_id=fresh.thread_id,
                        video_id=fresh.video_id,
                        channel_id=CHANNEL_ID,
                        author_channel_id=fresh.author_channel_id,
                        author_name=fresh.author_name,
                        text=fresh.text,
                        published_at=fresh.published_at,
                    )
                )
                other.commit()
        original_upsert(session, nodes, channel_id)

    monkeypatch.setattr(pipeline, "_upsert_videos", racing_upsert)

    stats = ingest_comments(db_session, [fresh], channel_id=CHANNEL_ID)

    assert stats.inserted == 0, "the row committed by the other writer must not be re-inserted"
    assert stats.existing == 1
    with db_engine.connect() as conn:
        rows = conn.execute(
            select(func.count()).select_from(Comment).where(Comment.comment_id == "c_race")
        ).scalar()
    assert rows == 1, "exactly one row must exist for the raced comment_id"


# --------------------------------------------------------------------------- #
# C4: a second session completes the one-shot baseline while this one still
# holds a stale (NULL) read of the channel row (audit R2). The newest
# watermark must win.
# --------------------------------------------------------------------------- #
def test_concurrent_baseline_does_not_lose_the_newest_watermark(
    db_engine: Engine, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_channel(db_session)  # watermark is still NULL: first run
    _seed_video(db_session)

    older = node("c_old", thread_id="t1", published="2026-12-01T00:00:00Z")
    newer = node("c_new", thread_id="t1", published="2026-12-15T00:00:00Z")
    original_baseline = pipeline._apply_baseline
    raced = False

    def racing_baseline(
        session: Session,
        channel: Channel,
        nodes: Sequence[CommentNode],
        stats: IngestStats,
    ) -> tuple[datetime | None, IngestStats]:
        nonlocal raced
        if raced:
            return original_baseline(session, channel, nodes, stats)
        raced = True
        # the other session finishes its own baseline first, while this session
        # still believes watermark_at is NULL
        with make_session_factory(db_engine)() as other:
            ingest_comments(other, [newer], channel_id=CHANNEL_ID)
        return original_baseline(session, channel, nodes, stats)

    monkeypatch.setattr(pipeline, "_apply_baseline", racing_baseline)

    ingest_comments(db_session, [older], channel_id=CHANNEL_ID)

    assert _stored_watermark(db_engine) == newer.published_at, (
        "the newest baseline must win; a stale writer must never move it backwards"
    )


# --------------------------------------------------------------------------- #
# Retry policy: only the unique constraints this path can legitimately race on
# are replayed, and each of them is replayed exactly once.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("message", "expected_attempts"),
    [
        # expected races: replayed once, then the error surfaces
        ("UNIQUE constraint failed: comments.comment_id", 2),
        ("UNIQUE constraint failed: videos.video_id", 2),
        # unique constraints this path never writes: raised on the first attempt
        ("UNIQUE constraint failed: channels.channel_id", 1),
        ("UNIQUE constraint failed: drafts.comment_id", 1),
        # composite constraint: no single column of it is expected either
        ("UNIQUE constraint failed: style_profiles.channel_id, style_profiles.version", 1),
        # genuine bugs: never replayed
        ("FOREIGN KEY constraint failed", 1),
        ("NOT NULL constraint failed: comments.text", 1),
    ],
)
def test_retry_depends_on_the_failing_constraint(
    db_engine: Engine,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    expected_attempts: int,
) -> None:
    _seed_channel(db_session, watermark=_dt("2026-11-01T00:00:00Z"))
    _seed_video(db_session)

    attempts = {"n": 0}

    def conflicting_commit() -> None:
        attempts["n"] += 1
        raise IntegrityError("INSERT INTO comments", {}, sqlite3.IntegrityError(message))

    monkeypatch.setattr(db_session, "commit", conflicting_commit)
    fresh = node("c_policy", thread_id="t1", published="2026-12-15T00:00:00Z")

    with pytest.raises(IntegrityError):
        ingest_comments(db_session, [fresh], channel_id=CHANNEL_ID)

    assert attempts["n"] == expected_attempts, (
        f"expected {expected_attempts} attempt(s) for {message!r}, got {attempts['n']}"
    )


# --------------------------------------------------------------------------- #
# A real FOREIGN KEY violation (a dangling parent) is a bug, not a race: it
# must surface on the first attempt through the actual database error.
# --------------------------------------------------------------------------- #
def test_real_foreign_key_failure_is_not_retried(
    db_engine: Engine, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_channel(db_session, watermark=_dt("2026-11-01T00:00:00Z"))
    _seed_video(db_session)

    attempts = {"n": 0}
    real_commit = db_session.commit

    def counting_commit() -> None:
        attempts["n"] += 1
        real_commit()

    monkeypatch.setattr(db_session, "commit", counting_commit)
    orphan = node(
        "c_orphan", thread_id="t1", parent_id="ghost", published="2026-12-15T00:00:00Z"
    )

    with pytest.raises(IntegrityError, match="FOREIGN KEY"):
        ingest_comments(db_session, [orphan], channel_id=CHANNEL_ID)

    assert attempts["n"] == 1, "a dangling parent must never be replayed"


# --------------------------------------------------------------------------- #
# The allowlist is cross-checked against the schema: an entry that names a
# column which is not unique in our models can never enable a replay.
# --------------------------------------------------------------------------- #
def test_allowlist_entry_that_is_not_a_unique_column_is_never_retried(
    db_engine: Engine, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_channel(db_session, watermark=_dt("2026-11-01T00:00:00Z"))
    _seed_video(db_session)

    attempts = {"n": 0}

    def conflicting_commit() -> None:
        attempts["n"] += 1
        raise IntegrityError(
            "INSERT INTO comments",
            {},
            sqlite3.IntegrityError("UNIQUE constraint failed: comments.text"),
        )

    monkeypatch.setattr(db_session, "commit", conflicting_commit)
    # simulate a drifted allowlist: comments.text is not a unique column
    monkeypatch.setattr(pipeline, "EXPECTED_INGEST_CONFLICTS", frozenset({"comments.text"}))
    fresh = node("c_drift", thread_id="t1", published="2026-12-15T00:00:00Z")

    with pytest.raises(IntegrityError, match="comments.text"):
        ingest_comments(db_session, [fresh], channel_id=CHANNEL_ID)

    assert attempts["n"] == 1, "the schema check must reject a non-unique column"
