import logging
import os
import sqlite3

from fastapi import FastAPI, Request, status
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.sessions import SessionMiddleware

from . import auth, ratelimit, security_headers, security_log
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
# authlib logs the PKCE code verifier at DEBUG during the OIDC login redirect.
for name in ("httpx", "httpcore", "authlib"):
    logging.getLogger(name).setLevel(logging.WARNING)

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

# Added last, so it is the outermost layer: rate-limit answers get the headers too.
app.add_middleware(security_headers.SecurityHeadersMiddleware)


@app.exception_handler(security_log.AccessDenied)
async def _log_access_denied(request: Request, exc: security_log.AccessDenied):
    """authz.denied (RFC 0011), then the default HTTPException answer."""
    security_log.log_event(logging.WARNING, "authz.denied", request,
                           reason=exc.reason, user_id=exc.user_id, user=exc.user)
    return await http_exception_handler(request, exc)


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
