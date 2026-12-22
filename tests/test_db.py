"""Lock-retry tests for the SQLite strategy (audit finding R3).

The first test provokes *real* write-lock contention; the policy tests use
driver-identified errors (``sqlite_errorcode``) so the assertions never depend
on the exact wording of SQLite messages.
"""

import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.exc import OperationalError, PendingRollbackError
from sqlalchemy.orm import Session

from app import db as db_module
from app import pipeline
from app.db import make_session_factory
from app.models import Channel, Comment, Video
from app.pipeline import ingest_comments
from app.youtube import CommentNode
from tests.test_pipeline import CHANNEL_ID, node

VIDEO_ID = "vid_001"


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC).replace(
        tzinfo=None
    )


def _seed(session: Session) -> None:
    session.add(
        Channel(
            channel_id=CHANNEL_ID,
            title="Test Channel",
            watermark_at=_dt("2026-11-01T00:00:00Z"),
        )
    )
    session.add(Video(video_id=VIDEO_ID, channel_id=CHANNEL_ID))
    session.commit()


def _lock_error(*, code: int | None = sqlite3.SQLITE_BUSY) -> OperationalError:
    """Build the error SQLAlchemy raises when SQLite reports a busy database."""
    original = sqlite3.OperationalError("database is locked")
    if code is not None:
        # the driver sets this attribute when it raises; tests set it explicitly
        original.sqlite_errorcode = code
    return OperationalError("INSERT INTO comments", {}, original)


def _count_comments(engine: Engine) -> int:
    with engine.connect() as conn:
        return conn.execute(select(func.count()).select_from(Comment)).scalar() or 0


# --------------------------------------------------------------------------- #
# Real contention: another writer holds the write lock while we try to commit.
# --------------------------------------------------------------------------- #
def test_busy_database_is_replayed_and_the_run_still_succeeds(
    db_engine: Engine, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(db_session)

    # another writer takes the write lock and keeps it
    other = make_session_factory(db_engine)()
    other.add(Video(video_id="vid_hold", channel_id=CHANNEL_ID))
    other.flush()

    # our side gives up after 50 ms instead of waiting the default 5 s
    db_session.connection().exec_driver_sql("PRAGMA busy_timeout=50")

    # during the retry delay the other writer finally commits
    releases = {"n": 0}

    def release_lock(_seconds: float) -> None:
        releases["n"] += 1
        other.commit()

    monkeypatch.setattr(
        db_module, "time", SimpleNamespace(sleep=release_lock), raising=False
    )

    replays = {"n": 0}
    original_upsert = pipeline._upsert_videos

    def counting_upsert(
        session: Session, nodes: Sequence[CommentNode], channel_id: str
    ) -> None:
        replays["n"] += 1
        original_upsert(session, nodes, channel_id)

    monkeypatch.setattr(pipeline, "_upsert_videos", counting_upsert)

    fresh = node("c_busy", thread_id="t1", published="2026-12-15T00:00:00Z")

    stats = ingest_comments(db_session, [fresh], channel_id=CHANNEL_ID)

    assert stats.inserted == 1, "the run must finish despite the busy database"
    assert replays["n"] == 2, "the operation must be replayed once after the busy error"
    assert releases["n"] == 1, "the retry delay is what frees the other writer"
    assert _count_comments(db_engine) == 1, "exactly one row, no duplicates"
    other.close()


# --------------------------------------------------------------------------- #
# Policy: how many times a busy database is replayed, and what is not replayed.
# --------------------------------------------------------------------------- #
def test_lock_retries_are_bounded(
    db_engine: Engine, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(db_session)

    attempts = {"n": 0}

    def always_busy() -> None:
        attempts["n"] += 1
        raise _lock_error()

    monkeypatch.setattr(db_session, "commit", always_busy)
    monkeypatch.setattr(
        db_module, "time", SimpleNamespace(sleep=lambda _s: None), raising=False
    )
    fresh = node("c_bounded", thread_id="t1", published="2026-12-15T00:00:00Z")

    with pytest.raises(OperationalError, match="database is locked"):
        ingest_comments(db_session, [fresh], channel_id=CHANNEL_ID)

    assert attempts["n"] == 3, "a busy database is replayed a bounded number of times"


def test_non_lock_operational_error_is_not_retried(
    db_engine: Engine, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(db_session)

    attempts = {"n": 0}

    def io_error() -> None:
        attempts["n"] += 1
        raise _lock_error(code=sqlite3.SQLITE_IOERR)

    monkeypatch.setattr(db_session, "commit", io_error)
    fresh = node("c_ioerr", thread_id="t1", published="2026-12-15T00:00:00Z")

    with pytest.raises(OperationalError):
        ingest_comments(db_session, [fresh], channel_id=CHANNEL_ID)

    assert attempts["n"] == 1, "only a busy/locked database is ever replayed"


def test_error_that_cannot_be_identified_is_not_retried(
    db_engine: Engine, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even a message that reads 'database is locked' needs the driver code."""
    _seed(db_session)

    attempts = {"n": 0}

    def unnamed_error() -> None:
        attempts["n"] += 1
        original = sqlite3.OperationalError("database is locked")  # no sqlite_errorcode
        raise OperationalError("INSERT INTO comments", {}, original)

    monkeypatch.setattr(db_session, "commit", unnamed_error)
    fresh = node("c_unnamed", thread_id="t1", published="2026-12-15T00:00:00Z")

    with pytest.raises(OperationalError):
        ingest_comments(db_session, [fresh], channel_id=CHANNEL_ID)

    assert attempts["n"] == 1, "an error without a driver code is never replayed"


# --------------------------------------------------------------------------- #
# The identification itself: a busy/locked database is recognised by the code
# the driver reports, never by the wording of the message.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (sqlite3.SQLITE_BUSY, True),  # database is locked
        (sqlite3.SQLITE_LOCKED, True),  # database table is locked
        (517, True),  # SQLITE_BUSY_SNAPSHOT, extended code of SQLITE_BUSY
        (sqlite3.SQLITE_IOERR, False),  # disk I/O error: a real failure
        (sqlite3.SQLITE_CONSTRAINT, False),  # constraint violation
        (sqlite3.SQLITE_READONLY, False),  # read-only database
    ],
)
def test_lock_error_is_identified_by_the_driver_error_code(
    code: int, expected: bool
) -> None:
    assert db_module.is_lock_error(_lock_error(code=code)) is expected


def test_error_without_a_driver_code_is_not_a_lock_error() -> None:
    original = sqlite3.OperationalError("database is locked")
    error = OperationalError("INSERT INTO comments", {}, original)

    assert db_module.is_lock_error(error) is False


# --------------------------------------------------------------------------- #
# get_db(): the request-scoped session contract (audit finding R7).
#
# FastAPI hands the route a session and, when the request ends — normally or
# with an exception — closes the dependency generator. These tests point
# ``get_db`` at the test database and spy on the session's lifecycle calls, so
# the contract is asserted on *our* code instead of on SQLAlchemy internals.
# --------------------------------------------------------------------------- #
def _seed_channel(engine: Engine) -> None:
    with make_session_factory(engine)() as session:
        session.add(Channel(channel_id=CHANNEL_ID, title="Test Channel"))
        session.commit()


def _count_videos(engine: Engine) -> int:
    with engine.connect() as conn:
        return conn.execute(select(func.count()).select_from(Video)).scalar() or 0


def _patch_get_db(monkeypatch: pytest.MonkeyPatch, engine: Engine) -> list[dict[str, int]]:
    """Route ``get_db`` at the test database, counting rollback/close calls."""
    factory = make_session_factory(engine)
    records: list[dict[str, int]] = []

    def recording_factory() -> Session:
        session = factory()
        record = {"rollback": 0, "close": 0}
        original_rollback = session.rollback
        original_close = session.close

        def counting_rollback() -> None:
            record["rollback"] += 1
            original_rollback()

        def counting_close() -> None:
            record["close"] += 1
            original_close()

        monkeypatch.setattr(session, "rollback", counting_rollback)
        monkeypatch.setattr(session, "close", counting_close)
        records.append(record)
        return session

    monkeypatch.setattr(db_module, "SessionLocal", recording_factory)
    return records


def test_get_db_rolls_back_when_the_request_dies(
    db_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request that dies mid-write must roll back explicitly, not implicitly."""
    _seed_channel(db_engine)
    records = _patch_get_db(monkeypatch, db_engine)

    generator = db_module.get_db()
    session = next(generator)
    session.add(Video(video_id="v_lost", channel_id=CHANNEL_ID))
    session.flush()  # the row exists inside the transaction only

    generator.close()  # what FastAPI does when the request fails

    assert records[0]["rollback"] == 1, "a failed request must roll back explicitly"
    assert records[0]["close"] == 1, "the session must always be returned"
    assert session.in_transaction() is False
    assert _count_videos(db_engine) == 0, "uncommitted work must not survive"


def test_get_db_rolls_back_and_propagates_the_route_exception(
    db_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exception of the route reaches the caller: nothing is swallowed."""
    _seed_channel(db_engine)
    records = _patch_get_db(monkeypatch, db_engine)

    generator = db_module.get_db()
    session = next(generator)
    session.add(Video(video_id="v_boom", channel_id=CHANNEL_ID))
    session.flush()

    with pytest.raises(RuntimeError, match="handler blew up"):
        generator.throw(RuntimeError("handler blew up"))

    assert records[0]["rollback"] == 1, "the exception path must roll back"
    assert records[0]["close"] == 1
    assert _count_videos(db_engine) == 0


def test_get_db_never_commits(
    db_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dependency must never commit: committing is the route's explicit act."""
    _seed_channel(db_engine)
    records = _patch_get_db(monkeypatch, db_engine)

    generator = db_module.get_db()
    session = next(generator)
    session.add(Video(video_id="v_pending", channel_id=CHANNEL_ID))
    session.flush()

    generator.close()

    assert _count_videos(db_engine) == 0, "get_db must never write on its own"
    assert records[0]["close"] == 1


def test_get_db_recovers_a_poisoned_session(
    db_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session poisoned by a failed commit is recovered on the exit path."""
    _seed_channel(db_engine)
    records = _patch_get_db(monkeypatch, db_engine)

    # another writer keeps the write lock, so our commit really fails
    other = make_session_factory(db_engine)()
    other.add(Video(video_id="v_hold", channel_id=CHANNEL_ID))
    other.flush()

    generator = db_module.get_db()
    session = next(generator)
    session.add(Video(video_id="v_poison", channel_id=CHANNEL_ID))
    session.connection().exec_driver_sql("PRAGMA busy_timeout=50")
    with pytest.raises(OperationalError, match="database is locked"):
        session.commit()
    with pytest.raises(PendingRollbackError):
        session.commit()  # poisoned, exactly as in the lock-retry tests

    with pytest.raises(RuntimeError, match="route failed"):
        generator.throw(RuntimeError("route failed"))

    assert records[0]["rollback"] == 1, "the poisoned session must be rolled back"

    other.commit()
    other.close()
    # the session works again after the exit path cleaned it up
    session.add(Video(video_id="v_after", channel_id=CHANNEL_ID))
    session.commit()
    assert _count_videos(db_engine) == 2, "hold + after; the poisoned row never landed"
