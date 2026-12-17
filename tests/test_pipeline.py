import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.enums import CommentStatus
from app.models import Channel, Comment, Video
from app.pipeline import IngestStats, ingest_comments
from app.youtube import CommentNode, YouTubeClient
from tests.fakes.youtube import FakeYouTubeService

CHANNEL_ID = "UC_CHANNEL"
FIXTURES = Path(__file__).parent / "fixtures" / "youtube"


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC).replace(
        tzinfo=None
    )


def node(
    comment_id: str,
    *,
    thread_id: str,
    published: str,
    parent_id: str | None = None,
    depth: int = 0,
    video_id: str = "vid_001",
    author_channel_id: str = "UC_FAN",
    author_name: str = "Fan",
    text: str = "hello",
) -> CommentNode:
    return CommentNode(
        comment_id=comment_id,
        thread_id=thread_id,
        parent_id=parent_id,
        depth=depth,
        video_id=video_id,
        author_channel_id=author_channel_id,
        author_name=author_name,
        text=text,
        published_at=_dt(published),
    )


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture()
def channel(db_session: Session) -> Channel:
    row = Channel(channel_id=CHANNEL_ID, title="Test Channel")
    db_session.add(row)
    db_session.commit()
    return row


def baseline(db_session: Session) -> None:
    """Run the one-shot watermark baseline with a single old comment."""
    ingest_comments(
        db_session,
        [node("c_base", thread_id="t_base", published="2026-12-01T00:00:00Z")],
        channel_id=CHANNEL_ID,
    )


def statuses(db_session: Session) -> dict[str, CommentStatus]:
    rows = db_session.scalars(select(Comment)).all()
    return {row.comment_id: row.status for row in rows}


def row_for(db_session: Session, comment_id: str) -> Comment:
    row = db_session.scalar(select(Comment).where(Comment.comment_id == comment_id))
    assert row is not None, f"missing comment row: {comment_id}"
    return row


def comment_count(db_session: Session) -> int:
    return db_session.scalar(select(func.count()).select_from(Comment)) or 0


def test_missing_channel_raises(db_session: Session) -> None:
    with pytest.raises(ValueError, match="channel"):
        ingest_comments(
            db_session,
            [node("c1", thread_id="t1", published="2026-12-10T00:00:00Z")],
            channel_id="UC_NOPE",
        )


def test_empty_ingest_is_noop(db_session: Session, channel: Channel) -> None:
    stats = ingest_comments(db_session, [], channel_id=CHANNEL_ID)

    assert stats == IngestStats(total=0)
    assert channel.watermark_at is None
    assert channel.last_synced_at is not None


def test_baseline_ignores_all_history_and_sets_watermark(
    db_session: Session, channel: Channel
) -> None:
    nodes = [
        node("c_old", thread_id="t1", published="2026-12-01T00:00:00Z"),
        node(
            "c_reply",
            thread_id="t1",
            parent_id="c_old",
            depth=1,
            published="2026-12-02T00:00:00Z",
        ),
    ]

    stats = ingest_comments(db_session, nodes, channel_id=CHANNEL_ID)

    assert stats.inserted == 2
    assert stats.ignored == 2
    assert stats.new == 0
    assert stats.watermark_set is True
    assert statuses(db_session) == {
        "c_old": CommentStatus.IGNORED,
        "c_reply": CommentStatus.IGNORED,
    }
    assert channel.watermark_at == datetime(2026, 12, 2)


def test_post_watermark_comment_is_new_and_watermark_never_advances(
    db_session: Session, channel: Channel
) -> None:
    baseline(db_session)

    stats = ingest_comments(
        db_session,
        [node("c_fresh", thread_id="t1", published="2026-12-15T00:00:00Z")],
        channel_id=CHANNEL_ID,
    )

    assert stats.new == 1
    assert row_for(db_session, "c_fresh").status == CommentStatus.NEW
    assert channel.watermark_at == datetime(2026, 12, 1)


def test_own_comments_are_ignored(db_session: Session, channel: Channel) -> None:
    baseline(db_session)
    nodes = [
        node(
            "own_top",
            thread_id="t1",
            author_channel_id=CHANNEL_ID,
            published="2026-12-10T00:00:00Z",
        ),
        node(
            "fan_reply",
            thread_id="t1",
            parent_id="own_top",
            depth=1,
            published="2026-12-11T00:00:00Z",
        ),
    ]

    ingest_comments(db_session, nodes, channel_id=CHANNEL_ID)

    assert row_for(db_session, "own_top").status == CommentStatus.IGNORED
    # a reply directed at the youtuber with no later youtuber reply is processable
    assert row_for(db_session, "fan_reply").status == CommentStatus.NEW


def test_scope_excludes_third_party_replies_but_keeps_directed_ones(
    db_session: Session, channel: Channel
) -> None:
    baseline(db_session)
    nodes = [
        # thread 1: plain fan conversation
        node("fan_a", thread_id="t1", published="2026-12-10T00:00:00Z"),
        node(
            "fan_b",
            thread_id="t1",
            parent_id="fan_a",
            depth=1,
            published="2026-12-11T00:00:00Z",
        ),
        # thread 2: the youtuber joins the conversation
        node("fan_c", thread_id="t2", published="2026-12-10T00:00:00Z"),
        node(
            "ytr_reply",
            thread_id="t2",
            parent_id="fan_c",
            depth=1,
            author_channel_id=CHANNEL_ID,
            published="2026-12-11T00:00:00Z",
        ),
        node(
            "fan_d",
            thread_id="t2",
            parent_id="ytr_reply",
            depth=2,
            published="2026-12-12T00:00:00Z",
        ),
    ]

    ingest_comments(db_session, nodes, channel_id=CHANNEL_ID)

    got = statuses(db_session)
    assert got["fan_a"] == CommentStatus.NEW  # top-level
    assert got["fan_b"] == CommentStatus.IGNORED  # third -> third (scope decision)
    assert got["ytr_reply"] == CommentStatus.IGNORED  # own
    assert got["fan_d"] == CommentStatus.NEW  # directed at the youtuber
    assert got["fan_c"] == CommentStatus.IGNORED  # youtuber already replied in thread


def test_youtuber_reply_sets_flag_at_insert(
    db_session: Session, channel: Channel
) -> None:
    baseline(db_session)
    nodes = [
        node("fan", thread_id="t1", published="2026-12-10T00:00:00Z"),
        node(
            "ytr",
            thread_id="t1",
            parent_id="fan",
            depth=1,
            author_channel_id=CHANNEL_ID,
            published="2026-12-11T00:00:00Z",
        ),
    ]

    ingest_comments(db_session, nodes, channel_id=CHANNEL_ID)

    fan = row_for(db_session, "fan")
    assert fan.status == CommentStatus.IGNORED
    assert fan.youtube_reply_exists is True
    assert row_for(db_session, "ytr").youtube_reply_exists is False


def test_reingest_is_idempotent(db_session: Session, channel: Channel) -> None:
    baseline(db_session)
    fresh = [node("c_fresh", thread_id="t1", published="2026-12-15T00:00:00Z")]
    ingest_comments(db_session, fresh, channel_id=CHANNEL_ID)

    stats = ingest_comments(db_session, fresh, channel_id=CHANNEL_ID)

    assert stats.inserted == 0
    assert stats.existing == 1
    assert stats.flipped == 0
    assert row_for(db_session, "c_fresh").status == CommentStatus.NEW
    assert comment_count(db_session) == 2  # baseline + fresh, no duplicates


def test_existing_new_flips_to_ignored_when_youtuber_replies_later(
    db_session: Session, channel: Channel
) -> None:
    baseline(db_session)
    fan = node("fan", thread_id="t1", published="2026-12-10T00:00:00Z")
    ingest_comments(db_session, [fan], channel_id=CHANNEL_ID)
    assert row_for(db_session, "fan").status == CommentStatus.NEW

    ytr = node(
        "ytr",
        thread_id="t1",
        parent_id="fan",
        depth=1,
        author_channel_id=CHANNEL_ID,
        published="2026-12-11T00:00:00Z",
    )
    stats = ingest_comments(db_session, [fan, ytr], channel_id=CHANNEL_ID)

    assert stats.flipped == 1
    row = row_for(db_session, "fan")
    assert row.status == CommentStatus.IGNORED
    assert row.youtube_reply_exists is True
    assert comment_count(db_session) == 3  # baseline + fan + ytr, fan not duplicated


def test_duplicate_nodes_in_batch_are_inserted_once(
    db_session: Session, channel: Channel
) -> None:
    baseline(db_session)
    dup = node("dup", thread_id="t1", published="2026-12-15T00:00:00Z")

    stats = ingest_comments(db_session, [dup, dup], channel_id=CHANNEL_ID)

    assert stats.inserted == 1
    assert comment_count(db_session) == 2  # baseline + dup


def test_resolved_comment_never_reappears(
    db_session: Session, channel: Channel
) -> None:
    baseline(db_session)
    fan = node("fan", thread_id="t1", published="2026-12-10T00:00:00Z")
    ingest_comments(db_session, [fan], channel_id=CHANNEL_ID)
    row = row_for(db_session, "fan")
    row.status = CommentStatus.RESOLVED
    db_session.commit()

    ytr = node(
        "ytr",
        thread_id="t1",
        parent_id="fan",
        depth=1,
        author_channel_id=CHANNEL_ID,
        published="2026-12-11T00:00:00Z",
    )
    ingest_comments(db_session, [fan, ytr], channel_id=CHANNEL_ID)

    assert row_for(db_session, "fan").status == CommentStatus.RESOLVED


def test_child_first_order_still_satisfies_foreign_keys(
    db_session: Session, channel: Channel
) -> None:
    baseline(db_session)
    reply = node(
        "reply", thread_id="t1", parent_id="top", depth=1, published="2026-12-11T00:00:00Z"
    )
    top = node("top", thread_id="t1", published="2026-12-10T00:00:00Z")

    # reversed on purpose: FK (parent_id) must not depend on caller ordering
    ingest_comments(db_session, [reply, top], channel_id=CHANNEL_ID)

    assert row_for(db_session, "reply").parent_id == "top"
    assert row_for(db_session, "top").parent_id is None


def test_videos_are_upserted_once_per_video(
    db_session: Session, channel: Channel
) -> None:
    baseline(db_session)  # vid_001
    ingest_comments(
        db_session,
        [node("c1", thread_id="t1", video_id="vid_001", published="2026-12-15T00:00:00Z")],
        channel_id=CHANNEL_ID,
    )
    ingest_comments(
        db_session,
        [node("c2", thread_id="t2", video_id="vid_002", published="2026-12-15T00:00:00Z")],
        channel_id=CHANNEL_ID,
    )

    videos = db_session.scalars(select(Video)).all()
    assert sorted(video.video_id for video in videos) == ["vid_001", "vid_002"]
    assert all(video.channel_id == CHANNEL_ID for video in videos)


def _fixture_service() -> FakeYouTubeService:
    return FakeYouTubeService(
        thread_pages=[load_fixture("threads_page_1"), load_fixture("threads_page_2")],
        replies_pages={
            "thr_A": [
                load_fixture("replies_thr_A_page_1"),
                load_fixture("replies_thr_A_page_2"),
            ],
            "rA1": [load_fixture("replies_rA1")],
            "rA1_nested": [load_fixture("replies_empty")],
            "rA2": [load_fixture("replies_empty")],
            "thr_B": [load_fixture("replies_empty")],
            "thr_C": [load_fixture("replies_thr_C")],
            "rC1": [load_fixture("replies_empty")],
        },
    )


def _thread_d() -> dict:
    return {
        "id": "thr_D",
        "snippet": {
            "videoId": "vid_001",
            "topLevelComment": {
                "id": "thr_D",
                "snippet": {
                    "authorChannelId": {"value": "UC_FAN_7"},
                    "authorDisplayName": "Fan Seven",
                    "textOriginal": "Brand new comment",
                    "publishedAt": "2026-12-13T09:00:00Z",
                },
            },
            "totalReplyCount": 0,
        },
    }


def test_end_to_end_fixtures_baseline_then_only_new_is_processed(
    db_session: Session, channel: Channel
) -> None:
    service = _fixture_service()
    client = YouTubeClient(service, channel_id=CHANNEL_ID)

    first = ingest_comments(db_session, client.fetch_tree(), channel_id=CHANNEL_ID)

    assert first.inserted == 7
    assert first.new == 0
    assert first.watermark_set is True
    assert set(statuses(db_session).values()) == {CommentStatus.IGNORED}
    assert channel.watermark_at == datetime(2026, 12, 11, 10, 5)

    # a genuinely new comment arrives on a later run
    service.thread_pages[1] = {**service.thread_pages[1], "nextPageToken": "2"}
    service.thread_pages.append({"items": [_thread_d()]})
    service.replies_pages["thr_D"] = [{"items": []}]

    second = ingest_comments(db_session, client.fetch_tree(), channel_id=CHANNEL_ID)

    assert second.inserted == 1
    assert second.new == 1
    got = statuses(db_session)
    assert len(got) == 8
    assert got["thr_D"] == CommentStatus.NEW
    assert got["thr_A"] == CommentStatus.IGNORED
    assert channel.watermark_at == datetime(2026, 12, 11, 10, 5)  # never advances
