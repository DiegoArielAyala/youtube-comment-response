"""Structural write-guard for the YouTube Data API (plan §11.4).

Three layers protect the channel:

1. **Development account:** all development and testing runs against a
   throwaway channel (``YOUTUBE_CHANNEL_ID`` = dev channel). The real channel
   is only connected at the end of the project: swap ``YOUTUBE_CHANNEL_ID``,
   re-run ``authorize`` with the real account, and get a user checkpoint.
2. **Reads go through an API key** (``app/youtube.build_service``): a key
   cannot write, and an expired OAuth token only pauses publishing, not
   reading.
3. **This allow-list proxy:** even with a ``force-ssl`` token in ``.env``,
   neither the app nor a development script can reach endpoints outside the
   list below.

Allow-list (whitelist; everything else raises ``YouTubeGuardError``):

- ``commentThreads.list``, ``comments.list`` — reads.
- Phase 4 may add ONLY ``comments.insert`` (publish after human approval) and
  ``comments.delete`` (5-minute undo of a comment this service published,
  confirmed by the channel owner). Never ``videos.*``, ``channels.*``,
  ``commentThreads.modify``, ``comments.moderate``,
  ``comments.setModerationStatus``, or any other method.

Every test in ``tests/test_youtube_guard.py`` pins this list so it cannot
grow by accident.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "ALLOWED_OPERATIONS",
    "ALLOWED_RESOURCES",
    "GuardedYouTubeService",
    "YouTubeGuardError",
    "guard_service",
]

ALLOWED_RESOURCES = frozenset({"commentThreads", "comments"})
ALLOWED_OPERATIONS = frozenset({"commentThreads.list", "comments.list"})

# Harmless non-API methods of the googleapiclient service that stay reachable.
_PASSTHROUGH_METHODS = frozenset({"close"})


class YouTubeGuardError(RuntimeError):
    """An operation outside the YouTube allow-list was attempted."""


def guard_service(service: Any) -> Any:
    """Wrap ``service`` in the allow-list guard (idempotent)."""
    if isinstance(service, GuardedYouTubeService):
        return service
    return GuardedYouTubeService(service)


class GuardedYouTubeService:
    """Proxy that exposes only allow-listed YouTube API operations."""

    def __init__(self, service: Any) -> None:
        self._service = service

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            # Protocol/internal probes (__class__, _abc_*, …) must not look blocked.
            raise AttributeError(name)
        if name in _PASSTHROUGH_METHODS:
            return getattr(self._service, name)
        if name not in ALLOWED_RESOURCES:
            raise YouTubeGuardError(
                f"resource '{name}' is blocked: this app never touches videos, "
                f"channels or playlists (allowed resources: "
                f"{', '.join(sorted(ALLOWED_RESOURCES))}; see plan §11.4)"
            )
        return _GuardedResource(getattr(self._service, name), name)


class _GuardedResource:
    """Proxy for one API resource (e.g. ``comments``); checks each method."""

    def __init__(self, resource: Any, name: str) -> None:
        self._resource = resource
        self._name = name

    def __call__(self, *args: Any, **kwargs: Any) -> _GuardedResource:
        # googleapiclient exposes ``service.comments()`` as a bound method
        # returning a Resource; the test fake mirrors that pattern.
        return _GuardedResource(self._resource(*args, **kwargs), self._name)

    def __getattr__(self, method: str) -> Any:
        if method.startswith("_"):
            raise AttributeError(method)
        operation = f"{self._name}.{method}"
        if operation not in ALLOWED_OPERATIONS:
            raise YouTubeGuardError(
                f"'{operation}' is blocked: the app only reads comments; "
                f"publishing and undo are added in Phase 4 behind human approval "
                f"(allowed: {', '.join(sorted(ALLOWED_OPERATIONS))}; see plan §11.4)"
            )
        return getattr(self._resource, method)
