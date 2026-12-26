"""Application settings (plan §5, §13 and roadmap step 0.4).

Configuration is split per environment and selected by ``APP_ENV``:

- ``dev``  → ``.env.dev``  (development channel, ``data/dev.db``)
- ``prod`` → ``.env.prod`` (real channel, ``data/app.db``)
- ``test`` → no dotenv file at all: tests rely on defaults and explicit values

``APP_ENV`` is read **only from the process environment** (shell, systemd, CI)
because the file to load depends on it, so it cannot live inside that file. A
missing or unknown value fails fast: silently falling back to another
environment could point the app at the wrong YouTube channel (plan §11.4).

Precedence: explicit constructor arguments > process environment > dotenv file
of the selected environment > field defaults.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    NoDecode,
    SettingsConfigDict,
)

VALID_ENVS: tuple[str, ...] = ("dev", "prod", "test")

# ``test`` deliberately reads no file: tests must never see real credentials.
ENV_FILES: dict[str, str | None] = {
    "dev": ".env.dev",
    "prod": ".env.prod",
    "test": None,
}


class ConfigError(RuntimeError):
    """``APP_ENV`` is missing or unknown, or its dotenv file does not exist."""


def resolve_app_env() -> str:
    """Return the environment chosen by the ``APP_ENV`` process variable."""
    raw = os.environ.get("APP_ENV", "").strip().lower()
    if not raw:
        raise ConfigError(
            "APP_ENV is not set; choose one of dev, prod, test "
            "(example: APP_ENV=dev uv run uvicorn app.main:app)"
        )
    if raw not in VALID_ENVS:
        raise ConfigError(
            f"APP_ENV={raw!r} is unknown; expected one of: {', '.join(VALID_ENVS)}"
        )
    return raw


def env_file_for(app_env: str) -> str | None:
    """Return the dotenv path of ``app_env``, or ``None`` when it reads no file."""
    path = ENV_FILES[app_env]
    if path is None:
        return None
    if not Path(path).is_file():
        raise ConfigError(
            f"APP_ENV={app_env} needs {path!r}, which does not exist; "
            "create it from .env.example (see README)."
        )
    return path


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, env_file_encoding="utf-8", extra="ignore")

    app_env: str = ""
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    base_url: str = "http://127.0.0.1:8000"
    database_url: str = "sqlite:///./data/app.db"
    kill_switch: bool = False
    free_tier_only: bool = Field(default=True)

    youtube_channel_id: str = ""
    youtube_api_key: str = ""
    google_client_id: str = ""
    google_client_secret: str = ""
    google_oauth_redirect_uri: str = "http://localhost:8000/auth/callback"

    gemini_api_key: str = ""
    # Ordered free-tier chain (decision 2026-12-23): the first model is the
    # primary and the rest are fallbacks. Only free models can ever be listed;
    # billing is never activated, so a paid id would just answer 403 (plan §13).
    gemini_models: Annotated[list[str], NoDecode] = Field(default=["gemini-3.5-flash"])

    gmail_user: str = ""
    gmail_app_password: str = ""
    email_to: str = ""
    # Gmail SMTP (plan §7.3): STARTTLS on 587; overridable for tests/local relays.
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587

    admin_password: str = ""
    admin_password_hash: str = ""
    session_secret: str = ""
    hmac_secret: str = ""
    fernet_key: str = ""
    # Panel auth (plan §10.4, §11.1): stateless HMAC session cookie and an
    # in-memory login rate limit (decision 2026-12-24: memory, not SQLite).
    session_ttl_hours: int = 12
    login_max_attempts: int = 5
    login_lockout_minutes: int = 15

    ai_max_calls_per_day: int = 50
    ai_max_calls_per_run: int = 5
    ai_max_input_chars: int = 1500
    # On gemini-3.5-* the cap covers thinking + visible output: on 2026-12-26
    # the profile prompt spent 478 thinking tokens inside a 500 budget and
    # truncated the JSON (finish_reason=MAX_TOKENS). Still a low cap (§13),
    # but big enough for thinking (~480) + the ~373-token profile.
    ai_max_output_tokens: int = 2048
    ai_backoff_seconds: float = 2.0
    scheduler_interval_minutes: int = 30
    undo_window_minutes: int = 5
    # Action links expire after 72 h (plan §10.2) and one run caps its own
    # batch so a comment flood cannot turn into an email flood (plan §7.3).
    token_ttl_hours: int = 72
    email_max_per_run: int = 20
    style_bootstrap_max_examples: int = 200
    style_fewshot_examples: int = 8
    # Feedback loop (plan §8.4): refresh the profile every N edits or N days,
    # whichever comes first, and only when there is something new to learn.
    style_refresh_edits: int = 10
    style_refresh_days: int = 7
    # Emoji-only fallbacks (plan §9): palette first, then these settings.
    default_emoji_reply: str = ""
    emoji_only_fallback: str = ""

    @field_validator("gemini_models", mode="before")
    @classmethod
    def _split_model_chain(cls, value: object) -> object:
        """Accept the comma form used in .env files (``GEMINI_MODELS=a,b``).

        pydantic-settings decodes complex env values as JSON, so ``NoDecode``
        keeps the raw string and this validator does the friendly splitting.
        """
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @model_validator(mode="after")
    def _model_chain_not_empty(self) -> Settings:
        """A blank chain would silently disable draft generation: fail fast."""
        if not self.gemini_models:
            raise ValueError("GEMINI_MODELS must list at least one model")
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[Settings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> tuple[Any, ...]:
        """Load the dotenv file that matches ``APP_ENV`` (roadmap step 0.4)."""
        path = env_file_for(resolve_app_env())
        if path is None:
            return (init_settings, env_settings, file_secret_settings)
        dotenv = DotEnvSettingsSource(settings_cls, env_file=path)
        return (init_settings, env_settings, dotenv, file_secret_settings)


def get_settings() -> Settings:
    return Settings()
