import re
import sqlite3
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import TypeVar

from sqlalchemy import MetaData, create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def _sqlite_path(database_url: str) -> Path | None:
    if not database_url.startswith("sqlite:///"):
        return None
    raw_path = database_url.removeprefix("sqlite:///")
    if raw_path == ":memory:" or raw_path.startswith("file:"):
        return None
    return Path(raw_path)


def make_engine(database_url: str | None = None) -> Engine:
    url = database_url or get_settings().database_url
    sqlite_path = _sqlite_path(url)
    if sqlite_path is not None:
        sqlite_path.parent.mkdir(parents=True, exist_ok=True)

    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    return create_engine(url, connect_args=connect_args, pool_pre_ping=True)


@event.listens_for(Engine, "connect")
def _set_sqlite_pragmas(dbapi_connection: object, _connection_record: object) -> None:
    if not isinstance(dbapi_connection, sqlite3.Connection):
        return

    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
    finally:
        cursor.close()


_UNIQUE_CONSTRAINT_RE = re.compile(
    r"UNIQUE constraint failed: (?P<columns>"
    r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)?"
    r"(?:\s*,\s*[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)?)*)"
)


def failed_unique_constraints(exc: IntegrityError) -> frozenset[str]:
    """Identify the ``table.column`` constraints behind a UNIQUE failure.

    SQLite only reports which constraint failed inside the error text, so the
    message is parsed into identities instead of matching a generic phrase:
    callers decide which constraints they accept as an expected race. An
    unparsable message yields an empty set, so nothing is ever replayed unless
    the failing constraint can be named.
    """
    original = getattr(exc, "orig", None)
    match = _UNIQUE_CONSTRAINT_RE.search(str(original) if original is not None else str(exc))
    if match is None:
        return frozenset()
    return frozenset(part.strip() for part in match.group("columns").split(","))


LOCK_RETRY_ATTEMPTS = 3
LOCK_RETRY_DELAY_SECONDS = 0.2

T = TypeVar("T")


def is_lock_error(exc: OperationalError) -> bool:
    """True when SQLite named this error as a busy or locked database.

    The driver attaches the numeric error code (``sqlite_errorcode``), so the
    decision is taken on that code — masked to its primary value so extended
    codes such as ``SQLITE_BUSY_SNAPSHOT`` count too — and never on the wording
    of the message. An error whose code cannot be read is not a lock error and
    is therefore never replayed.
    """
    original = getattr(exc, "orig", None)
    code = getattr(original, "sqlite_errorcode", None)
    if not isinstance(code, int):
        return False
    return code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def replay_on_lock(
    session: Session,
    operation: Callable[[], T],
    *,
    attempts: int = LOCK_RETRY_ATTEMPTS,
    delay: float = LOCK_RETRY_DELAY_SECONDS,
) -> T:
    """Run ``operation`` again while SQLite keeps the database busy.

    A failed write leaves the session poisoned: SQLAlchemy requires a rollback
    and the rows already flushed into the failed transaction are gone, so the
    only sound retry starts clean and runs ``operation`` from the top. Callers
    must therefore pass *local* database work — never a callable that talks to
    YouTube, Gemini or SMTP, whose calls are never repeated (free-tier budget).
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return operation()
        except OperationalError as exc:
            if attempt >= attempts or not is_lock_error(exc):
                raise
            session.rollback()
            time.sleep(delay)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


engine = make_engine()
SessionLocal = make_session_factory(engine)


def get_db() -> Generator[Session, None, None]:
    """Hand one session to a request and clean it up when the request ends.

    The dependency never commits — committing is the route's explicit act —
    and the exit path is written down here instead of relying on SQLAlchemy's
    implicit cleanup: whatever happened, the session is rolled back (so a
    half-written request cannot survive and a session poisoned by a failed
    commit is recovered) and closed. The exception, including ``GeneratorExit``
    when FastAPI closes the dependency, always propagates.
    """
    session = SessionLocal()
    try:
        yield session
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
