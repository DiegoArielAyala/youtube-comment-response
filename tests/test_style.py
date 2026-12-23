"""Style bootstrap (plan §8.1–§8.2; roadmap step 2.2).

Every test runs against the local database and a fake generator: no network,
no real Gemini call (project invariant).
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import cli
from app.ai import AIClient, GenerationResult
from app.config import Settings
from app.enums import CommentStatus, StyleExampleSource, StyleProfileSource
from app.models import Channel, Comment, Run, StyleExample, StyleProfile, Video
from app.style import (
    InsufficientStyleHistory,
    ProfileGenerationError,
    build_profile,
    extract_history,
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


def add_comment(
    db: Session,
    comment_id: str,
    *,
    author: str = OTHER_AUTHOR,
    parent_id: str | None = None,
    text: str = "respuesta",
    published: str = "2026-12-01T00:00:00Z",
) -> Comment:
    row = Comment(
        comment_id=comment_id,
        thread_id="thread-1",
        parent_id=parent_id,
        depth=1 if parent_id else 0,
        video_id="vid-1",
        channel_id=CHANNEL_ID,
        author_channel_id=author,
        author_name="Someone",
        text=text,
        published_at=_dt(published),
        status=CommentStatus.IGNORED,
    )
    db.add(row)
    db.commit()
    return row


@pytest.fixture()
def channel(db_session: Session) -> Channel:
    row = Channel(channel_id=CHANNEL_ID, title="Test Channel")
    db_session.add(row)
    db_session.flush()
    # comments reference videos (self-contained fixtures, plan §6)
    db_session.add(Video(video_id="vid-1", channel_id=CHANNEL_ID))
    db_session.commit()
    return row


def example_ids(db: Session) -> set[str]:
    rows = db.scalars(select(StyleExample.comment_id)).all()
    return {value for value in rows if value is not None}


def test_extracts_only_the_channels_own_replies(db_session: Session, channel: Channel) -> None:
    add_comment(db_session, "top-fan")  # third-party top-level: not a reply
    add_comment(db_session, "top-own", author=CHANNEL_ID)  # own top-level: not a reply
    add_comment(db_session, "reply-own", author=CHANNEL_ID, parent_id="top-fan")
    add_comment(db_session, "reply-fan", parent_id="top-fan")  # third-party reply

    inserted = extract_history(db_session, CHANNEL_ID, settings=Settings())

    assert inserted == 1
    assert example_ids(db_session) == {"reply-own"}


def test_extraction_keeps_the_newest_examples_at_the_cap(
    db_session: Session, channel: Channel
) -> None:
    base = _dt("2026-12-01T00:00:00Z")
    add_comment(db_session, "top-fan")
    for index in range(5):
        stamp = (base + timedelta(days=index)).isoformat() + "+00:00"
        add_comment(
            db_session,
            f"reply-{index}",
            author=CHANNEL_ID,
            parent_id="top-fan",
            published=stamp,
        )
    settings = Settings(style_bootstrap_max_examples=3)

    inserted = extract_history(db_session, CHANNEL_ID, settings=settings)

    # the three newest replies are kept; reply-0 and reply-1 are over the cap
    assert inserted == 3
    assert example_ids(db_session) == {"reply-2", "reply-3", "reply-4"}


def test_extraction_is_idempotent(db_session: Session, channel: Channel) -> None:
    add_comment(db_session, "top-fan")
    add_comment(db_session, "reply-own", author=CHANNEL_ID, parent_id="top-fan")

    first = extract_history(db_session, CHANNEL_ID, settings=Settings())
    second = extract_history(db_session, CHANNEL_ID, settings=Settings())

    assert (first, second) == (1, 0)
    assert example_ids(db_session) == {"reply-own"}


def test_extraction_with_no_history_inserts_nothing(
    db_session: Session, channel: Channel
) -> None:
    inserted = extract_history(db_session, CHANNEL_ID, settings=Settings())

    assert inserted == 0
    assert example_ids(db_session) == set()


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


def make_history(db: Session, count: int) -> None:
    """Seed ``count`` of the channel's own replies as history examples."""
    add_comment(db, "top-fan")
    for index in range(count):
        add_comment(
            db,
            f"reply-{index}",
            author=CHANNEL_ID,
            parent_id="top-fan",
            text=f"respuesta {index}",
            published=f"2026-12-{1 + index % 27:02d}T00:00:00Z",
        )


def profiles(db: Session) -> list[StyleProfile]:
    return list(
        db.scalars(
            select(StyleProfile).where(StyleProfile.channel_id == CHANNEL_ID)
        ).all()
    )


def test_build_profile_requires_enough_history(
    db_session: Session, channel: Channel
) -> None:
    make_history(db_session, 9)
    generator = FakeGenerator(GenerationResult(text=json.dumps(PROFILE_JSON)))
    client = AIClient(Settings(), generator)

    with pytest.raises(InsufficientStyleHistory):
        build_profile(db_session, Settings(), client, channel_id=CHANNEL_ID)

    assert generator.calls == []
    assert profiles(db_session) == []


def test_build_profile_creates_active_v1_and_counts_the_call(
    db_session: Session, channel: Channel
) -> None:
    make_history(db_session, 12)
    generator = FakeGenerator(GenerationResult(text=json.dumps(PROFILE_JSON)))
    client = AIClient(Settings(), generator)

    profile = build_profile(db_session, Settings(), client, channel_id=CHANNEL_ID)

    assert profile.version == 1
    assert profile.active is True
    assert profile.source is StyleProfileSource.BOOTSTRAP
    assert profile.profile_json["tone"] == "cercano y sarcástico"
    prompt = str(generator.calls[0]["prompt"])
    assert "analista de estilos" in prompt  # fixed server-side instructions
    assert "<ejemplos>" in prompt and "respuesta 0" in prompt  # examples as data
    # the single call counted against the free-tier budget (decision 1A)
    run = db_session.scalar(select(Run).where(Run.channel_id == CHANNEL_ID))
    assert run is not None and run.ai_calls == 1


def test_build_profile_reuses_previously_stored_examples(
    db_session: Session, channel: Channel
) -> None:
    for index in range(10):
        db_session.add(
            StyleExample(
                channel_id=CHANNEL_ID,
                text=f"manual {index}",
                source=StyleExampleSource.MANUAL,
            )
        )
    db_session.commit()
    generator = FakeGenerator(GenerationResult(text=json.dumps(PROFILE_JSON)))
    client = AIClient(Settings(), generator)

    profile = build_profile(db_session, Settings(), client, channel_id=CHANNEL_ID)

    assert profile.active is True
    prompt = str(generator.calls[0]["prompt"])
    assert "manual 9" in prompt


def test_regenerate_creates_v2_and_deactivates_v1(
    db_session: Session, channel: Channel
) -> None:
    make_history(db_session, 12)
    generator = FakeGenerator(GenerationResult(text=json.dumps(PROFILE_JSON)))
    client = AIClient(Settings(), generator)

    first = build_profile(db_session, Settings(), client, channel_id=CHANNEL_ID)
    second = build_profile(db_session, Settings(), client, channel_id=CHANNEL_ID)

    assert (first.version, second.version) == (1, 2)
    stored = {row.version: row.active for row in profiles(db_session)}
    assert stored == {1: False, 2: True}


def test_invalid_json_from_the_model_saves_no_profile(
    db_session: Session, channel: Channel
) -> None:
    make_history(db_session, 12)
    generator = FakeGenerator(GenerationResult(text="esto no es un json"))
    client = AIClient(Settings(), generator)

    with pytest.raises(ProfileGenerationError):
        build_profile(db_session, Settings(), client, channel_id=CHANNEL_ID)

    assert profiles(db_session) == []
    # the call really happened: it still counts against the daily budget
    run = db_session.scalar(select(Run).where(Run.channel_id == CHANNEL_ID))
    assert run is not None and run.ai_calls == 1


def test_missing_fields_are_rejected(
    db_session: Session, channel: Channel
) -> None:
    make_history(db_session, 12)
    incomplete = {key: value for key, value in PROFILE_JSON.items() if key != "tone"}
    generator = FakeGenerator(GenerationResult(text=json.dumps(incomplete)))
    client = AIClient(Settings(), generator)

    with pytest.raises(ProfileGenerationError, match="tone"):
        build_profile(db_session, Settings(), client, channel_id=CHANNEL_ID)

    assert profiles(db_session) == []


def test_dict_punctuation_from_the_model_is_coerced_to_text(
    db_session: Session, channel: Channel
) -> None:
    # the live model returns structured punctuation; the profile must store text
    make_history(db_session, 12)
    structured = {
        **PROFILE_JSON,
        "punctuation": {"exclamation": "frecuente", "notes": "omite tildes"},
    }
    generator = FakeGenerator(GenerationResult(text=json.dumps(structured)))
    client = AIClient(Settings(), generator)

    profile = build_profile(db_session, Settings(), client, channel_id=CHANNEL_ID)

    stored = profile.profile_json["punctuation"]
    assert isinstance(stored, str)
    assert "exclamation" in stored and "omite tildes" in stored


def test_json_wrapped_in_code_fences_is_accepted(
    db_session: Session, channel: Channel
) -> None:
    make_history(db_session, 12)
    fenced = f"```json\n{json.dumps(PROFILE_JSON)}\n```"
    generator = FakeGenerator(GenerationResult(text=fenced))
    client = AIClient(Settings(), generator)

    profile = build_profile(db_session, Settings(), client, channel_id=CHANNEL_ID)

    assert profile.profile_json["tone"] == "cercano y sarcástico"


def test_style_bootstrap_prints_the_profile_and_exits_zero(
    db_session: Session,
    channel: Channel,
    capsys: pytest.CaptureFixture,
) -> None:
    make_history(db_session, 12)
    generator = FakeGenerator(GenerationResult(text=json.dumps(PROFILE_JSON)))
    settings = Settings(youtube_channel_id=CHANNEL_ID)
    client = AIClient(settings, generator)

    exit_code = cli.cmd_style_bootstrap(
        session=db_session, settings=settings, client=client
    )

    out = capsys.readouterr().out
    assert exit_code == 0
    assert "cercano y sarcástico" in out  # legible: the profile is printed
    assert "v1" in out
    assert profiles(db_session)[0].active is True


def test_style_bootstrap_reports_insufficient_history(
    db_session: Session,
    channel: Channel,
    capsys: pytest.CaptureFixture,
) -> None:
    generator = FakeGenerator()
    settings = Settings(youtube_channel_id=CHANNEL_ID)
    client = AIClient(settings, generator)

    exit_code = cli.cmd_style_bootstrap(
        session=db_session, settings=settings, client=client
    )

    err = capsys.readouterr().err
    assert exit_code == 1
    assert "10" in err
    assert generator.calls == []  # no model call without enough examples


def test_style_bootstrap_requires_a_channel_id(
    db_session: Session, capsys: pytest.CaptureFixture
) -> None:
    settings = Settings(youtube_channel_id="")

    exit_code = cli.cmd_style_bootstrap(session=db_session, settings=settings)

    err = capsys.readouterr().err
    assert exit_code == 1
    assert "YOUTUBE_CHANNEL_ID" in err


def test_style_bootstrap_is_registered_in_the_parser() -> None:
    assert cli.main(["style-bootstrap", "--help"]) == 0
