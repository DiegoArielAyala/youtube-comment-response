"""Schema tests for the SQLite data model (Phase 0.3).

These tests use raw SQL so they only depend on the schema itself, not on the
ORM classes. They must fail before the tables exist.
"""

from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError

from alembic import command
from app.db import Base, make_engine

EXPECTED_TABLES = {
    "audit_log",
    "approval_tokens",
    "channels",
    "comments",
    "decisions",
    "drafts",
    "runs",
    "settings",
    "style_examples",
    "style_profiles",
    "videos",
}

TS = "2026-12-10 00:00:00"

INSERT_CHANNEL = text(
    "INSERT INTO channels (channel_id, title) VALUES (:channel_id, 'Test channel')"
)

INSERT_VIDEO = text(
    """
    INSERT INTO videos (video_id, channel_id, comments_disabled)
    VALUES (:video_id, :channel_id, 0)
    """
)

INSERT_COMMENT = text(
    """
    INSERT INTO comments (
        comment_id, thread_id, parent_id, depth, video_id, channel_id,
        author_channel_id, author_name, text, published_at, status, fetched_at
    )
    VALUES (
        :comment_id, :thread_id, NULL, 0, :video_id, :channel_id,
        'UC_author', 'Author', 'hello', :published_at, 'new', :fetched_at
    )
    """
)

INSERT_DRAFT = text(
    """
    INSERT INTO drafts (
        comment_id, channel_id, model, prompt_version, text_original,
        category, length, created_at
    )
    VALUES (
        :comment_id, :channel_id, 'gemini', 'v1', 'original',
        'normal', 'short', :created_at
    )
    """
)

INSERT_STYLE_PROFILE = text(
    """
    INSERT INTO style_profiles (channel_id, version, profile_json, source, active)
    VALUES (:channel_id, :version, '{}', 'bootstrap', 1)
    """
)

INSERT_APPROVAL_TOKEN = text(
    """
    INSERT INTO approval_tokens (
        draft_id, channel_id, action, token_hash, expires_at, created_at
    )
    VALUES (1, 'UC_test', 'publish', :token_hash, '2026-12-11 00:00:00', :created_at)
    """
)


def _seed_channel(connection: Connection, channel_id: str = "UC_test") -> None:
    connection.execute(INSERT_CHANNEL, {"channel_id": channel_id})


def _seed_video(connection: Connection, video_id: str = "vid1") -> None:
    connection.execute(INSERT_VIDEO, {"video_id": video_id, "channel_id": "UC_test"})


def _seed_comment(connection: Connection, comment_id: str, video_id: str = "vid1") -> None:
    connection.execute(
        INSERT_COMMENT,
        {
            "comment_id": comment_id,
            "thread_id": comment_id,
            "video_id": video_id,
            "channel_id": "UC_test",
            "published_at": TS,
            "fetched_at": TS,
        },
    )


def _seed_draft(connection: Connection, comment_id: str = "c1") -> None:
    connection.execute(
        INSERT_DRAFT,
        {"comment_id": comment_id, "channel_id": "UC_test", "created_at": TS},
    )


def test_metadata_contains_all_expected_tables() -> None:
    assert set(Base.metadata.tables) == EXPECTED_TABLES


def test_all_tables_are_created_in_sqlite(db_engine: Engine) -> None:
    inspector = inspect(db_engine)

    assert set(inspector.get_table_names()) == EXPECTED_TABLES


def test_comments_comment_id_is_unique(db_engine: Engine) -> None:
    with db_engine.begin() as conn:
        _seed_channel(conn)
        _seed_video(conn)
        _seed_comment(conn, "c1")

    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        _seed_comment(conn, "c1")


def test_drafts_comment_id_is_unique(db_engine: Engine) -> None:
    with db_engine.begin() as conn:
        _seed_channel(conn)
        _seed_video(conn)
        _seed_comment(conn, "c1")
        _seed_draft(conn)

    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        _seed_draft(conn)


def test_foreign_keys_are_enforced(db_engine: Engine) -> None:
    with db_engine.begin() as conn:
        _seed_channel(conn)

    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        _seed_comment(conn, "c1", video_id="missing_video")


def test_comment_status_rejects_invalid_values(db_engine: Engine) -> None:
    with db_engine.begin() as conn:
        _seed_channel(conn)
        _seed_video(conn)

    invalid_status = text(
        """
        INSERT INTO comments (
            comment_id, thread_id, parent_id, depth, video_id, channel_id,
            author_channel_id, author_name, text, published_at, status, fetched_at
        )
        VALUES (
            'c1', 'c1', NULL, 0, 'vid1', 'UC_test',
            'UC_author', 'Author', 'hello', :published_at, 'bogus', :fetched_at
        )
        """
    )

    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(invalid_status, {"published_at": TS, "fetched_at": TS})


def test_only_one_active_style_profile_per_channel(db_engine: Engine) -> None:
    with db_engine.begin() as conn:
        _seed_channel(conn)
        conn.execute(INSERT_STYLE_PROFILE, {"channel_id": "UC_test", "version": 1})

    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(INSERT_STYLE_PROFILE, {"channel_id": "UC_test", "version": 2})


def test_approval_token_hash_is_unique(db_engine: Engine) -> None:
    with db_engine.begin() as conn:
        _seed_channel(conn)
        _seed_video(conn)
        _seed_comment(conn, "c1")
        _seed_draft(conn)
        conn.execute(INSERT_APPROVAL_TOKEN, {"token_hash": "hash1", "created_at": TS})

    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(INSERT_APPROVAL_TOKEN, {"token_hash": "hash1", "created_at": TS})


def test_run_counters_default_to_zero(db_engine: Engine) -> None:
    with db_engine.begin() as conn:
        _seed_channel(conn)
        conn.execute(text("INSERT INTO runs (channel_id) VALUES ('UC_test')"))

    with db_engine.begin() as conn:
        row = conn.execute(
            text(
                "SELECT threads_scanned, new_comments, drafts_created, "
                "emails_sent, ai_calls FROM runs WHERE channel_id = 'UC_test'"
            )
        ).one()

    assert tuple(row) == (0, 0, 0, 0, 0)


def test_comments_indexes_cover_query_paths(db_engine: Engine) -> None:
    inspector = inspect(db_engine)
    indexed_columns = {tuple(index["column_names"]) for index in inspector.get_indexes("comments")}

    assert ("channel_id", "status") in indexed_columns
    assert ("video_id",) in indexed_columns
    assert ("thread_id",) in indexed_columns
    assert ("published_at",) in indexed_columns


def test_alembic_migration_matches_models(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[1]
    database_url = f"sqlite:///{tmp_path / 'migrated.db'}"

    alembic_config = Config(str(project_root / "alembic.ini"))
    alembic_config.set_main_option("script_location", str(project_root / "alembic"))
    alembic_config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(alembic_config, "head")

    engine = make_engine(database_url)
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(connection)
            diffs = compare_metadata(context, Base.metadata)
    finally:
        engine.dispose()

    assert diffs == []
