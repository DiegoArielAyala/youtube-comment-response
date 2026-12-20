"""YouTube Data API v3 client: paginated threads, full replies, comment trees.

The googleapiclient ``service`` object is injected so tests run against fixtures
without network access (project invariant: never call real APIs from tests).

Every injected service is wrapped in the allow-list guard
(``app/youtube_guard.py``, plan §11.4): this client can only read comment
threads — never edit or delete videos, the channel, or third-party comments.

Reads are built with an API key (``build_service``): a key cannot write to the
channel by design, so Phases 0–3 hold no write-capable credential at all.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from googleapiclient.discovery import build

from app.config import Settings
from app.youtube_guard import guard_service


def build_service(settings: Settings) -> Any:
    """Build the read-only YouTube service (API key) wrapped in the guard (plan §11.4).

    Google accepts an API key for public ``commentThreads.list`` /
    ``comments.list`` requests, and a key can never write. Phase 4 adds a
    separate OAuth (force-ssl) service for publish/undo.
    """
    if not settings.youtube_api_key:
        raise ValueError("YOUTUBE_API_KEY is missing from .env")
    return guard_service(
        build("youtube", "v3", developerKey=settings.youtube_api_key, cache_discovery=False)
    )


@dataclass(frozen=True)
class CommentNode:
    """A single comment parsed out of a YouTube comment tree."""

    comment_id: str
    thread_id: str
    parent_id: str | None
    depth: int
    video_id: str
    author_channel_id: str
    author_name: str
    text: str
    published_at: datetime


class YouTubeClient:
    """Read-only client for one channel's comment threads."""

    def __init__(self, service: Any, channel_id: str, page_size: int = 100) -> None:
        if not channel_id:
            raise ValueError("channel_id is required")
        self._service = guard_service(service)
        self._channel_id = channel_id
        self._page_size = page_size

    def list_threads(self) -> list[dict[str, Any]]:
        """Return every comment thread of the channel, newest first."""
        return list(self._iter_pages(self._service.commentThreads(), self._thread_kwargs()))

    def fetch_replies(self, parent_id: str) -> list[dict[str, Any]]:
        """Return every reply of ``parent_id``, following all pages.

        ``commentThreads.snippet.replies`` only carries a partial list, so full
        reply trees must be read from ``comments.list`` (plan §7.1).
        """
        kwargs: dict[str, Any] = {"part": "snippet", "parentId": parent_id}
        return list(self._iter_pages(self._service.comments(), kwargs))

    def fetch_tree(self) -> list[CommentNode]:
        """Flatten all threads into CommentNodes with depth and parent links.

        Depth-first: top-level comment (0), its replies (1), nested replies (2+).
        Dedup by comment_id guards against a comment repeating across pages.
        """
        nodes: list[CommentNode] = []
        seen: set[str] = set()
        for thread in self.list_threads():
            snippet = thread["snippet"]
            thread_id = thread["id"]
            video_id = snippet.get("videoId", "")
            top = self._parse(
                snippet["topLevelComment"],
                thread_id=thread_id,
                parent_id=None,
                depth=0,
                video_id=video_id,
            )
            if top.comment_id in seen:
                continue
            seen.add(top.comment_id)
            nodes.append(top)
            self._walk_replies(top, seen, nodes)
        return nodes

    def _thread_kwargs(self) -> dict[str, Any]:
        return {
            "part": "snippet,replies",
            "allThreadsRelatedToChannelId": self._channel_id,
            "order": "time",
        }

    def _walk_replies(self, parent: CommentNode, seen: set[str], nodes: list[CommentNode]) -> None:
        for raw in self.fetch_replies(parent.comment_id):
            child = self._parse(
                raw,
                thread_id=parent.thread_id,
                parent_id=parent.comment_id,
                depth=parent.depth + 1,
                video_id=parent.video_id,
            )
            if child.comment_id in seen:
                continue
            seen.add(child.comment_id)
            nodes.append(child)
            self._walk_replies(child, seen, nodes)

    @staticmethod
    def _parse(
        raw: dict[str, Any],
        *,
        thread_id: str,
        parent_id: str | None,
        depth: int,
        video_id: str,
    ) -> CommentNode:
        snippet = raw["snippet"]
        author = snippet.get("authorChannelId") or {}
        return CommentNode(
            comment_id=raw["id"],
            thread_id=thread_id,
            parent_id=parent_id,
            depth=depth,
            video_id=video_id,
            author_channel_id=author.get("value", ""),
            author_name=snippet.get("authorDisplayName", ""),
            text=snippet["textOriginal"],
            published_at=_parse_published_at(snippet["publishedAt"]),
        )

    def _iter_pages(
        self, resource: Any, kwargs: dict[str, Any]
    ) -> Iterator[dict[str, Any]]:
        """Yield items across pages; ``pageToken`` is omitted on the first call."""
        page_token: str | None = None
        while True:
            call_kwargs = dict(kwargs, maxResults=self._page_size)
            if page_token is not None:
                call_kwargs["pageToken"] = page_token
            response = resource.list(**call_kwargs).execute()
            yield from response.get("items", [])
            page_token = response.get("nextPageToken")
            if not page_token:
                break


def _parse_published_at(value: str) -> datetime:
    """Parse RFC3339 into the app's naive-UTC convention (see app/clock.py)."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(UTC).replace(tzinfo=None)
