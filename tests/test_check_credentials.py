"""Credential check script: Gemini walks the configured model chain.

The script never runs during pytest (its docstring says so); these tests pin
only the chain behaviour of ``check_gemini`` with the HTTP call mocked, so no
test here reaches the network (project invariant).
"""

import pytest

from app.config import Settings
from scripts import check_credentials as cc


@pytest.fixture()
def requested_urls() -> list[str]:
    return []


def fake_gemini(status_by_model: dict[str, int]) -> object:
    """Build a stand-in for ``_gemini_request`` keyed by model name."""

    def _request(url: str, api_key: str, body: dict) -> tuple[int, dict]:
        model = url.split("/models/")[1].split(":")[0]
        return status_by_model.get(model, 500), {}

    return _request


def test_gemini_check_ok_on_the_primary_model(
    monkeypatch: pytest.MonkeyPatch, requested_urls: list[str]
) -> None:
    def _request(url: str, api_key: str, body: dict) -> tuple[int, dict]:
        requested_urls.append(url)
        return 200, {}

    monkeypatch.setattr(cc, "_gemini_request", _request)
    settings = Settings(gemini_models=["gemini-3.5-flash", "gemini-3.5-flash-lite"])

    results = cc.check_gemini(settings)

    assert len(results) == 1
    assert results[0].ok is True
    assert "gemini-3.5-flash" in results[0].detail
    assert len(requested_urls) == 1  # a healthy primary ends the check


def test_gemini_check_falls_back_when_the_primary_is_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cc,
        "_gemini_request",
        fake_gemini({"gemini-3.5-flash": 503, "gemini-3.5-flash-lite": 200}),
    )
    settings = Settings(gemini_models=["gemini-3.5-flash", "gemini-3.5-flash-lite"])

    results = cc.check_gemini(settings)

    assert results[0].ok is True
    assert "gemini-3.5-flash-lite" in results[0].detail


def test_gemini_check_reports_every_model_when_all_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cc,
        "_gemini_request",
        fake_gemini({"gemini-3.5-flash": 503, "gemini-3.5-flash-lite": 503}),
    )
    settings = Settings(gemini_models=["gemini-3.5-flash", "gemini-3.5-flash-lite"])

    results = cc.check_gemini(settings)

    assert results[0].ok is False
    assert "gemini-3.5-flash" in results[0].detail
    assert "gemini-3.5-flash-lite" in results[0].detail
