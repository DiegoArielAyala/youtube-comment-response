"""Allow-list guard tests (plan §11.4): neither the app nor a development
script can edit or delete videos, the channel, or third-party comments."""

from __future__ import annotations

import pytest

from app.youtube import YouTubeClient
from app.youtube_guard import (
    ALLOWED_OPERATIONS,
    ALLOWED_RESOURCES,
    GuardedYouTubeService,
    YouTubeGuardError,
    guard_service,
)
from tests.fakes.youtube import FakeYouTubeService

CHANNEL_ID = "UC_CHANNEL"

BLOCKED_RESOURCES = [
    "videos",
    "channels",
    "playlists",
    "playlistItems",
    "captions",
    "thumbnails",
    "watermarks",
    "search",
    "liveBroadcasts",
    "videoAbuseReportReasons",
    "i18nLanguages",
    "members",
    "superChatEvents",
]

BLOCKED_OPERATIONS = [
    "commentThreads.modify",
    "comments.insert",
    "comments.delete",
    "comments.update",
    "comments.moderate",
    "comments.setModerationStatus",
]


def make_service() -> FakeYouTubeService:
    return FakeYouTubeService(thread_pages=[{"items": []}], replies_pages={})


def test_reads_work_through_the_guard() -> None:
    guarded = guard_service(make_service())

    response = guarded.commentThreads().list(part="snippet,replies")

    assert response.execute() == {"items": []}


def test_allowlist_is_read_only_until_phase_4() -> None:
    # Phase 4 may only ADD comments.insert and comments.delete (undo, own
    # comment, owner confirmation); this assertion pins the current state.
    assert ALLOWED_OPERATIONS == frozenset({"commentThreads.list", "comments.list"})
    assert ALLOWED_RESOURCES == frozenset({"commentThreads", "comments"})


@pytest.mark.parametrize("resource", BLOCKED_RESOURCES)
def test_blocked_resources(resource: str) -> None:
    guarded = guard_service(make_service())

    with pytest.raises(YouTubeGuardError, match="blocked"):
        getattr(guarded, resource)


@pytest.mark.parametrize("operation", BLOCKED_OPERATIONS)
def test_blocked_operations(operation: str) -> None:
    resource_name, method = operation.split(".")
    guarded = guard_service(make_service())
    resource = getattr(guarded, resource_name)

    with pytest.raises(YouTubeGuardError, match="blocked"):
        getattr(resource, method)


def test_blocked_error_explains_the_policy() -> None:
    guarded = guard_service(make_service())

    with pytest.raises(YouTubeGuardError, match="videos"):
        guarded.videos  # noqa: B018 - the access itself must raise


def test_youtube_client_wraps_the_injected_service() -> None:
    client = YouTubeClient(make_service(), channel_id=CHANNEL_ID)

    assert isinstance(client._service, GuardedYouTubeService)
    with pytest.raises(YouTubeGuardError):
        client._service.videos  # noqa: B018 - the access itself must raise
    assert client.list_threads() == []  # reads keep working through the guard


def test_guard_service_is_idempotent() -> None:
    guarded = guard_service(make_service())

    assert guard_service(guarded) is guarded


def test_dunder_probes_do_not_look_blocked() -> None:
    guarded = guard_service(make_service())

    assert not hasattr(guarded, "__wrapped__")
    with pytest.raises(AttributeError):
        guarded.__deepcopy__  # noqa: B018 - the access itself must raise


def test_close_passthrough_still_works() -> None:
    class ServiceWithClose:
        closed = False

        def close(self) -> None:
            self.closed = True

    raw = ServiceWithClose()
    guarded = guard_service(raw)

    guarded.close()

    assert raw.closed
