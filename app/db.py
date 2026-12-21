import re
import sqlite3
from collections.abc import Generator
from pathlib import Path

from sqlalchemy import MetaData, create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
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


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


engine = make_engine()
SessionLocal = make_session_factory(engine)


def get_db() -> Generator[Session, None, None]:
    with SessionLocal() as session:
        yield session
