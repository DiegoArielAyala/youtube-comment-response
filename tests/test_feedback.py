"""Feedback loop: edit capture, profile refresh, versioning and revert
(plan §8.4; roadmap step 2.4).

Every test runs against the local database and a fake generator: no network,
no real Gemini call (project invariant).
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import cli
from app.ai import AIClient, GenerationResult
from app.clock import utcnow
from app.config import Settings
from app.enums import (
    CommentStatus,
    DraftCategory,
    DraftLength,
    StyleExampleSource,
    StyleProfileSource,
)
from app.models import (
    AuditLog,
    Channel,
    Comment,
    Draft,
    Run,
    StyleExample,
    StyleProfile,
    Video,
)
from app.style import (
    EditError,
    MissingActiveProfile,
    NoPreviousProfile,
    build_profile,
    record_edit,
    refresh_profile_if_due,
    revert_profile,
)

CHANNEL_ID = "UC_CHANNEL"
OTHER_AUTHOR = "UC_FAN"

PROFILE_JSON = {
    "languages": ["es"],
    "tone": "cercano y sarcástico",
    "formality": "informal",
    "humor": "ironía liviana",
    "length_distribution": {"short": 0.5, "medium": 0.4, "long": 0.1},
    "greetings": ["¡Hola!"],
    "sign_offs": ["nos vemos"],
    "fillers": ["che"],
    "punctuation": "pocos signos de exclamación",
    "emoji_palette": ["🔥", "👍"],
    "emoji_frequency": "ocasional",
    "does": ["responde con preguntas"],
    "avoids": ["nunca saluda dos veces"],
    "spam_policy": "ignora el spam sin responder",
    "emoji_only_policy": "responde con un emoji de la paleta",
    "examples": ["¡Buena onda!"],
}


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC).replace(
        tzinfo=None
    )


class FakeGenerator:
    """Replays scripted results and records every prompt it receives."""

    def __init__(self, *steps: object) -> None:
        self.calls: list[dict[str, object]] = []
        self._steps = steps

    def generate(self, *, prompt: str, model: str, max_output_tokens: int) -> object:
        self.calls.append({"prompt": prompt})
        step = self._steps[min(len(self.calls) - 1, len(self._steps) - 1)]
        if isinstance(step, Exception):
            raise step
        return step


def make_client(generator: FakeGenerator, settings: Settings | None = None) -> AIClient:
    return AIClient(settings or Settings(), generator)


def profiles(db: Session) -> list[StyleProfile]:
    return list(
        db.scalars(
            select(StyleProfile).where(StyleProfile.channel_id == CHANNEL_ID)
        ).all()
    )


def edited_examples(db: Session) -> list[StyleExample]:
    return list(
        db.scalars(
            select(StyleExample).where(
                StyleExample.channel_id == CHANNEL_ID,
                StyleExample.source == StyleExampleSource.EDITED,
            )
        ).all()
    )


def audit_rows(db: Session) -> list[AuditLog]:
    return list(db.scalars(select(AuditLog)).all())


@pytest.fixture()
def channel(db_session: Session) -> Channel:
    row = Channel(channel_id=CHANNEL_ID, title="Test Channel")
    db_session.add(row)
    db_session.flush()
    # comments reference videos (self-contained fixtures, plan §6)
    db_session.add(Video(video_id="vid-1", channel_id=CHANNEL_ID))
    db_session.commit()
    return row


@pytest.fixture()
def profile(db_session: Session, channel: Channel) -> StyleProfile:
    row = StyleProfile(
        channel_id=CHANNEL_ID,
        version=1,
        profile_json=PROFILE_JSON,
        source=StyleProfileSource.BOOTSTRAP,
        active=True,
    )
    db_session.add(row)
    db_session.commit()
    return row


def add_draft(
    db: Session,
    comment_id: str = "c-1",
    *,
    text: str = "borrador original",
    language: str | None = "es",
) -> Draft:
    db.add(
        Comment(
            comment_id=comment_id,
            thread_id="thread-1",
            parent_id=None,
            depth=0,
            video_id="vid-1",
            channel_id=CHANNEL_ID,
            author_channel_id=OTHER_AUTHOR,
            author_name="Someone",
            text="qué buen video",
            language=language,
            published_at=_dt("2026-12-01T00:00:00Z"),
            status=CommentStatus.DRAFTED,
        )
    )
    db.commit()
    draft = Draft(
        comment_id=comment_id,
        channel_id=CHANNEL_ID,
        model="gemini-3.5-flash",
        prompt_version="v1",
        text_original=text,
        category=DraftCategory.NORMAL,
        length=DraftLength.SHORT,
    )
    db.add(draft)
    db.commit()
    return draft


def add_edit(db: Session, *, created_at: datetime | None = None) -> None:
    """Seed one captured edit as ``record_edit`` would store it."""
    row = StyleExample(
        channel_id=CHANNEL_ID,
        text="respuesta corregida",
        source=StyleExampleSource.EDITED,
        language="es",
    )
    if created_at is not None:
        row.created_at = created_at
    db.add(row)
    db.commit()


def add_history_examples(db: Session, count: int) -> None:
    """Seed the bootstrap history a real channel would already have (§8.1)."""
    for index in range(count):
        db.add(
            StyleExample(
                channel_id=CHANNEL_ID,
                text=f"respuesta histórica {index}",
                source=StyleExampleSource.HISTORY,
                language="es",
            )
        )
    db.commit()


def age_profile(db: Session, days: int) -> None:
    """Backdate the active profile so the 7-day trigger can be tested."""
    active = db.scalar(
        select(StyleProfile).where(
            StyleProfile.channel_id == CHANNEL_ID, StyleProfile.active.is_(True)
        )
    )
    assert active is not None
    active.created_at = utcnow() - timedelta(days=days)
    db.commit()


# --- record_edit: captura de diffs -------------------------------------------


def test_record_edit_stores_the_diff_and_an_edited_example(
    db_session: Session, channel: Channel, profile: StyleProfile
) -> None:
    draft = add_draft(db_session)

    example = record_edit(db_session, draft, "  ¡Corregido!  ")

    assert draft.text_edited == "¡Corregido!"  # diff stored on the draft (§8.4)
    assert example.source is StyleExampleSource.EDITED
    assert example.text == "¡Corregido!"
    assert example.comment_id == draft.comment_id
    assert example.language == draft.language
    db_session.refresh(draft)
    assert draft.text_original == "borrador original"  # original is never touched


def test_record_edit_writes_an_audit_entry(
    db_session: Session, channel: Channel, profile: StyleProfile
) -> None:
    draft = add_draft(db_session)

    record_edit(db_session, draft, "otra versión")

    rows = audit_rows(db_session)
    assert len(rows) == 1
    assert rows[0].action == "edit"
    assert rows[0].entity == "draft"
    assert rows[0].entity_id == str(draft.id)


def test_record_edit_rejects_empty_text(
    db_session: Session, channel: Channel, profile: StyleProfile
) -> None:
    draft = add_draft(db_session)

    with pytest.raises(EditError, match="empty"):
        record_edit(db_session, draft, "   ")

    assert draft.text_edited is None
    assert edited_examples(db_session) == []


def test_record_edit_rejects_a_noop_edit(
    db_session: Session, channel: Channel, profile: StyleProfile
) -> None:
    draft = add_draft(db_session, text="igual que el original")

    with pytest.raises(EditError, match="unchanged"):
        record_edit(db_session, draft, "  igual que el original ")

    assert draft.text_edited is None
    assert edited_examples(db_session) == []


# --- refresh_profile_if_due: trigger por ediciones o días ---------------------


def test_refresh_is_not_due_below_the_threshold(
    db_session: Session, channel: Channel, profile: StyleProfile
) -> None:
    for _ in range(3):
        add_edit(db_session)
    generator = FakeGenerator(GenerationResult(text="no debería llamarse"))
    client = make_client(generator)

    result = refresh_profile_if_due(
        db_session, Settings(), client, channel_id=CHANNEL_ID
    )

    assert result is None
    assert generator.calls == []  # below the threshold: zero cost
    assert [row.version for row in profiles(db_session)] == [1]


def test_refresh_triggers_at_ten_edits(
    db_session: Session, channel: Channel, profile: StyleProfile
) -> None:
    age_profile(db_session, days=1)
    for _ in range(10):
        add_edit(db_session)
    generator = FakeGenerator(GenerationResult(text=json.dumps(PROFILE_JSON)))
    client = make_client(generator)

    new_profile = refresh_profile_if_due(
        db_session, Settings(), client, channel_id=CHANNEL_ID
    )

    assert new_profile is not None
    assert new_profile.version == 2
    assert new_profile.source is StyleProfileSource.EDITS
    assert new_profile.active is True
    stored = {row.version: row.active for row in profiles(db_session)}
    assert stored == {1: False, 2: True}
    # exactly one budgeted call (decision 1A/2A: counts against the caps)
    run = db_session.scalar(select(Run).where(Run.channel_id == CHANNEL_ID))
    assert run is not None and run.ai_calls == 1
    assert len(generator.calls) == 1


def test_refresh_triggers_after_seven_days_with_one_edit(
    db_session: Session, channel: Channel, profile: StyleProfile
) -> None:
    age_profile(db_session, days=8)
    add_history_examples(db_session, 10)  # bootstrap history already exists
    add_edit(db_session)
    generator = FakeGenerator(GenerationResult(text=json.dumps(PROFILE_JSON)))
    client = make_client(generator)

    new_profile = refresh_profile_if_due(
        db_session, Settings(), client, channel_id=CHANNEL_ID
    )

    assert new_profile is not None and new_profile.version == 2
    assert len(generator.calls) == 1


def test_refresh_never_calls_the_model_without_new_edits(
    db_session: Session, channel: Channel, profile: StyleProfile
) -> None:
    # 30 days old but nobody edited anything: recalculating would learn
    # nothing and still spend a free-tier call (cost invariant §2.2)
    age_profile(db_session, days=30)
    generator = FakeGenerator(GenerationResult(text="no debería llamarse"))
    client = make_client(generator)

    result = refresh_profile_if_due(
        db_session, Settings(), client, channel_id=CHANNEL_ID
    )

    assert result is None
    assert generator.calls == []
    assert db_session.scalar(select(func.count()).select_from(Run)) == 0


def test_edits_older_than_the_last_profile_version_do_not_count(
    db_session: Session, channel: Channel, profile: StyleProfile
) -> None:
    # an edit captured before the last version was generated was already
    # learned from and must not trigger a rebuild
    stale = _dt("2026-01-01T00:00:00Z")
    for _ in range(10):
        add_edit(db_session, created_at=stale)
    age_profile(db_session, days=1)
    generator = FakeGenerator(GenerationResult(text="no debería llamarse"))
    client = make_client(generator)

    result = refresh_profile_if_due(
        db_session, Settings(), client, channel_id=CHANNEL_ID
    )

    assert result is None
    assert generator.calls == []


def test_refresh_is_not_immediately_due_again_after_a_revert(
    db_session: Session, channel: Channel, profile: StyleProfile
) -> None:
    # regression: the refresh counts edits since the newest VERSION, so a
    # revert does not relearn the same edits and rebuild v2 right away
    age_profile(db_session, days=1)
    for _ in range(10):
        add_edit(db_session)
    generator = FakeGenerator(GenerationResult(text=json.dumps(PROFILE_JSON)))
    client = make_client(generator)

    refreshed = refresh_profile_if_due(
        db_session, Settings(), client, channel_id=CHANNEL_ID
    )
    assert refreshed is not None and refreshed.version == 2
    restored = revert_profile(db_session, channel_id=CHANNEL_ID)
    assert restored.version == 1

    second = FakeGenerator(GenerationResult(text="no debería llamarse"))
    result = refresh_profile_if_due(
        db_session, Settings(), make_client(second), channel_id=CHANNEL_ID
    )

    assert result is None
    assert second.calls == []
    assert {row.version: row.active for row in profiles(db_session)} == {
        1: True,
        2: False,
    }


def test_refresh_without_an_active_profile_fails(
    db_session: Session, channel: Channel
) -> None:
    generator = FakeGenerator()
    client = make_client(generator)

    with pytest.raises(MissingActiveProfile, match="style-bootstrap"):
        refresh_profile_if_due(
            db_session, Settings(), client, channel_id=CHANNEL_ID
        )

    assert generator.calls == []


def test_refresh_thresholds_come_from_settings() -> None:
    settings = Settings(style_refresh_edits=3, style_refresh_days=2)
    assert (settings.style_refresh_edits, settings.style_refresh_days) == (3, 2)


# --- revert_profile: versionado y revert --------------------------------------


def make_v2(db: Session, settings: Settings | None = None) -> StyleProfile:
    """Build an active v2 on top of the fixture's v1, like the job would."""
    add_history_examples(db, 10)  # bootstrap history the real channel has
    generator = FakeGenerator(GenerationResult(text=json.dumps(PROFILE_JSON)))
    return build_profile(
        db, settings or Settings(), make_client(generator), channel_id=CHANNEL_ID
    )


def test_revert_reactivates_the_previous_version(
    db_session: Session, channel: Channel, profile: StyleProfile
) -> None:
    second = make_v2(db_session)
    assert second.version == 2

    restored = revert_profile(db_session, channel_id=CHANNEL_ID)

    assert restored.version == 1
    assert restored.active is True
    assert restored.profile_json["tone"] == "cercano y sarcástico"
    stored = {row.version: row.active for row in profiles(db_session)}
    assert stored == {1: True, 2: False}
    # exactly one active row always (partial unique index, plan §6)
    assert sum(stored.values()) == 1
    # B1: revert is a flag swap, never a model call (zero cost)
    assert db_session.scalar(select(func.count()).select_from(Run)) == 1  # only v2


def test_revert_without_a_previous_version_fails(
    db_session: Session, channel: Channel, profile: StyleProfile
) -> None:
    with pytest.raises(NoPreviousProfile, match="v1"):
        revert_profile(db_session, channel_id=CHANNEL_ID)

    assert profile.active is True  # nothing changed


def test_revert_without_an_active_profile_fails(
    db_session: Session, channel: Channel
) -> None:
    with pytest.raises(MissingActiveProfile, match="active"):
        revert_profile(db_session, channel_id=CHANNEL_ID)


# --- CLI: python -m app.cli style-refresh / style-revert ----------------------


def test_style_refresh_prints_the_new_version_and_exits_zero(
    db_session: Session,
    channel: Channel,
    profile: StyleProfile,
    capsys: pytest.CaptureFixture,
) -> None:
    age_profile(db_session, days=1)
    for _ in range(10):
        add_edit(db_session)
    settings = Settings(youtube_channel_id=CHANNEL_ID)
    client = make_client(FakeGenerator(GenerationResult(text=json.dumps(PROFILE_JSON))))

    exit_code = cli.cmd_style_refresh(
        session=db_session, settings=settings, client=client
    )

    out = capsys.readouterr().out
    assert exit_code == 0
    assert "v2" in out
    assert profiles(db_session)[1].active is True


def test_style_refresh_prints_no_changes_when_not_due(
    db_session: Session,
    channel: Channel,
    profile: StyleProfile,
    capsys: pytest.CaptureFixture,
) -> None:
    settings = Settings(youtube_channel_id=CHANNEL_ID)
    generator = FakeGenerator()
    client = make_client(generator)

    exit_code = cli.cmd_style_refresh(
        session=db_session, settings=settings, client=client
    )

    out = capsys.readouterr().out
    assert exit_code == 0
    assert "sin cambios" in out
    assert generator.calls == []


def test_style_refresh_requires_a_channel_id(
    db_session: Session, capsys: pytest.CaptureFixture
) -> None:
    settings = Settings(youtube_channel_id="")

    exit_code = cli.cmd_style_refresh(session=db_session, settings=settings)

    err = capsys.readouterr().err
    assert exit_code == 1
    assert "YOUTUBE_CHANNEL_ID" in err


def test_style_revert_prints_the_restored_version_and_exits_zero(
    db_session: Session,
    channel: Channel,
    profile: StyleProfile,
    capsys: pytest.CaptureFixture,
) -> None:
    make_v2(db_session)
    settings = Settings(youtube_channel_id=CHANNEL_ID)

    exit_code = cli.cmd_style_revert(session=db_session, settings=settings)

    out = capsys.readouterr().out
    assert exit_code == 0
    assert "v1" in out
    assert profiles(db_session)[0].active is True


def test_style_revert_reports_a_missing_previous_version(
    db_session: Session,
    channel: Channel,
    profile: StyleProfile,
    capsys: pytest.CaptureFixture,
) -> None:
    settings = Settings(youtube_channel_id=CHANNEL_ID)

    exit_code = cli.cmd_style_revert(session=db_session, settings=settings)

    err = capsys.readouterr().err
    assert exit_code == 1
    assert "v1" in err


def test_both_commands_are_registered_in_the_parser() -> None:
    assert cli.main(["style-refresh", "--help"]) == 0
    assert cli.main(["style-revert", "--help"]) == 0
