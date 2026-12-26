"""Gemini free-tier wrapper (plan §7.2, §13; roadmap step 2.1).

No test here ever reaches the network: the model generator is a fake and the
wrapper only talks to the local database.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from google.genai.errors import APIError
from sqlalchemy.orm import Session

from app.ai import (
    AIClient,
    CycleQuotaExceededError,
    DailyQuotaExceededError,
    FreeTierDisabledError,
    GeminiGenerator,
    GenerationResult,
    GeneratorError,
    RateLimitedError,
)
from app.clock import utcnow
from app.config import Settings
from app.main import app
from app.models import Channel, Run

CHANNEL_ID = "UC_CHANNEL"


class FakeGenerator:
    """Stands in for Gemini; records every call and replays scripted steps."""

    def __init__(self, *steps: object) -> None:
        self.calls: list[dict[str, object]] = []
        self._steps = steps

    def generate(self, *, prompt: str, model: str, max_output_tokens: int) -> object:
        self.calls.append(
            {"prompt": prompt, "model": model, "max_output_tokens": max_output_tokens}
        )
        step = self._steps[min(len(self.calls) - 1, len(self._steps) - 1)]
        if isinstance(step, Exception):
            raise step
        return step


def test_client_refuses_to_build_when_free_tier_is_disabled() -> None:
    settings = Settings(free_tier_only=False)

    with pytest.raises(FreeTierDisabledError):
        AIClient(settings, FakeGenerator())


def test_app_does_not_start_without_free_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("FREE_TIER_ONLY", "false")

    with pytest.raises(FreeTierDisabledError):
        with TestClient(app):
            pass


def test_app_starts_with_free_tier_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("FREE_TIER_ONLY", "true")

    with TestClient(app) as test_client:
        response = test_client.get("/health")

    assert response.status_code == 200
    assert response.json()["free_tier_only"] is True


@pytest.fixture()
def channel(db_session: Session) -> Channel:
    row = Channel(channel_id=CHANNEL_ID, title="Test Channel")
    db_session.add(row)
    db_session.commit()
    return row


@pytest.fixture()
def run(db_session: Session, channel: Channel) -> Run:
    row = Run(channel_id=CHANNEL_ID)
    db_session.add(row)
    db_session.commit()
    return row


def test_generate_returns_model_text_and_records_the_call(
    db_session: Session, run: Run
) -> None:
    generator = FakeGenerator(GenerationResult(text="¡Hola!"))
    client = AIClient(Settings(), generator)

    result = client.generate(db_session, run.id, "comment text")

    assert result.text == "¡Hola!"
    assert generator.calls == [
        {
            "prompt": "comment text",
            "model": "gemini-3.5-flash",
            "max_output_tokens": 2048,  # AI_MAX_OUTPUT_TOKENS default (thinking + ~373 profile)
        }
    ]
    db_session.refresh(run)
    assert run.ai_calls == 1


def test_long_input_is_truncated_before_sending(db_session: Session, run: Run) -> None:
    generator = FakeGenerator(GenerationResult(text="ok"))
    client = AIClient(Settings(), generator)

    client.generate(db_session, run.id, "x" * 5000)

    assert generator.calls[0]["prompt"] == "x" * 1500  # AI_MAX_INPUT_CHARS


def test_daily_cap_blocks_the_call(db_session: Session, run: Run) -> None:
    db_session.add(Run(channel_id=CHANNEL_ID, ai_calls=50))
    db_session.commit()
    generator = FakeGenerator(GenerationResult(text="ok"))
    client = AIClient(Settings(), generator)

    with pytest.raises(DailyQuotaExceededError):
        client.generate(db_session, run.id, "hi")

    assert generator.calls == []


def test_runs_from_previous_days_do_not_count_toward_daily_cap(
    db_session: Session, run: Run
) -> None:
    yesterday = utcnow() - timedelta(days=1)
    db_session.add(Run(channel_id=CHANNEL_ID, ai_calls=50, started_at=yesterday))
    db_session.commit()
    generator = FakeGenerator(GenerationResult(text="ok"))
    client = AIClient(Settings(), generator)

    client.generate(db_session, run.id, "hi")

    db_session.refresh(run)
    assert run.ai_calls == 1


def test_cycle_cap_blocks_the_call(db_session: Session, run: Run) -> None:
    run.ai_calls = 5  # AI_MAX_CALLS_PER_RUN default
    db_session.commit()
    generator = FakeGenerator(GenerationResult(text="ok"))
    client = AIClient(Settings(), generator)

    with pytest.raises(CycleQuotaExceededError):
        client.generate(db_session, run.id, "hi")

    assert generator.calls == []


class FakeSleep:
    """Records requested waits instead of actually sleeping."""

    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def rate_limited() -> GeneratorError:
    return GeneratorError("429 rate limited", status_code=429)


def test_429_is_retried_once_after_backoff(db_session: Session, run: Run) -> None:
    generator = FakeGenerator(rate_limited(), GenerationResult(text="ok"))
    sleep = FakeSleep()
    client = AIClient(Settings(), generator, sleep=sleep)

    result = client.generate(db_session, run.id, "hi")

    assert result.text == "ok"
    assert len(generator.calls) == 2
    assert sleep.calls == [2.0]  # AI_BACKOFF_SECONDS default
    db_session.refresh(run)
    assert run.ai_calls == 2


def test_persistent_429_raises_rate_limited_without_model_fallback(
    db_session: Session, run: Run
) -> None:
    generator = FakeGenerator(rate_limited(), rate_limited())
    sleep = FakeSleep()
    client = AIClient(Settings(), generator, sleep=sleep)

    with pytest.raises(RateLimitedError):
        client.generate(db_session, run.id, "hi")

    assert len(generator.calls) == 2
    assert sleep.calls == [2.0]
    # single-model chain: the retry is the last resort (plan §7.2, decision 2026-12-23)
    assert {call["model"] for call in generator.calls} == {"gemini-3.5-flash"}
    db_session.refresh(run)
    assert run.ai_calls == 2


def test_non_429_error_is_not_retried(db_session: Session, run: Run) -> None:
    generator = FakeGenerator(GeneratorError("HTTP 500", status_code=500))
    sleep = FakeSleep()
    client = AIClient(Settings(), generator, sleep=sleep)

    with pytest.raises(GeneratorError):
        client.generate(db_session, run.id, "hi")

    assert len(generator.calls) == 1
    assert sleep.calls == []
    db_session.refresh(run)
    assert run.ai_calls == 1


def test_retry_respects_daily_cap(db_session: Session, run: Run) -> None:
    # one slot left today: the first attempt spends it, the retry must not run
    db_session.add(Run(channel_id=CHANNEL_ID, ai_calls=49))
    db_session.commit()
    generator = FakeGenerator(rate_limited(), GenerationResult(text="ok"))
    sleep = FakeSleep()
    client = AIClient(Settings(), generator, sleep=sleep)

    with pytest.raises(DailyQuotaExceededError):
        client.generate(db_session, run.id, "hi")

    assert len(generator.calls) == 1
    assert sleep.calls == [2.0]
    db_session.refresh(run)
    assert run.ai_calls == 1


class FakeSdkModels:
    def __init__(self, *, response: object = None, error: Exception | None = None) -> None:
        self.calls: list[dict[str, object]] = []
        self._response = response
        self._error = error

    def generate_content(self, **kwargs: object) -> object:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._response


class FakeSdkClient:
    def __init__(self, *, response: object = None, error: Exception | None = None) -> None:
        self.models = FakeSdkModels(response=response, error=error)


def test_gemini_generator_sends_budget_and_reads_usage() -> None:
    response = SimpleNamespace(
        text="hola",
        usage_metadata=SimpleNamespace(prompt_token_count=12, candidates_token_count=7),
    )
    sdk = FakeSdkClient(response=response)
    generator = GeminiGenerator(sdk)

    result = generator.generate(
        prompt="hi", model="gemini-3.5-flash", max_output_tokens=300
    )

    assert result == GenerationResult(text="hola", input_tokens=12, output_tokens=7)
    assert sdk.models.calls == [
        {
            "model": "gemini-3.5-flash",
            "contents": "hi",
            "config": {
                "max_output_tokens": 300,
                "thinking_config": {"thinking_budget": 0},
            },
        }
    ]


def test_gemini_generator_tolerates_missing_usage_metadata() -> None:
    sdk = FakeSdkClient(response=SimpleNamespace(text="ok"))
    generator = GeminiGenerator(sdk)

    result = generator.generate(prompt="hi", model="m", max_output_tokens=10)

    assert result == GenerationResult(text="ok", input_tokens=None, output_tokens=None)


def test_gemini_generator_disables_thinking_on_flash() -> None:
    """Thinking shares the output budget and truncated real profile JSON
    (observed 478 and ~1900 thinking tokens inside the cap, 2026-12-26)."""
    sdk = FakeSdkClient(response=SimpleNamespace(text="{}"))
    generator = GeminiGenerator(sdk)

    generator.generate(prompt="hi", model="gemini-3.5-flash", max_output_tokens=2048)

    assert sdk.models.calls[0]["config"] == {
        "max_output_tokens": 2048,
        "thinking_config": {"thinking_budget": 0},
    }


def test_gemini_generator_skips_thinking_config_on_lite_models() -> None:
    """``*-lite`` rejects ``thinking_config`` with 400 and never thinks anyway
    (verified live on 2026-12-26: thoughts_token_count=None on every call)."""
    sdk = FakeSdkClient(response=SimpleNamespace(text="{}"))
    generator = GeminiGenerator(sdk)

    generator.generate(
        prompt="hi", model="gemini-3.5-flash-lite", max_output_tokens=2048
    )

    assert "thinking_config" not in sdk.models.calls[0]["config"]


@pytest.mark.parametrize("code", [429, 500])
def test_gemini_generator_maps_api_errors(code: int) -> None:
    error = APIError(code, {"error": {"message": "upstream failure"}})
    sdk = FakeSdkClient(error=error)
    generator = GeminiGenerator(sdk)

    with pytest.raises(GeneratorError) as excinfo:
        generator.generate(prompt="hi", model="m", max_output_tokens=10)

    assert excinfo.value.status_code == code


# --- free-tier model chain (decision 2026-12-23: flash first, lite backup) ---


def chain_settings() -> Settings:
    """Two free models in priority order (plan §13: no paid model is possible)."""
    return Settings(gemini_models=["gemini-3.5-flash", "gemini-3.5-flash-lite"])


def unavailable() -> GeneratorError:
    return GeneratorError("HTTP 503: high demand", status_code=503)


def test_fallback_asks_the_next_model_when_the_first_fails(
    db_session: Session, run: Run
) -> None:
    generator = FakeGenerator(unavailable(), GenerationResult(text="ok"))
    client = AIClient(chain_settings(), generator)

    result = client.generate(db_session, run.id, "hi")

    assert result.text == "ok"
    assert [call["model"] for call in generator.calls] == [
        "gemini-3.5-flash",
        "gemini-3.5-flash-lite",
    ]
    db_session.refresh(run)
    assert run.ai_calls == 2  # every attempt is counted before it happens (§13)


def test_fallback_stops_at_the_first_model_that_answers(
    db_session: Session, run: Run
) -> None:
    generator = FakeGenerator(GenerationResult(text="ok"))
    client = AIClient(chain_settings(), generator)

    result = client.generate(db_session, run.id, "hi")

    assert result.text == "ok"
    assert len(generator.calls) == 1
    db_session.refresh(run)
    assert run.ai_calls == 1


def test_result_names_the_model_that_answered(db_session: Session, run: Run) -> None:
    generator = FakeGenerator(unavailable(), GenerationResult(text="ok"))
    client = AIClient(chain_settings(), generator)

    result = client.generate(db_session, run.id, "hi")

    assert result.model == "gemini-3.5-flash-lite"


def test_every_model_failing_raises_the_last_error(
    db_session: Session, run: Run
) -> None:
    generator = FakeGenerator(unavailable(), unavailable())
    client = AIClient(chain_settings(), generator)

    with pytest.raises(GeneratorError) as excinfo:
        client.generate(db_session, run.id, "hi")

    assert excinfo.value.status_code == 503
    assert len(generator.calls) == 2
    db_session.refresh(run)
    assert run.ai_calls == 2


def test_fallback_stops_at_the_daily_cap(db_session: Session, run: Run) -> None:
    # one slot left today: the first attempt spends it, the fallback must not run
    db_session.add(Run(channel_id=CHANNEL_ID, ai_calls=49))
    db_session.commit()
    generator = FakeGenerator(unavailable(), GenerationResult(text="ok"))
    client = AIClient(chain_settings(), generator)

    with pytest.raises(DailyQuotaExceededError):
        client.generate(db_session, run.id, "hi")

    assert len(generator.calls) == 1
    db_session.refresh(run)
    assert run.ai_calls == 1


def test_fallback_stops_at_the_cycle_cap(db_session: Session, run: Run) -> None:
    run.ai_calls = 4  # one attempt left in this cycle (AI_MAX_CALLS_PER_RUN=5)
    db_session.commit()
    generator = FakeGenerator(unavailable(), GenerationResult(text="ok"))
    client = AIClient(chain_settings(), generator)

    with pytest.raises(CycleQuotaExceededError):
        client.generate(db_session, run.id, "hi")

    assert len(generator.calls) == 1
    db_session.refresh(run)
    assert run.ai_calls == 5


def test_429_retries_the_same_model_before_falling_back(
    db_session: Session, run: Run
) -> None:
    generator = FakeGenerator(rate_limited(), GenerationResult(text="ok"))
    sleep = FakeSleep()
    client = AIClient(chain_settings(), generator, sleep=sleep)

    result = client.generate(db_session, run.id, "hi")

    assert result.text == "ok"
    assert [call["model"] for call in generator.calls] == [
        "gemini-3.5-flash",
        "gemini-3.5-flash",
    ]
    assert sleep.calls == [2.0]
    db_session.refresh(run)
    assert run.ai_calls == 2


def test_persistent_429_falls_back_to_the_next_model(
    db_session: Session, run: Run
) -> None:
    generator = FakeGenerator(
        rate_limited(), rate_limited(), GenerationResult(text="ok")
    )
    sleep = FakeSleep()
    client = AIClient(chain_settings(), generator, sleep=sleep)

    result = client.generate(db_session, run.id, "hi")

    assert result.text == "ok"
    assert [call["model"] for call in generator.calls] == [
        "gemini-3.5-flash",
        "gemini-3.5-flash",
        "gemini-3.5-flash-lite",
    ]
    assert sleep.calls == [2.0]
    db_session.refresh(run)
    assert run.ai_calls == 3


def test_429_on_every_model_raises_rate_limited(
    db_session: Session, run: Run
) -> None:
    generator = FakeGenerator(
        rate_limited(), rate_limited(), rate_limited(), rate_limited()
    )
    sleep = FakeSleep()
    client = AIClient(chain_settings(), generator, sleep=sleep)

    with pytest.raises(RateLimitedError):
        client.generate(db_session, run.id, "hi")

    assert len(generator.calls) == 4  # two attempts per model (plan §7.2)
    assert sleep.calls == [2.0, 2.0]
    db_session.refresh(run)
    assert run.ai_calls == 4


def test_gemini_generator_requires_api_key() -> None:
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        GeminiGenerator.from_settings(Settings(gemini_api_key=""))


def test_gemini_generator_builds_client_from_settings() -> None:
    generator = GeminiGenerator.from_settings(Settings(gemini_api_key="fake-key"))

    assert isinstance(generator, GeminiGenerator)
