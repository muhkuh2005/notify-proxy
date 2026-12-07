"""Authentication & authorization.

Three modes, chosen by env:

- **OAuth/OIDC mode** (when `OAUTH_ENABLED_PROVIDERS` is set): users log in via
  GitHub, Microsoft365, Google, GitLab (also self-hosted) or any OpenID Connect
  provider with a discovery URL (e.g. Authentik, Keycloak).
- **Proxy mode** (when `PROXY_AUTH_ENABLED` is true): an authenticating reverse
  proxy (e.g. the Authentik outpost / Traefik forwardAuth) passes the user in
  headers. Headers count only from `PROXY_AUTH_TRUSTED_PROXIES`. Combines with
  OAuth mode.
- **Basic mode** (default / fallback): the legacy single admin via HTTP Basic
  (`ADMIN_USER` / `ADMIN_PASSWORD`). Treated as an all-powerful admin.

In OAuth and proxy mode a successful login only *authenticates* — access
requires an `approved` status. Admins approve/block users.

Authorization helpers (`can_edit` / `can_view`) implement per-resource ownership:
an admin may touch everything; a regular user may edit only resources they own,
and may view/use resources they own or that are marked `global`.
"""
import ipaddress
import logging
import re
import secrets as _secrets
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from authlib.integrations.starlette_client import OAuth
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy.orm import Session

from . import audit, ratelimit, security_log
from .client_address import client_ip
from .config import env_flag, get_settings
from .database import get_db
from .models import User
from .util import now_utc

logger = logging.getLogger(__name__)


def oauth_enabled() -> bool:
    return get_settings().oauth_enabled


# ── Provider configuration ──────────────────────────────────────────────────
OIDC_DEFAULT_SCOPE = "openid email profile"
# Provider names end up in URL paths and env var names.
_PROVIDER_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    label: str
    kind: str  # "github" (REST profile) or "oidc" (ID token / userinfo claims)
    register_kwargs: dict = field(default_factory=dict)
    discovery_url: str | None = None
    # Compare the metadata `issuer` with the discovery URL before login
    # (v5.0.0-10.5.3). Off for Microsoft: its multi-tenant issuer is a template.
    check_issuer: bool = False
    # Treat the `email` claim as verified even without `email_verified: true`.
    trust_email: bool = False


def _oidc_config(name: str, label: str, discovery_url: str, client_id: str,
                 client_secret: str | None, scope: str, trust_email: bool = False) -> ProviderConfig:
    return ProviderConfig(
        name=name,
        label=label,
        kind="oidc",
        discovery_url=discovery_url,
        check_issuer=True,
        trust_email=trust_email,
        register_kwargs={
            "client_id": client_id,
            "client_secret": client_secret,
            "server_metadata_url": discovery_url,
            "client_kwargs": {"scope": scope, "code_challenge_method": "S256"},
        },
    )


def _provider_config(name: str, env: Mapping[str, str]) -> ProviderConfig | None:
    if name == "github":
        if not env.get("GITHUB_CLIENT_ID"):
            return None
        return ProviderConfig(name="github", label="GitHub", kind="github", register_kwargs={
            "client_id": env["GITHUB_CLIENT_ID"],
            "client_secret": env.get("GITHUB_CLIENT_SECRET"),
            "access_token_url": "https://github.com/login/oauth/access_token",
            "authorize_url": "https://github.com/login/oauth/authorize",
            "api_base_url": "https://api.github.com/",
            "client_kwargs": {"scope": "read:user user:email"},
        })
    if name == "microsoft":
        if not env.get("MICROSOFT_CLIENT_ID"):
            return None
        tenant = env.get("MICROSOFT_TENANT", "common")
        url = f"https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration"
        return ProviderConfig(name="microsoft", label="Microsoft", kind="oidc", discovery_url=url,
                              register_kwargs={
                                  "client_id": env["MICROSOFT_CLIENT_ID"],
                                  "client_secret": env.get("MICROSOFT_CLIENT_SECRET"),
                                  "server_metadata_url": url,
                                  "client_kwargs": {"scope": OIDC_DEFAULT_SCOPE},
                              })
    if name == "google":
        if not env.get("GOOGLE_CLIENT_ID"):
            return None
        return _oidc_config("google", "Google", "https://accounts.google.com/.well-known/openid-configuration",
                            env["GOOGLE_CLIENT_ID"], env.get("GOOGLE_CLIENT_SECRET"), OIDC_DEFAULT_SCOPE)
    if name == "gitlab":
        if not env.get("GITLAB_CLIENT_ID"):
            return None
        base = (env.get("GITLAB_BASE_URL") or "https://gitlab.com").rstrip("/")
        return _oidc_config("gitlab", "GitLab", f"{base}/.well-known/openid-configuration",
                            env["GITLAB_CLIENT_ID"], env.get("GITLAB_CLIENT_SECRET"), OIDC_DEFAULT_SCOPE)
    # Any other name: a generic OIDC provider configured via OIDC_<NAME>_*.
    prefix = f"OIDC_{name.upper().replace('-', '_')}_"
    discovery_url = env.get(prefix + "DISCOVERY_URL")
    client_id = env.get(prefix + "CLIENT_ID")
    if not (discovery_url and client_id):
        return None
    return _oidc_config(
        name,
        env.get(prefix + "LABEL") or name.capitalize(),
        discovery_url,
        client_id,
        env.get(prefix + "CLIENT_SECRET"),
        env.get(prefix + "SCOPE") or OIDC_DEFAULT_SCOPE,
        trust_email=env_flag(env, prefix + "TRUST_EMAIL"),
    )


def build_provider_configs(enabled: Sequence[str], env: Mapping[str, str]) -> dict[str, ProviderConfig]:
    """Configs for every enabled provider that has the env it needs."""
    # The warnings leave out the provider name: CodeQL classes the value of
    # OAUTH_ENABLED_PROVIDERS as a credential (py/clear-text-logging-sensitive-data).
    configs: dict[str, ProviderConfig] = {}
    for name in enabled:
        if not _PROVIDER_NAME.match(name):
            logger.warning("OAUTH_ENABLED_PROVIDERS: ignoring an entry that is not a valid provider name")
            continue
        cfg = _provider_config(name, env)
        if cfg is None:
            logger.warning("OAUTH_ENABLED_PROVIDERS: an enabled provider lacks its client id or discovery URL")
            continue
        configs[name] = cfg
    return configs


def issuer_matches(issuer: str | None, discovery_url: str | None) -> bool:
    """True when the metadata issuer is the one the discovery URL belongs to."""
    if not issuer or not discovery_url:
        return False
    return discovery_url == issuer.rstrip("/") + "/.well-known/openid-configuration"


# ── Authlib provider registration ───────────────────────────────────────────
oauth = OAuth()
PROVIDERS: dict[str, ProviderConfig] = {}


def _register_providers() -> None:
    settings = get_settings()
    configs = build_provider_configs(settings.oauth_enabled_providers, settings.env)
    PROVIDERS.clear()
    PROVIDERS.update(configs)
    for name, cfg in configs.items():
        oauth.register(name=name, **cfg.register_kwargs)


_register_providers()


def available_providers() -> list[str]:
    """Providers that are both enabled and have credentials registered."""
    return [p for p in get_settings().oauth_enabled_providers if oauth.create_client(p) is not None]


def provider_label(name: str) -> str:
    cfg = PROVIDERS.get(name)
    return cfg.label if cfg else name.capitalize()


def provider_trusts_email(name: str) -> bool:
    cfg = PROVIDERS.get(name)
    return bool(cfg and cfg.trust_email)


# ── Proxy (trusted header) configuration ────────────────────────────────────
PROXY_PROVIDER = "proxy"
PROXY_HEADER_MAX_LEN = 320


def proxy_auth_enabled() -> bool:
    return get_settings().proxy_auth_enabled


def login_enabled() -> bool:
    """True when users log in (OAuth and/or proxy) instead of Basic auth."""
    return oauth_enabled() or proxy_auth_enabled()


# ── User upsert from provider userinfo ──────────────────────────────────────
def upsert_user(
    db: Session,
    provider: str,
    sub: str,
    email: str | None,
    name: str | None,
    email_verified: bool = False,
) -> User:
    sub = str(sub)
    u = db.query(User).filter(User.provider == provider, User.provider_sub == sub).first()
    # The admin-email bootstrap is a privilege decision, so it must key off a
    # provider-*verified* email — never an unverified or attacker-supplied one.
    admin_emails = get_settings().oauth_admin_emails
    is_admin_email = bool(email) and email_verified and email.lower() in admin_emails

    if u is None:
        first_ever = db.query(User).count() == 0
        make_admin = is_admin_email or (not admin_emails and first_ever)
        u = User(
            provider=provider,
            provider_sub=sub,
            email=email,
            name=name,
            role="admin" if make_admin else "user",
            status="approved" if make_admin else "pending",
        )
        db.add(u)
        db.flush()  # assigns u.id for the audit rows
        audit.record(db, None, "user.created", u.id, u.display)
        if make_admin:
            audit.record(db, None, "user.promoted", u.id, u.display)
    else:
        if email:
            u.email = email
        if name:
            u.name = name
        if is_admin_email:
            if u.role != "admin":
                audit.record(db, None, "user.promoted", u.id, u.display)
            u.role = "admin"
            if u.status == "pending":
                u.status = "approved"
    u.last_login = now_utc()
    db.commit()
    db.refresh(u)
    return u


# ── Basic-auth fallback (single admin) ──────────────────────────────────────
_basic = HTTPBasic(auto_error=False)


def _basic_admin() -> User:
    """A transient (unsaved) admin user representing the Basic-auth operator."""
    return User(
        id=None, provider="basic", provider_sub="admin", name=get_settings().admin_user,
        role="admin", status="approved",
    )


def _check_basic(request: Request, credentials: HTTPBasicCredentials | None) -> User:
    """The Basic admin, or 401; 429 while the client has RATELIMIT_LOGIN_PER_MIN
    failed Basic logins in the last minute (v5.0.0-6.3.1).

    The limit is checked before the credentials are compared, so a limited
    client learns nothing about a guess; only wrong credentials are counted.
    """
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        headers={"WWW-Authenticate": 'Basic realm="notify-proxy admin"'},
    )
    settings = get_settings()
    if credentials is None or not settings.admin_password:
        security_log.log_event(logging.WARNING, "auth.basic_failure", request,
                               reason="no_credentials" if credentials is None else "bad_credentials",
                               user=credentials and credentials.username)
        raise unauthorized  # not a login attempt: not counted
    limited = ratelimit.enabled()
    if limited:
        ip, now = client_ip(request), time.monotonic()
        if ratelimit.basic_login_limited(ip, now):
            if ratelimit.basic_first_denial(ip, now):
                security_log.log_event(logging.WARNING, "ratelimit.exceeded", request,
                                       bucket="basic", limit=settings.ratelimit_login_per_min)
            # No WWW-Authenticate: the browser shows this instead of a new prompt.
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="rate limit exceeded")
    ok_user = _secrets.compare_digest(credentials.username.encode(), settings.admin_user.encode())
    ok_pass = _secrets.compare_digest(credentials.password.encode(), settings.admin_password.encode())
    if not (ok_user and ok_pass):
        if limited:
            ratelimit.record_basic_failure(ip, now)
        security_log.log_event(logging.WARNING, "auth.basic_failure", request,
                               reason="bad_credentials", user=credentials.username)
        raise unauthorized
    return _basic_admin()


def _from_trusted_proxy(request: Request) -> bool:
    client = getattr(request, "client", None)
    if client is None:
        return False
    try:
        peer = ipaddress.ip_address(client.host)
    except ValueError:
        return False
    return any(peer in net for net in get_settings().proxy_trusted_networks)


def _header(request: Request, name: str) -> str | None:
    raw = request.headers.get(name.lower())
    if not raw:
        return None
    # Starlette decodes header bytes as latin-1; proxies send UTF-8.
    try:
        value = raw.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        value = raw
    value = value.strip()[:PROXY_HEADER_MAX_LEN]
    return value or None


_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _is_cross_site(request: Request) -> bool:
    """True for a browser request that another site triggered (v5.0.0-3.5.1).

    Browsers attach Basic credentials and the proxy's login cookie to
    cross-site requests, and the SameSite=Lax OAuth session cookie to requests
    from sibling subdomains, so a state-changing request must prove it comes
    from this origin.
    """
    if getattr(request, "method", "GET").upper() in _SAFE_METHODS:
        return False
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site:
        return fetch_site not in ("same-origin", "none")
    # Browsers send Sec-Fetch-* only to HTTPS (and localhost) origins.
    origin = request.headers.get("origin")
    if origin:
        return not _is_own_origin(origin, request.headers.get("host", ""))
    return False  # no browser metadata: not a browser, so no CSRF


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _endpoint(url: str) -> tuple[str, str, int | None] | None:
    """(scheme, lowercase host, port with the scheme's default filled in), or
    None when the URL names no host (e.g. `null`, `file://`)."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if not parts.hostname:
        return None
    scheme = parts.scheme.lower()
    return scheme, parts.hostname, port or _DEFAULT_PORTS.get(scheme)


def _is_own_origin(origin: str, host: str) -> bool:
    """Origin names this app: by the Host header, or by BASE_URL when a reverse
    proxy rewrites Host. Browsers drop default ports from Origin, so ports are
    compared with the default filled in."""
    own = _endpoint(origin)
    if own is None:
        return False
    scheme, hostname, port = own
    # Host carries no scheme: read it with the origin's, as before.
    by_host = _endpoint(f"{scheme}://{host}") if host else None
    if by_host is not None and by_host[1:] == (hostname, port):
        return True
    base_url = get_settings().base_url
    return bool(base_url) and _endpoint(base_url) == own


def reject_cross_site(request: Request) -> None:
    """403 for a cross-site state-changing request, in every auth mode.

    Runs first in every require_* guard body, so a forged request never acts
    and, without an Authorization header, never opens a Basic login prompt.
    Routes without a guard are not checked: `/webhook/*` and `/health`
    (server-to-server) and the GET-only login, logout and OAuth routes.
    """
    if not _is_cross_site(request):
        return
    headers = request.headers
    logger.warning(
        "Rejected cross-site request: Sec-Fetch-Site=%r Origin=%r Host=%r BASE_URL set=%s. "
        "If this was your own admin page behind a proxy that rewrites Host, set BASE_URL to the public URL.",
        security_log.for_log(headers.get("sec-fetch-site")), security_log.for_log(headers.get("origin")),
        security_log.for_log(headers.get("host")), bool(get_settings().base_url),
    )
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-site request rejected")


def _proxy_user(request: Request, db: Session) -> User | None:
    """The user the trusted proxy asserts, created or updated on the fly.

    An identity header from an untrusted peer logs auth.login_failure; a
    created or changed user record logs auth.login_success (RFC 0011).
    """
    settings = get_settings()
    sub = _header(request, settings.proxy_auth_uid_header)
    if not _from_trusted_proxy(request):
        if sub:
            security_log.log_event(logging.WARNING, "auth.login_failure", request,
                                   provider=PROXY_PROVIDER, reason="untrusted_peer", user=sub)
        return None
    if not sub:
        return None
    email = _header(request, settings.proxy_auth_email_header)
    name = _header(request, settings.proxy_auth_name_header)
    u = db.query(User).filter(User.provider == PROXY_PROVIDER, User.provider_sub == sub).first()
    promotion_due = (
        settings.proxy_auth_trust_email and bool(email) and email.lower() in settings.oauth_admin_emails
        and u is not None and not (u.is_admin and u.is_approved)
    )
    # Skip the write when nothing changed (upsert_user never clears a field).
    if u is not None and not promotion_due and email in (None, u.email) and name in (None, u.name):
        return u
    u = upsert_user(db, PROXY_PROVIDER, sub, email, name, email_verified=settings.proxy_auth_trust_email)
    security_log.log_event(logging.INFO, "auth.login_success", request, provider=PROXY_PROVIDER,
                           user_id=u.id, user=u.email or u.name or u.provider_sub, status=u.status)
    return u


def _session_user(request: Request, db: Session) -> User | None:
    if proxy_auth_enabled():
        u = _proxy_user(request, db)
        if u is not None:
            return u
    if not oauth_enabled():
        return None  # proxy-only mode has no session cookie
    uid = request.session.get("uid")
    if not uid:
        return None
    return db.query(User).filter(User.id == uid).first()


def _redirect(path: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_303_SEE_OTHER, headers={"Location": path})


def _log_blocked(request: Request, u: User) -> None:
    security_log.log_event(logging.WARNING, "auth.login_denied", request, provider=u.provider,
                           reason="blocked", user_id=u.id, user=u.email or u.name or u.provider_sub)


# ── FastAPI dependencies ────────────────────────────────────────────────────
def require_login(
    request: Request,
    db: Session = Depends(get_db),
    credentials: HTTPBasicCredentials | None = Depends(_basic),
) -> User:
    """Any authenticated principal (used for the 'pending approval' page)."""
    reject_cross_site(request)
    if not login_enabled():
        return _check_basic(request, credentials)
    u = _session_user(request, db)
    if u is None:
        raise _redirect("/login")
    return u


def require_user(
    request: Request,
    db: Session = Depends(get_db),
    credentials: HTTPBasicCredentials | None = Depends(_basic),
) -> User:
    """An approved user (or admin). Pending -> /pending, blocked -> 403."""
    reject_cross_site(request)
    if not login_enabled():
        return _check_basic(request, credentials)
    u = _session_user(request, db)
    if u is None:
        raise _redirect("/login")
    if u.status == "blocked":
        _log_blocked(request, u)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account blocked")
    if u.is_approved:
        return u
    raise _redirect("/pending")


def require_admin(
    request: Request,
    db: Session = Depends(get_db),
    credentials: HTTPBasicCredentials | None = Depends(_basic),
) -> User:
    reject_cross_site(request)
    if not login_enabled():
        return _check_basic(request, credentials)
    u = _session_user(request, db)
    if u is None:
        raise _redirect("/login")
    if u.status == "blocked":
        _log_blocked(request, u)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account blocked")
    if not u.is_admin:
        raise security_log.AccessDenied("Admin only", "admin_only", u)
    return u


# ── Authorization helpers (per-resource ownership) ──────────────────────────
def can_edit(user: User, owner_id: int | None) -> bool:
    return user.is_admin or (owner_id is not None and owner_id == user.id)


def can_view(user: User, owner_id: int | None, visibility: str | None) -> bool:
    return user.is_admin or visibility == "global" or (owner_id is not None and owner_id == user.id)
