import logging
import os

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from . import auth, ratelimit
from .config import get_settings
from .database import engine
from .migrations import upgrade_to_head
from .routes.admin import router as admin_router
from .routes.auth import router as auth_router
from .routes.webhook import router as webhook_router

settings = get_settings()

logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)


# uvicorn access-log records carry (client, method, path, http_version, status).
_ACCESS_LOG_PATH_ARG = 2


class _SuppressHealthAccessLog(logging.Filter):
    """Drop uvicorn access-log lines for the /health probe (Coolify hits it
    every few seconds and drowns out real requests)."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) > _ACCESS_LOG_PATH_ARG:
            return str(args[_ACCESS_LOG_PATH_ARG]) != "/health"
        return True


logging.getLogger("uvicorn.access").addFilter(_SuppressHealthAccessLog())

# Refuse to boot with an unsafe or incomplete auth configuration.
settings.validate(auth.available_providers())

app = FastAPI(title="notify-proxy", docs_url=None, redoc_url=None)

if ratelimit.enabled():
    app.add_middleware(ratelimit.RateLimitMiddleware)

if auth.oauth_enabled():
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret,
        same_site="lax",
        https_only=settings.base_url.startswith("https"),
    )

@app.get("/health")
def health():
    return {"status": "ok"}

# Create or upgrade the schema (Alembic revisions in app/migrations/).
upgrade_to_head(engine)

static_dir = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=static_dir), name="static")

app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(webhook_router)
