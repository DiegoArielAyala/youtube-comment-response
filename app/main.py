from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.ai import ensure_free_tier
from app.config import get_settings


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Plan §13: the process must never come up with paid fallbacks available.
    ensure_free_tier(get_settings())
    yield


app = FastAPI(title="YouTube Comment Responder", lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str | bool]:
    settings = get_settings()
    return {
        "status": "ok",
        "env": settings.app_env,
        "free_tier_only": settings.free_tier_only,
        "kill_switch": settings.kill_switch,
    }
