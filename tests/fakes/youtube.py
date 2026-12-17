"""Fake YouTube Data API service for tests (never hits the network).

Mimics the googleapiclient call pattern: ``service.commentThreads().list(**kw).execute()``.
"""

from typing import Any


class FakeRequest:
    """Stands in for googleapiclient's request object."""

    def __init__(self, response: dict[str, Any]) -> None:
        self._response = response

    def execute(self) -> dict[str, Any]:
        return self._response


class _FakeCommentThreads:
    def __init__(self, service: "FakeYouTubeService") -> None:
        self._service = service

    def list(self, **kwargs: Any) -> FakeRequest:
        self._service.thread_calls.append(kwargs)
        token = kwargs.get("pageToken")
        index = 0 if token is None else int(token)
        return FakeRequest(self._service.thread_pages[index])


class _FakeComments:
    def __init__(self, service: "FakeYouTubeService") -> None:
        self._service = service

    def list(self, **kwargs: Any) -> FakeRequest:
        self._service.replies_calls.append(kwargs)
        parent = kwargs["parentId"]  # KeyError = client requested an unstubbed parent
        pages = self._service.replies_pages[parent]
        token = kwargs.get("pageToken")
        index = 0 if token is None else int(token)
        return FakeRequest(pages[index])


class FakeYouTubeService:
    """Duck-typed stand-in for the googleapiclient YouTube ``service`` object."""

    def __init__(
        self,
        thread_pages: list[dict[str, Any]],
        replies_pages: dict[str, list[dict[str, Any]]],
    ) -> None:
        self.thread_pages = thread_pages
        self.replies_pages = replies_pages
        self.thread_calls: list[dict[str, Any]] = []
        self.replies_calls: list[dict[str, Any]] = []

    def commentThreads(self) -> _FakeCommentThreads:  # noqa: N802 - mirrors API naming
        return _FakeCommentThreads(self)

    def comments(self) -> _FakeComments:  # noqa: N802 - mirrors API naming
        return _FakeComments(self)
