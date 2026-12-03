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
import os
import re
import secrets as _secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from authlib.integrations.starlette_client import OAuth
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy.orm import Session

from .database import get_db
from .models import User
from .util import now_utc

logger = logging.getLogger(__name__)

ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
ENABLED_PROVIDERS = [p.strip().lower() for p in os.environ.get("OAUTH_ENABLED_PROVIDERS", "").split(",") if p.strip()]
ADMIN_EMAILS = {e.strip().lower() for e in os.environ.get("OAUTH_ADMIN_EMAILS", "").split(",") if e.strip()}
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")


def _env_flag(env: Mapping[str, str], key: str) -> bool:
    return env.get(key, "").strip().lower() in ("1", "true", "yes", "on")


def oauth_enabled() -> bool:
    return bool(ENABLED_PROVIDERS)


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
        trust_email=_env_flag(env, prefix + "TRUST_EMAIL"),
    )


def build_provider_configs(enabled: list[str], env: Mapping[str, str]) -> dict[str, ProviderConfig]:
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
    configs = build_provider_configs(ENABLED_PROVIDERS, os.environ)
    PROVIDERS.clear()
    PROVIDERS.update(configs)
    for name, cfg in configs.items():
        oauth.register(name=name, **cfg.register_kwargs)


_register_providers()


def available_providers() -> list[str]:
    """Providers that are both enabled and have credentials registered."""
    return [p for p in ENABLED_PROVIDERS if oauth.create_client(p) is not None]


def provider_label(name: str) -> str:
    cfg = PROVIDERS.get(name)
    return cfg.label if cfg else name.capitalize()


def provider_trusts_email(name: str) -> bool:
    cfg = PROVIDERS.get(name)
    return bool(cfg and cfg.trust_email)


# ── Proxy (trusted header) configuration ────────────────────────────────────
def parse_trusted_proxies(raw: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    networks = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            networks.append(ipaddress.ip_network(part, strict=False))
        except ValueError as exc:
            raise ValueError(f"PROXY_AUTH_TRUSTED_PROXIES: invalid address or network {part!r}") from exc
    return networks


PROXY_AUTH_ENABLED = _env_flag(os.environ, "PROXY_AUTH_ENABLED")
def _trusted_networks_or_none(raw: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """Parsed networks, or none at all if any entry is invalid.

    main.py reports the error at boot; never trust a half-parsed list.
    """
    try:
        return parse_trusted_proxies(raw)
    except ValueError:
        return []


PROXY_TRUSTED_PROXIES_RAW = os.environ.get("PROXY_AUTH_TRUSTED_PROXIES", "")
PROXY_TRUSTED_NETWORKS = _trusted_networks_or_none(PROXY_TRUSTED_PROXIES_RAW)
PROXY_UID_HEADER = os.environ.get("PROXY_AUTH_UID_HEADER", "X-authentik-uid")
PROXY_EMAIL_HEADER = os.environ.get("PROXY_AUTH_EMAIL_HEADER", "X-authentik-email")
PROXY_NAME_HEADER = os.environ.get("PROXY_AUTH_NAME_HEADER", "X-authentik-name")
PROXY_TRUST_EMAIL = _env_flag(os.environ, "PROXY_AUTH_TRUST_EMAIL")
PROXY_LOGOUT_URL = os.environ.get("PROXY_AUTH_LOGOUT_URL", "")
PROXY_PROVIDER = "proxy"
PROXY_HEADER_MAX_LEN = 320


def proxy_auth_enabled() -> bool:
    return PROXY_AUTH_ENABLED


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
    is_admin_email = bool(email) and email_verified and email.lower() in ADMIN_EMAILS

    if u is None:
        first_ever = db.query(User).count() == 0
        make_admin = is_admin_email or (not ADMIN_EMAILS and first_ever)
        u = User(
            provider=provider,
            provider_sub=sub,
            email=email,
            name=name,
            role="admin" if make_admin else "user",
            status="approved" if make_admin else "pending",
        )
        db.add(u)
    else:
        if email:
            u.email = email
        if name:
            u.name = name
        if is_admin_email:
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
    return User(id=None, provider="basic", provider_sub="admin", name=ADMIN_USER, role="admin", status="approved")


def _check_basic(credentials: HTTPBasicCredentials | None) -> User:
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        headers={"WWW-Authenticate": 'Basic realm="notify-proxy admin"'},
    )
    if credentials is None or not ADMIN_PASSWORD:
        raise unauthorized
    ok_user = _secrets.compare_digest(credentials.username.encode(), ADMIN_USER.encode())
    ok_pass = _secrets.compare_digest(credentials.password.encode(), ADMIN_PASSWORD.encode())
    if not (ok_user and ok_pass):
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
    return any(peer in net for net in PROXY_TRUSTED_NETWORKS)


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

    The proxy's login cookie rides along on every request, so a state-changing
    request must prove it comes from this origin.
    """
    if getattr(request, "method", "GET").upper() in _SAFE_METHODS:
        return False
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site:
        return fetch_site not in ("same-origin", "none")
    origin = request.headers.get("origin")
    if origin:
        return urlsplit(origin).netloc.lower() != request.headers.get("host", "").lower()
    return False  # no browser metadata: not a browser, so no CSRF


def _proxy_user(request: Request, db: Session) -> User | None:
    """The user the trusted proxy asserts, created or updated on the fly."""
    if not _from_trusted_proxy(request):
        return None
    sub = _header(request, PROXY_UID_HEADER)
    if not sub:
        return None
    if _is_cross_site(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-site request rejected")
    email = _header(request, PROXY_EMAIL_HEADER)
    name = _header(request, PROXY_NAME_HEADER)
    u = db.query(User).filter(User.provider == PROXY_PROVIDER, User.provider_sub == sub).first()
    promotion_due = (
        PROXY_TRUST_EMAIL and bool(email) and email.lower() in ADMIN_EMAILS
        and u is not None and not (u.is_admin and u.is_approved)
    )
    # Skip the write when nothing changed (upsert_user never clears a field).
    if u is not None and not promotion_due and email in (None, u.email) and name in (None, u.name):
        return u
    return upsert_user(db, PROXY_PROVIDER, sub, email, name, email_verified=PROXY_TRUST_EMAIL)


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


# ── FastAPI dependencies ────────────────────────────────────────────────────
def require_login(
    request: Request,
    db: Session = Depends(get_db),
    credentials: HTTPBasicCredentials | None = Depends(_basic),
) -> User:
    """Any authenticated principal (used for the 'pending approval' page)."""
    if not login_enabled():
        return _check_basic(credentials)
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
    if not login_enabled():
        return _check_basic(credentials)
    u = _session_user(request, db)
    if u is None:
        raise _redirect("/login")
    if u.status == "blocked":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account blocked")
    if u.is_approved:
        return u
    raise _redirect("/pending")


def require_admin(
    request: Request,
    db: Session = Depends(get_db),
    credentials: HTTPBasicCredentials | None = Depends(_basic),
) -> User:
    if not login_enabled():
        return _check_basic(credentials)
    u = _session_user(request, db)
    if u is None:
        raise _redirect("/login")
    if not u.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin only")
    return u


# ── Authorization helpers (per-resource ownership) ──────────────────────────
def can_edit(user: User, owner_id: int | None) -> bool:
    return user.is_admin or (owner_id is not None and owner_id == user.id)


def can_view(user: User, owner_id: int | None, visibility: str | None) -> bool:
    return user.is_admin or visibility == "global" or (owner_id is not None and owner_id == user.id)
