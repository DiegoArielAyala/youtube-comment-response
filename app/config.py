from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "local"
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
    gemini_model: str = "gemini-3.5-flash"

    gmail_user: str = ""
    gmail_app_password: str = ""
    email_to: str = ""

    admin_password: str = ""
    admin_password_hash: str = ""
    session_secret: str = ""
    hmac_secret: str = ""
    fernet_key: str = ""

    ai_max_calls_per_day: int = 50
    ai_max_calls_per_run: int = 5
    ai_max_input_chars: int = 1500
    ai_max_output_tokens: int = 300
    scheduler_interval_minutes: int = 30
    undo_window_minutes: int = 5


def get_settings() -> Settings:
    return Settings()
