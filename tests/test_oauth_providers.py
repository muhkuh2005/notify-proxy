"""Provider configuration for Google, GitLab (incl. self-hosted) and generic OIDC.

`build_provider_configs` is a pure function of the environment, so every
provider can be tested without re-importing the app.
"""
import asyncio
import types

import pytest

import app.main  # noqa: F401  (side effect: create tables)
from app import auth
from app.routes import auth as auth_routes
from tests.child_coverage import coverage_env


def _configs(enabled, **env):
    return auth.build_provider_configs(list(enabled), env)


# ── Built-in providers ──────────────────────────────────────────────────────
def test_gitlab_defaults_to_gitlab_com():
    cfg = _configs(["gitlab"], GITLAB_CLIENT_ID="cid", GITLAB_CLIENT_SECRET="sec")["gitlab"]
    assert cfg.label == "GitLab"
    assert cfg.discovery_url == "https://gitlab.com/.well-known/openid-configuration"
    assert cfg.register_kwargs["server_metadata_url"] == cfg.discovery_url
    assert cfg.register_kwargs["client_id"] == "cid"
    assert cfg.register_kwargs["client_secret"] == "sec"


def test_gitlab_self_hosted_base_url_keeps_subpath_and_strips_slash():
    cfg = _configs(
        ["gitlab"], GITLAB_CLIENT_ID="cid", GITLAB_BASE_URL="https://git.example.com/gitlab/"
    )["gitlab"]
    assert cfg.discovery_url == "https://git.example.com/gitlab/.well-known/openid-configuration"


def test_google_uses_google_discovery():
    cfg = _configs(["google"], GOOGLE_CLIENT_ID="cid")["google"]
    assert cfg.label == "Google"
    assert cfg.discovery_url == "https://accounts.google.com/.well-known/openid-configuration"


def test_github_and_microsoft_keep_working():
    cfgs = _configs(["github", "microsoft"], GITHUB_CLIENT_ID="g", MICROSOFT_CLIENT_ID="m",
                    MICROSOFT_CLIENT_SECRET="ms-secret", MICROSOFT_TENANT="contoso")
    assert cfgs["github"].kind == "github"
    assert cfgs["github"].label == "GitHub"
    assert cfgs["microsoft"].kind == "oidc"
    assert cfgs["microsoft"].label == "Microsoft"
    assert "contoso" in cfgs["microsoft"].register_kwargs["server_metadata_url"]
    assert cfgs["microsoft"].register_kwargs["client_secret"] == "ms-secret"


def test_provider_without_client_id_is_skipped():
    assert _configs(["github", "microsoft", "gitlab", "google"]) == {}


def test_register_providers_registers_configured_clients(monkeypatch, override_settings):
    from authlib.integrations.starlette_client import OAuth

    monkeypatch.setattr(auth, "oauth", OAuth())
    monkeypatch.setattr(auth, "PROVIDERS", {})
    override_settings(oauth_enabled_providers=("gitlab",),
                      env={"GITLAB_CLIENT_ID": "cid", "GITLAB_BASE_URL": "https://git.example.com"})
    auth._register_providers()
    assert auth.available_providers() == ["gitlab"]
    assert auth.provider_label("gitlab") == "GitLab"
    assert auth.provider_label("unknown") == "Unknown"


# ── Generic OIDC ────────────────────────────────────────────────────────────
def test_generic_oidc_provider_from_env():
    cfg = _configs(
        ["authentik"],
        OIDC_AUTHENTIK_DISCOVERY_URL="https://auth.example.com/application/o/notify/.well-known/openid-configuration",
        OIDC_AUTHENTIK_CLIENT_ID="cid",
        OIDC_AUTHENTIK_CLIENT_SECRET="sec",
        OIDC_AUTHENTIK_LABEL="Company SSO",
    )["authentik"]
    assert cfg.kind == "oidc"
    assert cfg.label == "Company SSO"
    assert cfg.register_kwargs["server_metadata_url"].startswith("https://auth.example.com/")
    assert cfg.register_kwargs["client_kwargs"]["scope"] == "openid email profile"
    assert cfg.trust_email is False


def test_generic_oidc_name_with_dash_maps_to_underscore_env():
    cfg = _configs(
        ["my-idp"],
        OIDC_MY_IDP_DISCOVERY_URL="https://idp.example.com/.well-known/openid-configuration",
        OIDC_MY_IDP_CLIENT_ID="cid",
        OIDC_MY_IDP_SCOPE="openid email",
    )["my-idp"]
    assert cfg.label == "My-idp"
    assert cfg.register_kwargs["client_kwargs"]["scope"] == "openid email"


def test_generic_oidc_without_discovery_url_is_skipped():
    assert _configs(["authentik"], OIDC_AUTHENTIK_CLIENT_ID="cid") == {}


def test_generic_oidc_trust_email_is_opt_in():
    cfg = _configs(
        ["authentik"],
        OIDC_AUTHENTIK_DISCOVERY_URL="https://a/.well-known/openid-configuration",
        OIDC_AUTHENTIK_CLIENT_ID="cid",
        OIDC_AUTHENTIK_TRUST_EMAIL="true",
    )["authentik"]
    assert cfg.trust_email is True


@pytest.mark.parametrize("name", ["../x", "Has Space", "a/b", "_x", ""])
def test_invalid_provider_names_are_skipped(name):
    # The name ends up in URL paths and env var names.
    env = {"OIDC__X_DISCOVERY_URL": "https://a", "OIDC__X_CLIENT_ID": "cid"}
    assert _configs([name], **env) == {}


def test_v5_0_0_10_2_1_new_oidc_providers_use_pkce_s256():
    cfgs = _configs(
        ["gitlab", "google", "authentik"],
        GITLAB_CLIENT_ID="a", GOOGLE_CLIENT_ID="b",
        OIDC_AUTHENTIK_DISCOVERY_URL="https://a/.well-known/openid-configuration",
        OIDC_AUTHENTIK_CLIENT_ID="c",
    )
    for cfg in cfgs.values():
        assert cfg.register_kwargs["client_kwargs"]["code_challenge_method"] == "S256"


# ── Issuer check (metadata impersonation) ───────────────────────────────────
@pytest.mark.parametrize(
    "issuer,discovery",
    [
        ("https://gitlab.com", "https://gitlab.com/.well-known/openid-configuration"),
        ("https://auth.example.com/application/o/notify/",
         "https://auth.example.com/application/o/notify/.well-known/openid-configuration"),
    ],
)
def test_v5_0_0_10_5_3_issuer_matches_discovery(issuer, discovery):
    assert auth.issuer_matches(issuer, discovery)


@pytest.mark.parametrize(
    "issuer,discovery",
    [
        ("https://evil.example.com", "https://gitlab.com/.well-known/openid-configuration"),
        (None, "https://gitlab.com/.well-known/openid-configuration"),
        ("https://gitlab.com", None),
    ],
)
def test_v5_0_0_10_5_3_issuer_mismatch_is_rejected(issuer, discovery):
    assert not auth.issuer_matches(issuer, discovery)


class _MetaClient:
    def __init__(self, issuer):
        self._issuer = issuer
        self.redirected = False

    async def load_server_metadata(self):
        return {"issuer": self._issuer}

    async def authorize_redirect(self, request, redirect_uri):
        self.redirected = True
        return "redirect"


def _login(monkeypatch, override_settings, provider, client, discovery):
    override_settings(oauth_enabled_providers=(provider,), base_url="https://notify.example.com")
    monkeypatch.setattr(auth.oauth, "create_client", lambda p: client)
    monkeypatch.setattr(auth, "PROVIDERS", {provider: auth.ProviderConfig(
        name=provider, label=provider, kind="oidc", register_kwargs={},
        discovery_url=discovery, check_issuer=True)})
    return asyncio.run(auth_routes.oauth_login(provider, types.SimpleNamespace(session={})))


def test_v5_0_0_10_5_3_login_refuses_mismatching_issuer(monkeypatch, override_settings):
    client = _MetaClient("https://evil.example.com")
    resp = _login(monkeypatch, override_settings, "gitlab", client, "https://gitlab.com/.well-known/openid-configuration")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login?error=auth"
    assert not client.redirected


def test_login_refuses_when_metadata_cannot_be_loaded(monkeypatch, override_settings):
    class _Broken(_MetaClient):
        async def load_server_metadata(self):
            raise RuntimeError("discovery down")

    client = _Broken(None)
    resp = _login(monkeypatch, override_settings, "gitlab", client, "https://gitlab.com/.well-known/openid-configuration")
    assert resp.headers["location"] == "/login?error=auth"
    assert not client.redirected


def test_login_redirects_when_issuer_matches(monkeypatch, override_settings):
    client = _MetaClient("https://gitlab.com")
    resp = _login(monkeypatch, override_settings, "gitlab", client, "https://gitlab.com/.well-known/openid-configuration")
    assert resp == "redirect"
    assert client.redirected


# ── Labels on the login page ────────────────────────────────────────────────
def test_login_page_shows_provider_labels(monkeypatch, override_settings):
    from starlette.requests import Request

    override_settings(oauth_enabled_providers=("gitlab", "authentik"))
    monkeypatch.setattr(auth, "available_providers", lambda: ["gitlab", "authentik"])
    monkeypatch.setattr(auth, "PROVIDERS", {
        "gitlab": auth.ProviderConfig(name="gitlab", label="GitLab", kind="oidc", register_kwargs={}),
        "authentik": auth.ProviderConfig(name="authentik", label="Company SSO", kind="oidc",
                                         register_kwargs={}),
    })
    scope = {"type": "http", "method": "GET", "path": "/login", "headers": [],
             "query_string": b"", "app": app.main.app}
    body = auth_routes.login_page(Request(scope)).body.decode()
    assert "Continue with GitLab" in body
    assert "Continue with Company SSO" in body
    assert 'href="/auth/authentik/login"' in body


# ── End-to-end through the real Authlib client ──────────────────────────────
def test_gitlab_login_redirect_carries_pkce_nonce_and_state(tmp_path):
    """Boot with a self-hosted GitLab and drive /auth/gitlab/login for real."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    script = (
        "import respx, httpx;"
        "from urllib.parse import urlsplit, parse_qs;"
        "base='https://git.example.com/gitlab';"
        "meta={'issuer': base, 'authorization_endpoint': base+'/oauth/authorize',"
        "'token_endpoint': base+'/oauth/token', 'userinfo_endpoint': base+'/oauth/userinfo',"
        "'jwks_uri': base+'/oauth/discovery/keys'};"
        "mock=respx.mock(assert_all_called=False); mock.start();"
        "mock.get(base+'/.well-known/openid-configuration').mock(return_value=httpx.Response(200, json=meta));"
        "from fastapi.testclient import TestClient;"
        "from app.main import app;"
        "c=TestClient(app);"
        "r=c.get('/auth/gitlab/login', follow_redirects=False);"
        "assert r.status_code in (302, 307), (r.status_code, r.text);"
        "loc=r.headers['location']; q=parse_qs(urlsplit(loc).query);"
        "assert loc.startswith(base+'/oauth/authorize'), loc;"
        "assert q['code_challenge_method']==['S256'], q;"
        "assert q['code_challenge'] and q['nonce'] and q['state'], q;"
        "assert q['redirect_uri']==['https://notify.example.com/auth/gitlab/callback'], q;"
        "assert q['scope']==['openid email profile'], q;"
        "print('E2E_OK')"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PROXY_AUTH_", "OAUTH_"))}
    env.update({
        "OAUTH_ENABLED_PROVIDERS": "gitlab",
        "GITLAB_CLIENT_ID": "cid", "GITLAB_CLIENT_SECRET": "sec",
        "GITLAB_BASE_URL": "https://git.example.com/gitlab/",
        "SESSION_SECRET": "x" * 48,
        "BASE_URL": "https://notify.example.com",
        "DATABASE_URL": f"sqlite:///{(tmp_path / 'e2e.db').as_posix()}",
        **coverage_env(tmp_path),
    })
    root = Path(__file__).resolve().parent.parent
    result = subprocess.run([sys.executable, "-c", script], cwd=root, env=env,
                            capture_output=True, text=True)
    assert "E2E_OK" in result.stdout, result.stderr[-3000:]
