"""Trusted-header login behind an authenticating reverse proxy (e.g. Authentik).

The proxy (Authentik outpost or Traefik forwardAuth) authenticates the user and
passes `X-authentik-*` headers. The app may only believe these headers when the
direct peer is one of `PROXY_AUTH_TRUSTED_PROXIES`.
"""
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest
from fastapi import HTTPException

import app.main  # noqa: F401  (side effect: create tables)
from app import auth, config
from app.database import SessionLocal
from app.models import User
from app.routes import auth as auth_routes
from tests.child_coverage import coverage_env

ROOT = Path(__file__).resolve().parent.parent

HEADERS = {
    "x-authentik-uid": "ak-uid-1",
    "x-authentik-email": "alice@example.com",
    "x-authentik-name": "Alice",
}


@pytest.fixture
def db():
    s = SessionLocal()
    s.query(User).delete()
    s.commit()
    try:
        yield s
    finally:
        s.query(User).delete()
        s.commit()
        s.close()


@pytest.fixture
def proxy_on(monkeypatch, override_settings):
    override_settings(
        oauth_enabled_providers=(),
        proxy_auth_enabled=True,
        proxy_auth_trusted_proxies="10.0.0.0/8",
        oauth_admin_emails=frozenset(),
    )
    assert auth.login_enabled()
    assert not auth.oauth_enabled()


def _req(peer="10.1.2.3", headers=None):
    # No .session attribute: proxy-only mode runs without SessionMiddleware.
    return types.SimpleNamespace(
        client=types.SimpleNamespace(host=peer) if peer else None,
        headers=headers if headers is not None else dict(HEADERS),
        scope={},  # no matched route (read by security_log.log_event)
    )


# ── Config parsing ──────────────────────────────────────────────────────────
def test_parse_trusted_proxies():
    nets = config.parse_trusted_proxies("10.0.0.0/8, 172.18.0.5 ,fd00::/8", "X")
    assert [str(n) for n in nets] == ["10.0.0.0/8", "172.18.0.5/32", "fd00::/8"]


def test_parse_trusted_proxies_rejects_garbage():
    with pytest.raises(ValueError, match="PROXY_AUTH_TRUSTED_PROXIES"):
        config.parse_trusted_proxies("10.0.0.0/8,not-an-ip", "PROXY_AUTH_TRUSTED_PROXIES")


def test_invalid_trusted_proxies_trust_nothing():
    assert config.trusted_networks_or_none("10.0.0.0/8,bogus") == []
    assert len(config.trusted_networks_or_none("10.0.0.0/8")) == 1


def test_parse_trusted_proxies_empty():
    assert config.parse_trusted_proxies("", "X") == []


# ── Header trust ────────────────────────────────────────────────────────────
def test_trusted_peer_with_headers_logs_in_first_user_as_admin(db, proxy_on):
    u = auth.require_user(_req(), db, None)
    assert u.provider == "proxy" and u.provider_sub == "ak-uid-1"
    assert u.email == "alice@example.com" and u.name == "Alice"
    assert u.is_admin and u.is_approved


def test_second_proxy_user_is_pending(db, proxy_on):
    auth.require_user(_req(), db, None)
    other = {**HEADERS, "x-authentik-uid": "ak-uid-2", "x-authentik-email": "bob@example.com"}
    with pytest.raises(HTTPException) as ei:
        auth.require_user(_req(headers=other), db, None)
    assert ei.value.headers["Location"] == "/pending"
    assert auth.require_login(_req(headers=other), db, None).status == "pending"


def test_repeat_request_reuses_the_same_user(db, proxy_on):
    first = auth.require_user(_req(), db, None)
    second = auth.require_user(_req(), db, None)
    assert first.id == second.id
    assert db.query(User).count() == 1


def test_untrusted_peer_headers_are_ignored(db, proxy_on):
    with pytest.raises(HTTPException) as ei:
        auth.require_user(_req(peer="203.0.113.9"), db, None)
    assert ei.value.headers["Location"] == "/login"
    assert db.query(User).count() == 0


@pytest.mark.parametrize("peer", [None, "testclient"])
def test_missing_or_non_ip_peer_is_untrusted(db, proxy_on, peer):
    with pytest.raises(HTTPException):
        auth.require_user(_req(peer=peer), db, None)
    assert db.query(User).count() == 0


def test_trusted_peer_without_uid_header_is_not_logged_in(db, proxy_on):
    headers = {k: v for k, v in HEADERS.items() if k != "x-authentik-uid"}
    with pytest.raises(HTTPException) as ei:
        auth.require_user(_req(headers=headers), db, None)
    assert ei.value.headers["Location"] == "/login"


def test_blocked_proxy_user_gets_403(db, proxy_on):
    db.add(User(provider="proxy", provider_sub="ak-uid-1", role="user", status="blocked"))
    db.add(User(provider="github", provider_sub="1", role="admin", status="approved"))
    db.commit()
    with pytest.raises(HTTPException) as ei:
        auth.require_user(_req(), db, None)
    assert ei.value.status_code == 403



def test_v5_0_0_8_2_1_blocked_proxy_admin_is_refused_on_admin_routes(db, proxy_on):
    db.add(User(provider="proxy", provider_sub="ak-uid-1", role="admin", status="blocked"))
    db.add(User(provider="github", provider_sub="1", role="admin", status="approved"))
    db.commit()
    with pytest.raises(HTTPException) as ei:
        auth.require_admin(_req(), db, None)
    assert (ei.value.status_code, ei.value.detail) == (403, "Account blocked")

def test_v5_0_0_6_8_1_proxy_identity_cannot_take_over_oauth_user(db, proxy_on):
    # Same subject string at another IdP is a different account.
    db.add(User(provider="github", provider_sub="ak-uid-1", role="admin", status="approved"))
    db.commit()
    u = auth.require_login(_req(), db, None)
    assert u.provider == "proxy" and not u.is_admin
    assert db.query(User).count() == 2


def test_proxy_email_is_unverified_by_default(db, proxy_on, override_settings):
    # Authentik users can edit their own email, so it must not grant admin.
    override_settings(oauth_admin_emails=frozenset({"alice@example.com"}))
    db.add(User(provider="github", provider_sub="1", role="admin", status="approved"))
    db.commit()
    u = auth.require_login(_req(), db, None)
    assert u.role == "user" and u.status == "pending"


def test_proxy_trust_email_opt_in_grants_admin_email(db, proxy_on, override_settings):
    override_settings(oauth_admin_emails=frozenset({"alice@example.com"}), proxy_auth_trust_email=True)
    db.add(User(provider="github", provider_sub="1", role="admin", status="approved"))
    db.commit()
    assert auth.require_admin(_req(), db, None).is_admin


def test_custom_header_names(db, proxy_on, override_settings):
    override_settings(
        proxy_auth_uid_header="remote-user",
        proxy_auth_email_header="remote-email",
        proxy_auth_name_header="remote-name",
    )
    u = auth.require_user(_req(headers={"remote-user": "jdoe", "remote-email": "j@x"}), db, None)
    assert u.provider_sub == "jdoe" and u.email == "j@x" and u.name is None


def test_header_values_are_utf8_decoded_and_capped(db, proxy_on):
    # Starlette decodes header bytes as latin-1; Authentik sends UTF-8.
    name = "Jürgen".encode().decode("latin-1")
    u = auth.require_user(_req(headers={**HEADERS, "x-authentik-name": name,
                                        "x-authentik-email": "a" * 1000}), db, None)
    assert u.name == "Jürgen"
    assert len(u.email) == auth.PROXY_HEADER_MAX_LEN


def test_non_utf8_header_value_is_kept_as_is(db, proxy_on):
    u = auth.require_user(_req(headers={**HEADERS, "x-authentik-name": "Caf\xe9"}), db, None)
    assert u.name == "Caf\xe9"


def test_proxy_disabled_ignores_headers(db, override_settings):
    override_settings(oauth_enabled_providers=("github",), proxy_auth_enabled=False)
    req = _req()
    req.session = {}
    with pytest.raises(HTTPException) as ei:
        auth.require_user(req, db, None)
    assert ei.value.headers["Location"] == "/login"


def test_oauth_session_still_works_alongside_proxy(db, proxy_on, override_settings):
    override_settings(oauth_enabled_providers=("github",))
    u = User(provider="github", provider_sub="9", role="admin", status="approved")
    db.add(u)
    db.commit()
    req = _req(peer="203.0.113.9")
    req.session = {"uid": u.id}
    assert auth.require_admin(req, db, None).id == u.id


# ── Login page and logout ───────────────────────────────────────────────────
def test_login_page_in_proxy_only_mode_explains_sso(proxy_on):
    from starlette.requests import Request

    scope = {"type": "http", "method": "GET", "path": "/login", "headers": [],
             "query_string": b"", "app": app.main.app}
    resp = auth_routes.login_page(Request(scope))
    assert resp.status_code == 200
    assert "single sign-on" in resp.body.decode()


def test_logout_redirects_to_proxy_logout_url(proxy_on, override_settings):
    override_settings(proxy_auth_logout_url="/outpost.goauthentik.io/sign_out")
    resp = auth_routes.logout(types.SimpleNamespace())
    assert resp.headers["location"] == "/outpost.goauthentik.io/sign_out"


def test_logout_without_proxy_logout_url_goes_to_login(proxy_on):
    resp = auth_routes.logout(types.SimpleNamespace())
    assert resp.headers["location"] == "/login"


# ── Boot wiring (the guard itself: tests/test_config.py) ─────────────────────
def _boot(tmp_path, env_extra, script_tail):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PROXY_AUTH_", "OAUTH_", "SESSION_SECRET"))}
    env.pop("ADMIN_PASSWORD", None)
    env.update(env_extra)
    env["DATABASE_URL"] = f"sqlite:///{(tmp_path / 'proxy_wiring.db').as_posix()}"
    env.update(coverage_env(tmp_path))
    script = (
        "from fastapi.testclient import TestClient;"
        "from app.main import app;"
        + script_tail
    )
    return subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=env,
                          capture_output=True, text=True)


def test_proxy_only_mode_boots_without_password_or_session_secret(tmp_path):
    tail = (
        "h={'X-authentik-uid':'u1','X-authentik-email':'a@x','X-authentik-name':'A'};"
        "c=TestClient(app, client=('10.0.0.7', 1234));"
        "r=c.get('/admin', headers=h, follow_redirects=False);"
        "assert r.status_code==200, (r.status_code, r.headers);"
        "u=TestClient(app, client=('203.0.113.1', 1234));"
        "r=u.get('/admin', headers=h, follow_redirects=False);"
        "assert r.headers['location']=='/login', r.headers;"
        "print('PROXY_OK')"
    )
    result = _boot(tmp_path, {"PROXY_AUTH_ENABLED": "true",
                              "PROXY_AUTH_TRUSTED_PROXIES": "10.0.0.0/8"}, tail)
    assert "PROXY_OK" in result.stdout, result.stderr


# ── Review fixes ────────────────────────────────────────────────────────────
def test_existing_pending_proxy_user_is_promoted_once_email_is_trusted(db, proxy_on, override_settings):
    override_settings(oauth_admin_emails=frozenset({"alice@example.com"}))
    db.add(User(provider="github", provider_sub="1", role="admin", status="approved"))
    db.add(User(provider="proxy", provider_sub="ak-uid-1", email="alice@example.com",
                name="Alice", role="user", status="pending"))
    db.commit()
    override_settings(proxy_auth_trust_email=True)
    assert auth.require_admin(_req(), db, None).is_admin


def _unsafe(headers_extra, method="POST"):
    req = _req(headers={**HEADERS, "host": "notify.example.com", **headers_extra})
    req.method = method
    return req


@pytest.mark.parametrize("extra", [
    {"sec-fetch-site": "cross-site"},
    {"sec-fetch-site": "same-site"},
    {"origin": "https://evil.example.com"},
    {"origin": "null"},
])
def test_v5_0_0_3_5_1_cross_site_unsafe_request_is_not_authenticated(db, proxy_on, extra):
    with pytest.raises(HTTPException) as ei:
        auth.require_user(_unsafe(extra), db, None)
    assert ei.value.status_code == 403


@pytest.mark.parametrize("extra", [
    {"sec-fetch-site": "same-origin"},
    {"origin": "https://notify.example.com"},
    {},  # non-browser client: no Origin, no Sec-Fetch-Site
])
def test_v5_0_0_3_5_1_same_origin_unsafe_request_is_allowed(db, proxy_on, extra):
    assert auth.require_user(_unsafe(extra), db, None).provider == "proxy"


def test_cross_site_get_is_allowed(db, proxy_on):
    assert auth.require_user(_unsafe({"sec-fetch-site": "cross-site"}, method="GET"), db, None)
