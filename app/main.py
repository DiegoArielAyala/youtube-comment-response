from fastapi import FastAPI

from app.config import get_settings

app = FastAPI(title="YouTube Comment Responder")


@app.get("/health")
def health() -> dict[str, str | bool]:
    settings = get_settings()
    return {
        "status": "ok",
        "env": settings.app_env,
        "free_tier_only": settings.free_tier_only,
        "kill_switch": settings.kill_switch,
    }
