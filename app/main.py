import logging
import os

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from starlette.middleware.sessions import SessionMiddleware

from . import auth, ratelimit
from .database import Base, engine
from .routes.admin import router as admin_router
from .routes.auth import router as auth_router
from .routes.webhook import router as webhook_router

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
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

if auth.oauth_enabled():
    # OAuth mode: a signed session cookie is mandatory; Basic password is not used.
    if not os.environ.get("SESSION_SECRET"):
        raise RuntimeError("SESSION_SECRET must be set when OAUTH_ENABLED_PROVIDERS is configured.")
    if not auth.available_providers():
        raise RuntimeError(
            "OAUTH_ENABLED_PROVIDERS is set but no provider has credentials. Set "
            "<NAME>_CLIENT_ID for github/microsoft/google/gitlab, or "
            "OIDC_<NAME>_DISCOVERY_URL and OIDC_<NAME>_CLIENT_ID for a generic OIDC provider."
        )
if auth.proxy_auth_enabled():
    # Proxy mode: identity headers are only safe from known proxy addresses.
    auth.parse_trusted_proxies(auth.PROXY_TRUSTED_PROXIES_RAW)  # raises on a bad entry
    if not auth.PROXY_TRUSTED_NETWORKS:
        raise RuntimeError(
            "PROXY_AUTH_ENABLED is set but PROXY_AUTH_TRUSTED_PROXIES is empty. "
            "List the address or network of the authenticating proxy."
        )
if not auth.login_enabled() and os.environ.get("ADMIN_PASSWORD", "") in ("", "changeme"):
    # Basic mode: refuse to boot with an unset/default password — the admin UI
    # has no other auth gate, so a weak password exposes every stored bot token.
    raise RuntimeError(
        "ADMIN_PASSWORD is unset or still 'changeme'. Set a strong ADMIN_PASSWORD, "
        "or enable OAuth via OAUTH_ENABLED_PROVIDERS or proxy login via PROXY_AUTH_ENABLED."
    )


app = FastAPI(title="notify-proxy", docs_url=None, redoc_url=None)

if ratelimit.enabled():
    app.add_middleware(ratelimit.RateLimitMiddleware)

if auth.oauth_enabled():
    app.add_middleware(
        SessionMiddleware,
        secret_key=os.environ["SESSION_SECRET"],
        same_site="lax",
        https_only=auth.BASE_URL.startswith("https"),
    )

@app.get("/health")
def health():
    return {"status": "ok"}

Base.metadata.create_all(bind=engine)

# Additive migrations for columns added after initial deploy
with engine.connect() as _conn:
    for _stmt in [
        "ALTER TABLE projects ADD COLUMN coolify_uuid TEXT",
        "ALTER TABLE projects ADD COLUMN is_default INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE projects ADD COLUMN filter_mode TEXT NOT NULL DEFAULT 'all'",
        "ALTER TABLE projects ADD COLUMN coolify_server_uuid TEXT",
        "ALTER TABLE projects ADD COLUMN coolify_project_name TEXT",
        "ALTER TABLE destinations ADD COLUMN bot_id INTEGER REFERENCES bots(id)",
        "ALTER TABLE destinations ADD COLUMN ntfy_topic TEXT",
        "ALTER TABLE destinations ADD COLUMN telegram_chat_label TEXT",
        "ALTER TABLE destinations ADD COLUMN filter_mode TEXT",
        "ALTER TABLE destinations ADD COLUMN last_test_ok INTEGER",
        "ALTER TABLE bots ADD COLUMN mattermost_url TEXT",
        "ALTER TABLE bots ADD COLUMN mattermost_token TEXT",
        "ALTER TABLE bots ADD COLUMN mattermost_team TEXT",
        "ALTER TABLE destinations ADD COLUMN mattermost_target TEXT",
        "ALTER TABLE destinations ADD COLUMN mattermost_channel_id TEXT",
        "ALTER TABLE bots ADD COLUMN owner_id INTEGER REFERENCES users(id)",
        "ALTER TABLE bots ADD COLUMN visibility TEXT NOT NULL DEFAULT 'private'",
        "ALTER TABLE destinations ADD COLUMN owner_id INTEGER REFERENCES users(id)",
        "ALTER TABLE destinations ADD COLUMN visibility TEXT NOT NULL DEFAULT 'private'",
        "ALTER TABLE bots ADD COLUMN slack_url TEXT",
        "ALTER TABLE bots ADD COLUMN discord_url TEXT",
        "ALTER TABLE bots ADD COLUMN smtp_host TEXT",
        "ALTER TABLE bots ADD COLUMN smtp_port INTEGER",
        "ALTER TABLE bots ADD COLUMN smtp_user TEXT",
        "ALTER TABLE bots ADD COLUMN smtp_password TEXT",
        "ALTER TABLE bots ADD COLUMN smtp_from TEXT",
        "ALTER TABLE bots ADD COLUMN smtp_use_tls INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE destinations ADD COLUMN email_to TEXT",
        "ALTER TABLE destinations ADD COLUMN ntfy_priority INTEGER",
        "ALTER TABLE projects ADD COLUMN event_filter TEXT NOT NULL DEFAULT 'all'",
        "ALTER TABLE destinations ADD COLUMN event_filter TEXT",
    ]:
        try:
            _conn.execute(text(_stmt))
            _conn.commit()
        except Exception:
            pass

static_dir = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=static_dir), name="static")

app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(webhook_router)
