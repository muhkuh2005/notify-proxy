"""`app.config.Settings`: every variable, its default, and the boot validation."""
import ipaddress
import os

import pytest

from app import config
from app.config import Settings


# ── Defaults ────────────────────────────────────────────────────────────────
def test_empty_env_gives_the_documented_defaults():
    s = Settings.from_env({})
    assert s == Settings()
    assert s.database_url == "sqlite:////data/notify-proxy.db"
    assert s.log_level == "INFO"
    assert s.session_secret == ""
    assert s.token_encryption_key == ""
    assert s.admin_user == "admin"
    assert s.admin_password == ""
    assert s.oauth_enabled_providers == ()
    assert s.oauth_admin_emails == frozenset()
    assert s.base_url == ""
    assert s.proxy_auth_enabled is False
    assert s.proxy_auth_trusted_proxies == ""
    assert s.proxy_auth_uid_header == "X-authentik-uid"
    assert s.proxy_auth_email_header == "X-authentik-email"
    assert s.proxy_auth_name_header == "X-authentik-name"
    assert s.proxy_auth_trust_email is False
    assert s.proxy_auth_logout_url == ""
    assert s.coolify_incoming_token == ""
    assert s.coolify_base_url == ""
    assert s.coolify_token == ""
    assert s.verification_bot_token == ""
    assert s.notify_retry_attempts == 3
    assert s.ratelimit_enabled is True
    assert s.ratelimit_login_per_min == 10
    assert s.ratelimit_webhook_per_min == 120
    assert s.trusted_proxies == ""
    assert dict(s.env) == {}
    assert not s.oauth_enabled and not s.login_enabled
    assert s.proxy_trusted_networks == ()


# ── One variable at a time ──────────────────────────────────────────────────
@pytest.mark.parametrize("var, value, attr, expected", [
    ("DATABASE_URL", "sqlite:///./x.db", "database_url", "sqlite:///./x.db"),
    ("LOG_LEVEL", "DEBUG", "log_level", "DEBUG"),
    ("SESSION_SECRET", "s" * 48, "session_secret", "s" * 48),
    ("TOKEN_ENCRYPTION_KEY", "  key=  ", "token_encryption_key", "key="),
    ("ADMIN_USER", "root", "admin_user", "root"),
    ("ADMIN_PASSWORD", "pw", "admin_password", "pw"),
    ("OAUTH_ENABLED_PROVIDERS", " GitHub, ,authentik ", "oauth_enabled_providers", ("github", "authentik")),
    ("OAUTH_ADMIN_EMAILS", "Boss@Example.com, ,b@x", "oauth_admin_emails", frozenset({"boss@example.com", "b@x"})),
    ("BASE_URL", "https://notify.example.com//", "base_url", "https://notify.example.com"),
    ("PROXY_AUTH_TRUSTED_PROXIES", "10.0.0.0/8", "proxy_auth_trusted_proxies", "10.0.0.0/8"),
    ("PROXY_AUTH_UID_HEADER", "remote-user", "proxy_auth_uid_header", "remote-user"),
    ("PROXY_AUTH_EMAIL_HEADER", "remote-email", "proxy_auth_email_header", "remote-email"),
    ("PROXY_AUTH_NAME_HEADER", "remote-name", "proxy_auth_name_header", "remote-name"),
    ("PROXY_AUTH_LOGOUT_URL", "/sign_out", "proxy_auth_logout_url", "/sign_out"),
    ("COOLIFY_INCOMING_TOKEN", "in-tok", "coolify_incoming_token", "in-tok"),
    ("COOLIFY_BASE_URL", "https://coolify.example.com/", "coolify_base_url", "https://coolify.example.com"),
    ("COOLIFY_TOKEN", "c-tok", "coolify_token", "c-tok"),
    ("VERIFICATION_BOT_TOKEN", "v-tok", "verification_bot_token", "v-tok"),
    ("NOTIFY_RETRY_ATTEMPTS", "5", "notify_retry_attempts", 5),
    ("NOTIFY_RETRY_ATTEMPTS", "0", "notify_retry_attempts", 1),  # at least one attempt
    ("NOTIFY_RETRY_ATTEMPTS", "-3", "notify_retry_attempts", 1),
    ("RATELIMIT_LOGIN_PER_MIN", "2", "ratelimit_login_per_min", 2),
    ("RATELIMIT_WEBHOOK_PER_MIN", "7", "ratelimit_webhook_per_min", 7),
    ("TRUSTED_PROXIES", "10.0.1.0/24", "trusted_proxies", "10.0.1.0/24"),
])
def test_each_variable_is_parsed(var, value, attr, expected):
    assert getattr(Settings.from_env({var: value}), attr) == expected


@pytest.mark.parametrize("raw, expected", [
    ("1", True), ("true", True), (" Yes ", True), ("ON", True),
    ("", False), ("0", False), ("false", False), ("no", False), ("maybe", False),
])
@pytest.mark.parametrize("var, attr", [
    ("PROXY_AUTH_ENABLED", "proxy_auth_enabled"),
    ("PROXY_AUTH_TRUST_EMAIL", "proxy_auth_trust_email"),
])
def test_flags(var, attr, raw, expected):
    assert getattr(Settings.from_env({var: raw}), attr) is expected


@pytest.mark.parametrize("raw, expected", [
    ("true", True), ("anything", True), ("", True),
    ("false", False), ("FALSE", False), ("0", False), ("no", False), ("No", False),
])
def test_ratelimit_enabled(raw, expected):
    assert Settings.from_env({"RATELIMIT_ENABLED": raw}).ratelimit_enabled is expected


@pytest.mark.parametrize("var", ["NOTIFY_RETRY_ATTEMPTS", "RATELIMIT_LOGIN_PER_MIN", "RATELIMIT_WEBHOOK_PER_MIN"])
def test_non_numeric_limits_fail_like_int(var):
    with pytest.raises(ValueError, match="invalid literal for int"):
        Settings.from_env({var: "ten"})


def test_env_is_a_read_only_copy():
    # Dynamic names (OIDC_<NAME>_*, settings_store fallbacks) are looked up here.
    source = {"OIDC_AUTHENTIK_CLIENT_ID": "cid"}
    s = Settings.from_env(source)
    source["OIDC_AUTHENTIK_CLIENT_ID"] = "changed"
    assert s.env["OIDC_AUTHENTIK_CLIENT_ID"] == "cid"
    with pytest.raises(TypeError):
        s.env["X"] = "y"


def test_settings_are_frozen():
    with pytest.raises(AttributeError):
        Settings().admin_user = "root"


def test_repr_hides_secrets():
    s = Settings.from_env({
        "ADMIN_PASSWORD": "pw-hidden", "SESSION_SECRET": "sess-hidden",
        "TOKEN_ENCRYPTION_KEY": "enc-hidden", "COOLIFY_TOKEN": "c-hidden",
        "COOLIFY_INCOMING_TOKEN": "in-hidden", "VERIFICATION_BOT_TOKEN": "v-hidden",
        "SOME_OTHER": "env-hidden", "DATABASE_URL": "postgresql://u:db-hidden@h/db",
    })
    text = repr(s)
    assert "hidden" not in text
    assert "admin_user='admin'" in text


# ── Derived values ──────────────────────────────────────────────────────────
def test_login_modes():
    oauth = Settings.from_env({"OAUTH_ENABLED_PROVIDERS": "github"})
    assert oauth.oauth_enabled and oauth.login_enabled
    proxy = Settings.from_env({"PROXY_AUTH_ENABLED": "true"})
    assert proxy.login_enabled and not proxy.oauth_enabled


def test_proxy_trusted_networks_parsed_or_empty():
    ok = Settings.from_env({"PROXY_AUTH_TRUSTED_PROXIES": "10.0.0.0/8, fd00::/8"})
    assert ok.proxy_trusted_networks == (ipaddress.ip_network("10.0.0.0/8"), ipaddress.ip_network("fd00::/8"))
    # Never trust a half-parsed list.
    bad = Settings.from_env({"PROXY_AUTH_TRUSTED_PROXIES": "10.0.0.0/8,bogus"})
    assert bad.proxy_trusted_networks == ()


def test_trusted_proxies_setting_parsing():
    default = [ipaddress.ip_network(n) for n in config.DEFAULT_TRUSTED_PROXIES.split(",")]
    assert [str(n) for n in default] == [
        "127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
    ]
    # Unset and empty (compose passes `${TRUSTED_PROXIES:-}`) both mean the default.
    assert list(Settings.from_env({}).trusted_proxy_networks) == default
    assert list(Settings.from_env({"TRUSTED_PROXIES": ""}).trusted_proxy_networks) == default
    assert Settings.from_env({"TRUSTED_PROXIES": " None "}).trusted_proxy_networks == ()
    assert Settings.from_env({"TRUSTED_PROXIES": "10.0.1.0/24, 2001:db8::1"}).trusted_proxy_networks == (
        ipaddress.ip_network("10.0.1.0/24"), ipaddress.ip_network("2001:db8::1/128"),
    )
    Settings.from_env({"ADMIN_PASSWORD": "pw", "TRUSTED_PROXIES": "10.0.1.5"}).validate([])
    # An invalid entry refuses boot in every auth mode, naming the variable.
    for bad in ("10.0.0.0/33", "10.0.0.0/8,bogus", "none,10.0.0.1"):
        s = Settings.from_env({"ADMIN_PASSWORD": "pw", "TRUSTED_PROXIES": bad})
        with pytest.raises(ValueError, match=r"^TRUSTED_PROXIES: invalid address or network '"):
            s.validate([])


# ── Boot validation (formerly checked at app.main import) ───────────────────
def test_basic_mode_with_a_password_is_valid():
    Settings.from_env({"ADMIN_PASSWORD": "a-strong-one"}).validate([])


@pytest.mark.parametrize("var", ["RATELIMIT_LOGIN_PER_MIN", "RATELIMIT_WEBHOOK_PER_MIN"])
@pytest.mark.parametrize("value", ["0", "-1"])
def test_rate_limit_limits_must_be_positive(var, value):
    s = Settings.from_env({"ADMIN_PASSWORD": "pw", "RATELIMIT_ENABLED": "false", var: value})
    with pytest.raises(RuntimeError, match=f"{var} must be at least 1"):
        s.validate([])


def test_rate_limit_limit_of_one_is_valid():
    Settings.from_env({
        "ADMIN_PASSWORD": "pw",
        "RATELIMIT_LOGIN_PER_MIN": "1",
        "RATELIMIT_WEBHOOK_PER_MIN": "1",
    }).validate([])


@pytest.mark.parametrize("password", ["", "changeme"])
def test_basic_mode_refuses_unset_or_default_password(password):
    with pytest.raises(RuntimeError, match="ADMIN_PASSWORD is unset or still 'changeme'"):
        Settings.from_env({"ADMIN_PASSWORD": password}).validate([])


def test_oauth_mode_requires_session_secret():
    s = Settings.from_env({"OAUTH_ENABLED_PROVIDERS": "github"})
    with pytest.raises(RuntimeError, match="SESSION_SECRET must be set when OAUTH_ENABLED_PROVIDERS"):
        s.validate(["github"])


def test_oauth_mode_requires_a_provider_with_credentials():
    s = Settings.from_env({"OAUTH_ENABLED_PROVIDERS": "github", "SESSION_SECRET": "s" * 48})
    with pytest.raises(RuntimeError, match="no provider has credentials"):
        s.validate([])


def test_oauth_mode_needs_no_admin_password():
    Settings.from_env({"OAUTH_ENABLED_PROVIDERS": "github", "SESSION_SECRET": "s" * 48}).validate(["github"])


def test_proxy_mode_requires_trusted_proxies():
    with pytest.raises(RuntimeError, match="PROXY_AUTH_TRUSTED_PROXIES is empty"):
        Settings.from_env({"PROXY_AUTH_ENABLED": "true"}).validate([])


def test_proxy_mode_rejects_an_invalid_trusted_proxy():
    s = Settings.from_env({"PROXY_AUTH_ENABLED": "true", "PROXY_AUTH_TRUSTED_PROXIES": "10.0.0.0/8,bogus"})
    with pytest.raises(ValueError, match="invalid address or network 'bogus'"):
        s.validate([])


@pytest.mark.parametrize("env, error", [
    ({}, "no provider has credentials"),  # enabled, but no GITHUB_CLIENT_ID
    ({"GITHUB_CLIENT_ID": "cid"}, None),
])
def test_validate_with_registered_providers(monkeypatch, override_settings, env, error):
    # The same wiring app.main uses: register from the settings, then validate.
    from authlib.integrations.starlette_client import OAuth

    from app import auth

    monkeypatch.setattr(auth, "oauth", OAuth())
    monkeypatch.setattr(auth, "PROVIDERS", {})
    settings = override_settings(oauth_enabled_providers=("github",), session_secret="s" * 48, env=env)
    auth._register_providers()
    if error:
        with pytest.raises(RuntimeError, match=error):
            settings.validate(auth.available_providers())
    else:
        settings.validate(auth.available_providers())


def test_proxy_mode_needs_no_admin_password():
    Settings.from_env({"PROXY_AUTH_ENABLED": "true", "PROXY_AUTH_TRUSTED_PROXIES": "10.0.0.0/8"}).validate([])


# ── Cache and override ──────────────────────────────────────────────────────
def test_get_settings_parses_os_environ_once(monkeypatch):
    original = config.get_settings()
    try:
        config.set_settings(None)
        monkeypatch.setenv("ADMIN_USER", "from-environ")
        first = config.get_settings()
        assert first.admin_user == "from-environ"
        monkeypatch.setenv("ADMIN_USER", "changed-later")
        assert config.get_settings() is first
    finally:
        config.set_settings(original)


def test_set_settings_replaces_the_active_settings():
    original = config.get_settings()
    replacement = Settings(admin_user="override")
    try:
        config.set_settings(replacement)
        assert config.get_settings() is replacement
    finally:
        config.set_settings(original)
    assert config.get_settings() is original


def test_override_settings_fixture_stacks_changes(override_settings):
    override_settings(admin_user="one")
    override_settings(base_url="https://x")
    s = config.get_settings()
    assert (s.admin_user, s.base_url) == ("one", "https://x")


def test_test_session_settings_come_from_conftest_env():
    assert config.get_settings().database_url == os.environ["DATABASE_URL"]
