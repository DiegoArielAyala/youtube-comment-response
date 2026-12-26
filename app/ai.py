"""Gemini free-tier wrapper (plan §7.2, §13; roadmap step 2.1).

Single gateway to the model: caps, backoff and metrics live here, so no other
module can call Gemini behind the budget's back. The generator is injected,
so tests run against fakes and never touch the network (project invariant).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from google.genai import Client
from google.genai.errors import APIError
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.clock import utcnow
from app.config import Settings
from app.models import Run


class AiError(RuntimeError):
    """Base class for every wrapper refusal."""


class FreeTierDisabledError(AiError):
    """``FREE_TIER_ONLY`` is false: paid fallbacks are forbidden (plan §13)."""


class DailyQuotaExceededError(AiError):
    """The per-day call budget for the whole service is spent."""


class CycleQuotaExceededError(AiError):
    """This run already made its maximum number of calls."""


class RateLimitedError(AiError):
    """The model kept answering 429 after the single retry (plan §7.2)."""


class GeneratorError(RuntimeError):
    """The upstream model API failed; ``status_code`` carries HTTP codes."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class GenerationResult:
    """Text returned by the model plus token usage when the API reports it.

    ``model`` is filled in by :class:`AIClient` with the model of the chain
    that actually answered (decision 2026-12-23).
    """

    text: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    model: str = ""


class TextGenerator(Protocol):
    """What the budgeted client needs from a model backend (fake in tests)."""

    def generate(self, *, prompt: str, model: str, max_output_tokens: int) -> GenerationResult: ...


def ensure_free_tier(settings: Settings) -> None:
    """Fail fast when the service could ever spend money (plan §13)."""
    if not settings.free_tier_only:
        raise FreeTierDisabledError(
            "FREE_TIER_ONLY must be true: this service never runs with paid fallbacks"
        )


class AIClient:
    """Budgeted gateway to the model chain; the only way the app talks to Gemini."""

    # One retry: 429 backoff must never multiply cost (decision 2026-12-22, 2A).
    MAX_ATTEMPTS = 2

    def __init__(
        self,
        settings: Settings,
        generator: TextGenerator,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        ensure_free_tier(settings)
        self._settings = settings
        self._generator = generator
        self._sleep = sleep

    def generate(self, session: Session, run_id: int, prompt: str) -> GenerationResult:
        """Ask the configured model chain for one reply, inside every budget.

        ``session`` must be the session that owns ``run_id``. The attempt
        counter commits on its own: the call really happened and must survive
        a later rollback by the caller (never under-count spend, plan §13).

        The chain (decision 2026-12-23) walks the free models in priority
        order and moves to the next one when a model fails; every attempt is
        counted before it happens, so a fallback can never hide spend. When
        every model fails, the last error is raised with the same types the
        single-model version raised.
        """
        run = session.get(Run, run_id)
        if run is None:
            raise ValueError(f"run not found: {run_id}")
        bounded = prompt[: self._settings.ai_max_input_chars]
        last_error: GeneratorError | None = None
        for model in self._settings.gemini_models:
            try:
                result = self._generate_with_retry(session, run, bounded, model)
            except GeneratorError as exc:
                last_error = exc  # this model is down or limited: try the next one
                continue
            return replace(result, model=model)
        # Unreachable in practice: Settings forbids an empty chain.
        if last_error is None:
            raise AiError("GEMINI_MODELS is empty: there is no model to ask")
        if last_error.status_code == 429:
            raise RateLimitedError(
                "every model in the chain was rate-limited after its retry; "
                "the next run will try again"
            ) from last_error
        raise last_error

    def _generate_with_retry(
        self, session: Session, run: Run, prompt: str, model: str
    ) -> GenerationResult:
        attempts = 0
        while True:
            self._check_caps(session, run)
            self._register_attempt(session, run)
            attempts += 1
            try:
                return self._generator.generate(
                    prompt=prompt,
                    model=model,
                    max_output_tokens=self._settings.ai_max_output_tokens,
                )
            except GeneratorError as exc:
                if exc.status_code != 429:
                    raise
                if attempts >= self.MAX_ATTEMPTS:
                    raise
                # One short wait, then the caps are re-checked before retrying
                # so the retry can never push a fresh day over its budget.
                self._sleep(self._settings.ai_backoff_seconds)

    def _check_caps(self, session: Session, run: Run) -> None:
        """Refuse the call when any budget is already spent (plan §7.2, §13)."""
        day_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        used_today = (
            session.scalar(
                select(func.coalesce(func.sum(Run.ai_calls), 0)).where(
                    Run.started_at >= day_start
                )
            )
            or 0
        )
        if used_today >= self._settings.ai_max_calls_per_day:
            raise DailyQuotaExceededError(
                f"daily AI budget spent: {used_today}/{self._settings.ai_max_calls_per_day}"
            )
        if run.ai_calls >= self._settings.ai_max_calls_per_run:
            raise CycleQuotaExceededError(
                f"cycle AI budget spent: {run.ai_calls}/{self._settings.ai_max_calls_per_run}"
            )

    @staticmethod
    def _register_attempt(session: Session, run: Run) -> None:
        """Count one attempt right before it happens (decision 1A, 2026-12-22).

        A conditional SQL increment keeps concurrent runs accurate, and the
        immediate commit makes the counter independent of the caller's
        transaction: a failed generation still consumed budget.
        """
        session.execute(
            update(Run).where(Run.id == run.id).values(ai_calls=Run.ai_calls + 1)
        )
        session.commit()
        session.refresh(run)


class GeminiGenerator:
    """Adapter over the ``google-genai`` SDK (stack: AGENTS §3).

    Translates SDK failures into :class:`GeneratorError` so the budgeted
    client sees one error shape; the model name always comes from settings,
    which is what keeps any paid fallback out of reach (plan §7.2).
    """

    def __init__(self, client: Client) -> None:
        self._client = client

    @classmethod
    def from_settings(cls, settings: Settings) -> GeminiGenerator:
        if not settings.gemini_api_key:
            raise ValueError("GEMINI_API_KEY is missing from .env")
        return cls(Client(api_key=settings.gemini_api_key))

    def generate(self, *, prompt: str, model: str, max_output_tokens: int) -> GenerationResult:
        config: dict[str, object] = {"max_output_tokens": max_output_tokens}
        # Thinking shares the output budget: on 2026-12-26 flash spent 478 and
        # ~1900 thinking tokens inside the cap and truncated the profile JSON
        # (finish_reason=MAX_TOKENS). Disabling it makes the budget go entirely
        # to the visible answer. ``*-lite`` rejects thinking_config with 400
        # and never thinks anyway (verified live: thoughts_token_count=None).
        if "lite" not in model:
            config["thinking_config"] = {"thinking_budget": 0}
        try:
            response = self._client.models.generate_content(
                model=model,
                contents=prompt,
                config=config,
            )
        except APIError as exc:
            raise GeneratorError(str(exc), status_code=exc.code) from exc
        usage = getattr(response, "usage_metadata", None)
        return GenerationResult(
            text=response.text or "",
            input_tokens=getattr(usage, "prompt_token_count", None),
            output_tokens=getattr(usage, "candidates_token_count", None),
        )
