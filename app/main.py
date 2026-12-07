import logging
import os
import sqlite3

from fastapi import FastAPI, status
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.sessions import SessionMiddleware

from . import auth, ratelimit
from .config import get_settings
from .database import check_database, engine
from .migrations import upgrade_to_head
from .routes.admin import router as admin_router
from .routes.auth import router as auth_router
from .routes.webhook import router as webhook_router

settings = get_settings()
logger = logging.getLogger(__name__)

logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
# httpx logs every request URL at INFO; Telegram/Slack/Discord URLs embed secrets.
for name in ("httpx", "httpcore"):
    logging.getLogger(name).setLevel(logging.WARNING)


# uvicorn access-log records carry (client, method, path, http_version, status).
_ACCESS_LOG_PATH_ARG = 2
_ACCESS_LOG_STATUS_ARG = 4


class _SuppressHealthAccessLog(logging.Filter):
    """Drop uvicorn access-log lines for successful /health probes (Coolify
    hits it every few seconds and drowns out real requests). Failed probes
    stay in the log."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) > _ACCESS_LOG_STATUS_ARG:
            healthy = args[_ACCESS_LOG_STATUS_ARG] == status.HTTP_200_OK
            return not (str(args[_ACCESS_LOG_PATH_ARG]) == "/health" and healthy)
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
    try:
        check_database()
    except (sqlite3.Error, SQLAlchemyError, OSError) as exc:
        # Class and SQLite error name only (e.g. SQLITE_CANTOPEN, SQLITE_BUSY):
        # driver messages may carry file paths or connection details.
        error_name = getattr(getattr(exc, "orig", exc), "sqlite_errorname", "")
        logger.warning("Health check failed: database unavailable (%s %s)", type(exc).__name__, error_name)
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={"status": "error"})
    return {"status": "ok"}

# Create or upgrade the schema (Alembic revisions in app/migrations/).
upgrade_to_head(engine)

static_dir = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=static_dir), name="static")

app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(webhook_router)
