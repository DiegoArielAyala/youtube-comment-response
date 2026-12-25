from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response

from app.ai import ensure_free_tier
from app.auth import LoginRequired
from app.config import get_settings
from app.routes.panel import login_required_handler
from app.routes.panel import router as panel_router
from app.routes.review import router as review_router


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Plan §13: the process must never come up with paid fallbacks available.
    ensure_free_tier(get_settings())
    yield


app = FastAPI(title="YouTube Comment Responder", lifespan=lifespan)
app.include_router(review_router)
app.include_router(panel_router)
# No valid session: GET falls back to the login form, a POST is forbidden.
app.add_exception_handler(LoginRequired, login_required_handler)


@app.middleware("http")
async def _no_referrer(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    # Plan §11.5: pages carrying action tokens must not leak their URLs.
    response = await call_next(request)
    response.headers["referrer-policy"] = "no-referrer"
    return response


@app.get("/health")
def health() -> dict[str, str | bool]:
    settings = get_settings()
    return {
        "status": "ok",
        "env": settings.app_env,
        "free_tier_only": settings.free_tier_only,
        "kill_switch": settings.kill_switch,
    }
