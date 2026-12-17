"""Process configuration, read from the environment in one place.

`Settings.from_env` parses every variable the app reads; `get_settings` parses
`os.environ` once and caches the result. Modules call `get_settings()` when they
need a value instead of reading `os.environ` themselves, so tests can swap the
whole configuration with `set_settings` instead of patching module globals or
starting a child interpreter.

Variables whose names are only known at runtime (`OIDC_<NAME>_*`, the
`<NAME>_CLIENT_ID` of an OAuth provider, the env fallback of
`settings_store.get_setting`) are looked up in `Settings.env`, a read-only copy
of the mapping the settings were parsed from.
"""
import ipaddress
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from types import MappingProxyType

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

DEFAULT_DATABASE_URL = "sqlite:////data/notify-proxy.db"
# Peers whose X-Forwarded-For is believed when TRUSTED_PROXIES is unset or empty:
# loopback and the private ranges, where a reverse proxy on a Docker network lives.
DEFAULT_TRUSTED_PROXIES = "127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"


def env_flag(env: Mapping[str, str], key: str) -> bool:
    return env.get(key, "").strip().lower() in ("1", "true", "yes", "on")


def _csv(raw: str) -> list[str]:
    return [part.strip().lower() for part in raw.split(",") if part.strip()]


def parse_trusted_proxies(raw: str, name: str) -> list[IPNetwork]:
    """Comma list of addresses/networks; `name` (the variable) goes into the error."""
    networks = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            networks.append(ipaddress.ip_network(part, strict=False))
        except ValueError as exc:
            raise ValueError(f"{name}: invalid address or network {part!r}") from exc
    return networks


def trusted_networks_or_none(raw: str) -> list[IPNetwork]:
    """Parsed networks, or none at all if any entry is invalid.

    `Settings.validate` reports the error at boot; never trust a half-parsed list.
    """
    try:
        return parse_trusted_proxies(raw, "PROXY_AUTH_TRUSTED_PROXIES")
    except ValueError:
        return []


@dataclass(frozen=True)
class Settings:
    # Secrets and the raw env stay out of repr() so a logged Settings leaks nothing.
    database_url: str = field(default=DEFAULT_DATABASE_URL, repr=False)  # may hold a DB password
    log_level: str = "INFO"
    session_secret: str = field(default="", repr=False)
    token_encryption_key: str = field(default="", repr=False)

    # Basic mode
    admin_user: str = "admin"
    admin_password: str = field(default="", repr=False)

    # OAuth/OIDC mode
    oauth_enabled_providers: tuple[str, ...] = ()
    oauth_admin_emails: frozenset[str] = frozenset()
    base_url: str = ""

    # Proxy (trusted header) mode
    proxy_auth_enabled: bool = False
    proxy_auth_trusted_proxies: str = ""
    proxy_auth_uid_header: str = "X-authentik-uid"
    proxy_auth_email_header: str = "X-authentik-email"
    proxy_auth_name_header: str = "X-authentik-name"
    proxy_auth_trust_email: bool = False
    proxy_auth_logout_url: str = ""

    # Coolify
    coolify_incoming_token: str = field(default="", repr=False)
    coolify_base_url: str = ""
    coolify_token: str = field(default="", repr=False)

    verification_bot_token: str = field(default="", repr=False)
    notify_retry_attempts: int = 3

    # Rate limiting
    ratelimit_enabled: bool = True
    ratelimit_login_per_min: int = 10
    ratelimit_webhook_per_min: int = 120
    # Peers whose X-Forwarded-For names the client: "" = DEFAULT_TRUSTED_PROXIES, "none" = nobody.
    trusted_proxies: str = ""

    env: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}), repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Settings":
        """Parse settings from an environment mapping (normally `os.environ`)."""
        return cls(
            database_url=env.get("DATABASE_URL", DEFAULT_DATABASE_URL),
            log_level=env.get("LOG_LEVEL", "INFO"),
            session_secret=env.get("SESSION_SECRET", ""),
            token_encryption_key=env.get("TOKEN_ENCRYPTION_KEY", "").strip(),
            admin_user=env.get("ADMIN_USER", "admin"),
            admin_password=env.get("ADMIN_PASSWORD", ""),
            oauth_enabled_providers=tuple(_csv(env.get("OAUTH_ENABLED_PROVIDERS", ""))),
            oauth_admin_emails=frozenset(_csv(env.get("OAUTH_ADMIN_EMAILS", ""))),
            base_url=env.get("BASE_URL", "").rstrip("/"),
            proxy_auth_enabled=env_flag(env, "PROXY_AUTH_ENABLED"),
            proxy_auth_trusted_proxies=env.get("PROXY_AUTH_TRUSTED_PROXIES", ""),
            proxy_auth_uid_header=env.get("PROXY_AUTH_UID_HEADER", "X-authentik-uid"),
            proxy_auth_email_header=env.get("PROXY_AUTH_EMAIL_HEADER", "X-authentik-email"),
            proxy_auth_name_header=env.get("PROXY_AUTH_NAME_HEADER", "X-authentik-name"),
            proxy_auth_trust_email=env_flag(env, "PROXY_AUTH_TRUST_EMAIL"),
            proxy_auth_logout_url=env.get("PROXY_AUTH_LOGOUT_URL", ""),
            coolify_incoming_token=env.get("COOLIFY_INCOMING_TOKEN", ""),
            coolify_base_url=env.get("COOLIFY_BASE_URL", "").rstrip("/"),
            coolify_token=env.get("COOLIFY_TOKEN", ""),
            verification_bot_token=env.get("VERIFICATION_BOT_TOKEN", ""),
            notify_retry_attempts=max(1, int(env.get("NOTIFY_RETRY_ATTEMPTS", "3"))),
            ratelimit_enabled=env.get("RATELIMIT_ENABLED", "true").lower() not in ("false", "0", "no"),
            ratelimit_login_per_min=int(env.get("RATELIMIT_LOGIN_PER_MIN", "10")),
            ratelimit_webhook_per_min=int(env.get("RATELIMIT_WEBHOOK_PER_MIN", "120")),
            trusted_proxies=env.get("TRUSTED_PROXIES", ""),
            env=MappingProxyType(dict(env)),
        )

    @property
    def oauth_enabled(self) -> bool:
        return bool(self.oauth_enabled_providers)

    @property
    def login_enabled(self) -> bool:
        """True when users log in (OAuth and/or proxy) instead of Basic auth."""
        return self.oauth_enabled or self.proxy_auth_enabled

    @cached_property
    def proxy_trusted_networks(self) -> tuple[IPNetwork, ...]:
        return tuple(trusted_networks_or_none(self.proxy_auth_trusted_proxies))

    @cached_property
    def trusted_proxy_networks(self) -> tuple[IPNetwork, ...]:
        """Parsed TRUSTED_PROXIES; raises ValueError on an invalid entry (see `validate`)."""
        raw = self.trusted_proxies.strip()
        if raw.lower() == "none":
            return ()
        return tuple(parse_trusted_proxies(raw or DEFAULT_TRUSTED_PROXIES, "TRUSTED_PROXIES"))

    def validate(self, available_providers: Sequence[str]) -> None:
        """Refuse to boot with unsafe or incomplete configuration.

        `available_providers` are the enabled OAuth providers that have
        credentials (see `auth.available_providers`).
        """
        if self.ratelimit_login_per_min < 1:
            raise RuntimeError("RATELIMIT_LOGIN_PER_MIN must be at least 1.")
        if self.ratelimit_webhook_per_min < 1:
            raise RuntimeError("RATELIMIT_WEBHOOK_PER_MIN must be at least 1.")

        self.trusted_proxy_networks  # noqa: B018  (raises ValueError on an invalid TRUSTED_PROXIES)
        if self.oauth_enabled:
            # OAuth mode: a signed session cookie is mandatory; Basic password is not used.
            if not self.session_secret:
                raise RuntimeError("SESSION_SECRET must be set when OAUTH_ENABLED_PROVIDERS is configured.")
            if not available_providers:
                raise RuntimeError(
                    "OAUTH_ENABLED_PROVIDERS is set but no provider has credentials. Set "
                    "<NAME>_CLIENT_ID for github/microsoft/google/gitlab, or "
                    "OIDC_<NAME>_DISCOVERY_URL and OIDC_<NAME>_CLIENT_ID for a generic OIDC provider."
                )
        if self.proxy_auth_enabled:
            # Proxy mode: identity headers are only safe from known proxy addresses.
            parse_trusted_proxies(self.proxy_auth_trusted_proxies, "PROXY_AUTH_TRUSTED_PROXIES")  # raises
            if not self.proxy_trusted_networks:
                raise RuntimeError(
                    "PROXY_AUTH_ENABLED is set but PROXY_AUTH_TRUSTED_PROXIES is empty. "
                    "List the address or network of the authenticating proxy."
                )
        if not self.login_enabled and self.admin_password in ("", "changeme"):
            # Basic mode: refuse to boot with an unset/default password — the admin UI
            # has no other auth gate, so a weak password exposes every stored bot token.
            raise RuntimeError(
                "ADMIN_PASSWORD is unset or still 'changeme'. Set a strong ADMIN_PASSWORD, "
                "or enable OAuth via OAUTH_ENABLED_PROVIDERS or proxy login via PROXY_AUTH_ENABLED."
            )


_settings: Settings | None = None


def get_settings() -> Settings:
    """The active settings: parsed from `os.environ` on first use, then cached."""
    global _settings
    if _settings is None:
        _settings = Settings.from_env(os.environ)
    return _settings


def set_settings(settings: Settings | None) -> None:
    """Replace the active settings (tests). `None` re-reads `os.environ` on next use."""
    global _settings
    _settings = settings
