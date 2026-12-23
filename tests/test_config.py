"""Environment selection for dev / prod / test (roadmap step 0.4).

The suite pins the whole selector: which file is read, that the process
environment beats the file, that ``test`` reads no file at all, and that a
missing or unknown ``APP_ENV`` fails fast instead of silently loading the
configuration of the other YouTube channel.
"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import (
    ENV_FILES,
    VALID_ENVS,
    ConfigError,
    Settings,
    get_settings,
    resolve_app_env,
)


def test_valid_environments_are_dev_prod_and_test() -> None:
    assert VALID_ENVS == ("dev", "prod", "test")
    assert ENV_FILES == {"dev": ".env.dev", "prod": ".env.prod", "test": None}


def test_missing_app_env_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_ENV", raising=False)
    with pytest.raises(ConfigError, match="APP_ENV is not set"):
        resolve_app_env()


def test_unknown_app_env_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "staging")
    with pytest.raises(ConfigError, match="unknown"):
        resolve_app_env()


def test_app_env_is_normalised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "  DEV ")
    assert resolve_app_env() == "dev"


def test_settings_cannot_be_built_without_app_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_ENV", raising=False)
    with pytest.raises(ConfigError, match="APP_ENV is not set"):
        get_settings()


def test_dev_reads_dotenv_dev(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".env.dev").write_text(
        "GEMINI_MODELS=dev-model-a,dev-model-b\nDATABASE_URL=sqlite:///./data/dev.db\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_ENV", "dev")

    settings = get_settings()

    assert settings.app_env == "dev"
    assert settings.gemini_models == ["dev-model-a", "dev-model-b"]
    assert settings.database_url == "sqlite:///./data/dev.db"


def test_prod_reads_dotenv_prod(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".env.prod").write_text(
        "GEMINI_MODELS=prod-model-a,prod-model-b\nDATABASE_URL=sqlite:///./data/app.db\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_ENV", "prod")

    settings = get_settings()

    assert settings.app_env == "prod"
    assert settings.gemini_models == ["prod-model-a", "prod-model-b"]
    assert settings.database_url == "sqlite:///./data/app.db"


def test_process_environment_beats_the_dotenv_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env.dev").write_text("GEMINI_MODELS=file-model\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("GEMINI_MODELS", "shell-model")

    assert get_settings().gemini_models == ["shell-model"]


def test_test_environment_reads_no_dotenv_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # both files exist and would change the values, but ``test`` must ignore them
    (tmp_path / ".env.dev").write_text("GEMINI_MODELS=from-dev-file\n", encoding="utf-8")
    (tmp_path / ".env.prod").write_text("GEMINI_MODELS=from-prod-file\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_ENV", "test")

    settings = get_settings()

    assert settings.app_env == "test"
    assert settings.gemini_models == ["gemini-3.5-flash"]  # field default, no file
    assert settings.database_url == "sqlite:///./data/app.db"


def test_empty_model_chain_fails_fast(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # a blank GEMINI_MODELS would silently disable generation: refuse to build
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("GEMINI_MODELS", " , ")

    with pytest.raises(ValidationError, match="at least one"):
        get_settings()


def test_missing_dotenv_file_fails_fast(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)  # empty directory: no .env.dev
    monkeypatch.setenv("APP_ENV", "dev")

    with pytest.raises(ConfigError, match=r"\.env\.dev"):
        get_settings()


def test_missing_file_error_names_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_ENV", "prod")

    with pytest.raises(ConfigError, match=r"\.env\.prod"):
        get_settings()


def test_settings_accept_explicit_values_without_a_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_ENV", "test")

    settings = Settings(youtube_channel_id="UC_explicit", gemini_models=["explicit-model"])

    assert settings.youtube_channel_id == "UC_explicit"
    assert settings.gemini_models == ["explicit-model"]
