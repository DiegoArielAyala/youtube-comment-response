"""Comment ingestion: persistence, filters, dedup and watermark (plan §4/§6/§7.1).

Decisions recorded in PLAN.md:
- Watermark is a one-shot baseline: set once to the newest comment and never
  advanced afterwards (dedup by comment_id is what prevents reprocessing).
- Scope: top-level comments plus replies directed at the youtuber (parent
  authored by the channel); third-party-to-third-party replies are ignored.
"""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.clock import utcnow
from app.db import Base, failed_unique_constraints, replay_on_lock
from app.enums import CommentStatus
from app.models import Channel, Comment, Video
from app.youtube import CommentNode

# A concurrent run of this job can commit a row we had already read as absent.
# Only those two constraints may be treated as that race and replayed; anything
# else (a dangling FK, a NOT NULL, a constraint this path never writes) is a
# bug and must surface on the first attempt.
MAX_INGEST_ATTEMPTS = 2
EXPECTED_INGEST_CONFLICTS = frozenset({"comments.comment_id", "videos.video_id"})


@dataclass(frozen=True)
class IngestStats:
    """Counters for one ``ingest_comments`` run."""

    total: int = 0
    inserted: int = 0
    new: int = 0
    ignored: int = 0
    existing: int = 0
    flipped: int = 0
    watermark_set: bool = False


def ingest_comments(
    session: Session, nodes: Sequence[CommentNode], channel_id: str
) -> IngestStats:
    """Persist a fetched comment tree, applying filters and dedup.

    Commits atomically: watermark, video upserts and comment rows land together.

    Two independent policies protect this run and both replay it from the top
    against fresh rows:

    - a concurrent run committing the same ``comment_id`` between our read and
      our insert — only for the constraints in ``EXPECTED_INGEST_CONFLICTS``;
    - a busy database (``SQLITE_BUSY``), replayed with a short delay a bounded
      number of times (see ``app.db.replay_on_lock``).

    Neither policy can ever repeat a call to YouTube, Gemini or SMTP: the body
    of a run is local database work only.
    """
    return replay_on_lock(
        session, lambda: _ingest_replaying_conflicts(session, nodes, channel_id)
    )


def _ingest_replaying_conflicts(
    session: Session, nodes: Sequence[CommentNode], channel_id: str
) -> IngestStats:
    """Replay once when a concurrent writer wins the unique-constraint race."""
    attempt = 0
    while True:
        attempt += 1
        try:
            return _ingest_once(session, nodes, channel_id)
        except IntegrityError as exc:
            if attempt >= MAX_INGEST_ATTEMPTS or not _is_expected_conflict(exc):
                raise
            session.rollback()


def _ingest_once(
    session: Session, nodes: Sequence[CommentNode], channel_id: str
) -> IngestStats:
    """Read, decide and commit one time; the caller owns the retry policy."""
    channel = session.scalar(select(Channel).where(Channel.channel_id == channel_id))
    if channel is None:
        raise ValueError(f"channel not found: {channel_id}")

    stats = IngestStats(total=len(nodes))
    watermark, stats = _apply_baseline(session, channel, nodes, stats)
    channel.last_synced_at = utcnow()

    nodes_by_id = {node.comment_id: node for node in nodes}
    replied_at = _youtuber_replies_by_thread(nodes, channel_id)
    existing = {
        row.comment_id: row
        for row in session.scalars(
            select(Comment).where(Comment.comment_id.in_(list(nodes_by_id)))
        )
    }
    _upsert_videos(session, nodes, channel_id)

    inserted = new = ignored = flipped = 0
    # depth ascending guarantees parents land before children (self-FK), so the
    # caller may hand over nodes in any order; values() dedups repeated nodes.
    for node in sorted(nodes_by_id.values(), key=lambda item: item.depth):
        youtuber_replied = any(
            stamp > node.published_at for stamp in replied_at.get(node.thread_id, ())
        )
        row = existing.get(node.comment_id)
        if row is not None:
            # never re-insert; only a still-`new` comment gets demoted when the
            # youtuber answers it by hand after we already queued it
            if row.status == CommentStatus.NEW and youtuber_replied:
                row.status = CommentStatus.IGNORED
                row.youtube_reply_exists = True
                flipped += 1
            continue

        status = _initial_status(
            node,
            channel_id=channel_id,
            youtuber_replied=youtuber_replied,
            watermark=watermark,
            nodes_by_id=nodes_by_id,
            existing=existing,
        )
        session.add(
            Comment(
                comment_id=node.comment_id,
                thread_id=node.thread_id,
                parent_id=node.parent_id,
                depth=node.depth,
                video_id=node.video_id,
                channel_id=channel_id,
                author_channel_id=node.author_channel_id,
                author_name=node.author_name,
                text=node.text,
                published_at=node.published_at,
                status=status,
                youtube_reply_exists=youtuber_replied,
            )
        )
        inserted += 1
        if status is CommentStatus.NEW:
            new += 1
        else:
            ignored += 1

    session.commit()
    return replace(
        stats,
        inserted=inserted,
        new=new,
        ignored=ignored,
        existing=len(existing),
        flipped=flipped,
    )


def _apply_baseline(
    session: Session,
    channel: Channel,
    nodes: Sequence[CommentNode],
    stats: IngestStats,
) -> tuple[datetime | None, IngestStats]:
    """Set the one-shot watermark on the first run (everything older is ignored).

    The write is a single conditional UPDATE, so two first runs racing each
    other can never move the watermark backwards: the newest value wins and the
    losing writer adopts it instead of overwriting it.
    """
    if channel.watermark_at is not None:
        return channel.watermark_at, stats
    if not nodes:
        return None, stats
    watermark = max(node.published_at for node in nodes)
    result = session.execute(
        update(Channel)
        .where(
            Channel.channel_id == channel.channel_id,
            or_(Channel.watermark_at.is_(None), Channel.watermark_at < watermark),
        )
        .values(watermark_at=watermark)
    )
    # Mirror whichever value won into the identity map: the later flush of
    # last_synced_at must not write back a stale watermark.
    session.refresh(channel)
    if result.rowcount == 0:
        return channel.watermark_at, stats  # a concurrent baseline won the race
    return channel.watermark_at, replace(stats, watermark_set=True)


def _youtuber_replies_by_thread(
    nodes: Sequence[CommentNode], channel_id: str
) -> dict[str, list[datetime]]:
    stamps: dict[str, list[datetime]] = defaultdict(list)
    for node in nodes:
        if node.author_channel_id == channel_id:
            stamps[node.thread_id].append(node.published_at)
    return stamps


def _upsert_videos(
    session: Session, nodes: Sequence[CommentNode], channel_id: str
) -> None:
    video_ids = list(dict.fromkeys(node.video_id for node in nodes))
    if not video_ids:
        return
    known = set(
        session.scalars(select(Video.video_id).where(Video.video_id.in_(video_ids)))
    )
    for video_id in video_ids:
        if video_id not in known:
            session.add(Video(video_id=video_id, channel_id=channel_id))
    # explicit flush: comments reference videos and autoflush is disabled
    session.flush()


def _initial_status(
    node: CommentNode,
    *,
    channel_id: str,
    youtuber_replied: bool,
    watermark: datetime | None,
    nodes_by_id: dict[str, CommentNode],
    existing: dict[str, Comment],
) -> CommentStatus:
    if node.author_channel_id == channel_id:
        return CommentStatus.IGNORED  # own comment (invariant: never email yourself)
    if not _in_scope(node, channel_id, nodes_by_id, existing):
        return CommentStatus.IGNORED  # reply between third parties (plan §3 scope)
    if watermark is not None and node.published_at <= watermark:
        return CommentStatus.IGNORED  # baseline history or pre-watermark straggler
    if youtuber_replied:
        return CommentStatus.IGNORED  # already answered by hand in the thread
    return CommentStatus.NEW


def _in_scope(
    node: CommentNode,
    channel_id: str,
    nodes_by_id: dict[str, CommentNode],
    existing: dict[str, Comment],
) -> bool:
    """Top-level, or a reply whose parent comment is authored by the youtuber."""
    if node.parent_id is None:
        return True
    parent = nodes_by_id.get(node.parent_id)
    if parent is not None:
        return parent.author_channel_id == channel_id
    row = existing.get(node.parent_id)
    if row is not None:
        return row.author_channel_id == channel_id
    return False  # unknown parent: conservative, never email on a guess


def _is_expected_conflict(exc: IntegrityError) -> bool:
    """True only for the unique constraints this ingest can legitimately race on.

    The failing constraint has to be both allowed by ``EXPECTED_INGEST_CONFLICTS``
    and a real unique column of our schema, so a drifted allowlist entry can
    never silently turn a bug into a replay.
    """
    failed = failed_unique_constraints(exc)
    if not failed or not failed <= EXPECTED_INGEST_CONFLICTS:
        return False
    return all(_is_unique_column(spec) for spec in failed)


def _is_unique_column(spec: str) -> bool:
    table_name, _, column_name = spec.partition(".")
    table = Base.metadata.tables.get(table_name)
    if table is None or column_name not in table.c:
        return False
    column = table.c[column_name]
    return bool(column.unique or column.primary_key)
