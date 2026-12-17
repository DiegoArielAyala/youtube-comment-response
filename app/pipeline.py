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

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import utcnow
from app.enums import CommentStatus
from app.models import Channel, Comment, Video
from app.youtube import CommentNode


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
    """
    channel = session.scalar(select(Channel).where(Channel.channel_id == channel_id))
    if channel is None:
        raise ValueError(f"channel not found: {channel_id}")

    stats = IngestStats(total=len(nodes))
    watermark, stats = _apply_baseline(channel, nodes, stats)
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
    channel: Channel, nodes: Sequence[CommentNode], stats: IngestStats
) -> tuple[datetime | None, IngestStats]:
    """Set the one-shot watermark on the first run (everything older is ignored)."""
    if channel.watermark_at is not None:
        return channel.watermark_at, stats
    if not nodes:
        return None, stats
    watermark = max(node.published_at for node in nodes)
    channel.watermark_at = watermark
    return watermark, replace(stats, watermark_set=True)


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
