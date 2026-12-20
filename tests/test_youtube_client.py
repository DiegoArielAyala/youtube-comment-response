import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.youtube import YouTubeClient, build_service
from app.youtube_guard import GuardedYouTubeService
from tests.fakes.youtube import FakeYouTubeService

FIXTURES = Path(__file__).parent / "fixtures" / "youtube"
CHANNEL_ID = "UC_CHANNEL"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def make_service() -> FakeYouTubeService:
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


def make_client(service: FakeYouTubeService | None = None) -> YouTubeClient:
    return YouTubeClient(service or make_service(), channel_id=CHANNEL_ID)


def test_constructor_rejects_missing_channel_id() -> None:
    with pytest.raises(ValueError, match="channel_id"):
        YouTubeClient(make_service(), channel_id="")


def test_build_service_requires_an_api_key() -> None:
    with pytest.raises(ValueError, match="YOUTUBE_API_KEY"):
        build_service(Settings(youtube_api_key=""))


def test_build_service_uses_the_api_key_and_returns_the_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    fake = make_service()

    def fake_build(api: str, version: str, **kwargs: Any) -> Any:
        captured["api"] = api
        captured.update(kwargs)
        return fake

    monkeypatch.setattr("app.youtube.build", fake_build)
    service = build_service(Settings(youtube_api_key="AIza-test-key"))

    assert isinstance(service, GuardedYouTubeService)
    assert captured["api"] == "youtube"
    assert captured["developerKey"] == "AIza-test-key"
    assert "credentials" not in captured  # reads never carry OAuth (plan §11.4)


def test_list_threads_paginates_and_passes_plan_parameters() -> None:
    service = make_service()
    client = make_client(service)

    threads = client.list_threads()

    assert [t["id"] for t in threads] == ["thr_A", "thr_B", "thr_C"]
    assert len(service.thread_calls) == 2
    first, second = service.thread_calls
    assert first["allThreadsRelatedToChannelId"] == CHANNEL_ID
    assert first["part"] == "snippet,replies"
    assert first["order"] == "time"
    assert first["maxResults"] == 100
    assert "pageToken" not in first
    assert second["pageToken"] == "1"


def test_list_threads_returns_empty_when_api_omits_items() -> None:
    service = FakeYouTubeService(
        thread_pages=[{"kind": "youtube#commentThreadListResponse"}],
        replies_pages={},
    )

    assert make_client(service).list_threads() == []


def test_fetch_replies_paginates_by_parent() -> None:
    service = make_service()
    client = make_client(service)

    replies = client.fetch_replies("thr_A")

    assert [r["id"] for r in replies] == ["rA1", "rA2"]
    assert len(service.replies_calls) == 2
    first, second = service.replies_calls
    assert first["parentId"] == "thr_A"
    assert first["part"] == "snippet"
    assert first["maxResults"] == 100
    assert "pageToken" not in first
    assert second["parentId"] == "thr_A"
    assert second["pageToken"] == "1"


def test_fetch_tree_builds_depths_parents_and_video_ids() -> None:
    nodes = make_client().fetch_tree()

    assert [n.comment_id for n in nodes] == [
        "thr_A",
        "rA1",
        "rA1_nested",
        "rA2",
        "thr_B",
        "thr_C",
        "rC1",
    ]
    assert [n.depth for n in nodes] == [0, 1, 2, 1, 0, 0, 1]
    assert [n.parent_id for n in nodes] == [
        None,
        "thr_A",
        "rA1",
        "thr_A",
        None,
        None,
        "thr_C",
    ]
    assert [n.thread_id for n in nodes] == ["thr_A"] * 4 + ["thr_B", "thr_C", "thr_C"]
    assert [n.video_id for n in nodes] == ["vid_001"] * 5 + ["vid_002", "vid_002"]


def test_fetch_tree_reads_full_replies_not_partial_snippet() -> None:
    # threads_page_1's snippet.replies only carries rA1 while totalReplyCount says 2.
    service = make_service()

    nodes = make_client(service).fetch_tree()

    assert {"rA1", "rA2"} <= {n.comment_id for n in nodes}
    assert nodes[1].text == "First reply"  # from comments.list, not the snippet copy
    assert len([c for c in service.replies_calls if c["parentId"] == "thr_A"]) == 2


def test_fetch_tree_parses_text_original_and_naive_utc() -> None:
    top = make_client().fetch_tree()[0]

    assert top.text == "Hello world"  # textOriginal, not "Hello <b>world</b>"
    assert top.published_at == datetime(2026, 12, 10, 12, 0, 0)
    assert top.published_at.tzinfo is None


def test_fetch_tree_defaults_missing_author_channel_id_to_empty() -> None:
    nodes = make_client().fetch_tree()
    node_c = next(n for n in nodes if n.comment_id == "thr_C")

    assert node_c.author_channel_id == ""
    assert node_c.author_name == "Deleted User"


def test_fetch_tree_dedupes_comment_repeated_across_pages() -> None:
    def comment(comment_id: str, parent_id: str) -> dict:
        return {
            "id": comment_id,
            "snippet": {
                "parentId": parent_id,
                "authorChannelId": {"value": "UC_X"},
                "authorDisplayName": "X",
                "textOriginal": "hi",
                "publishedAt": "2026-12-10T12:00:00Z",
            },
        }

    thread = {
        "id": "thr_dup",
        "snippet": {"videoId": "vid_001", "topLevelComment": comment("thr_dup", "")},
    }
    service = FakeYouTubeService(
        thread_pages=[{"items": [thread]}],
        replies_pages={
            "thr_dup": [
                {"nextPageToken": "1", "items": [comment("dup_1", "thr_dup")]},
                {"items": [comment("dup_1", "thr_dup"), comment("dup_2", "thr_dup")]},
            ],
            "dup_1": [{"items": []}],
            "dup_2": [{"items": []}],
        },
    )

    nodes = make_client(service).fetch_tree()

    assert [n.comment_id for n in nodes] == ["thr_dup", "dup_1", "dup_2"]
    assert [n.depth for n in nodes] == [0, 1, 1]
